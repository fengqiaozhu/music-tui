#!/usr/bin/env python3
"""music-api: minimal HTTP wrapper around lenomusic_cli.LenoMusicEngine.

Stdlib HTTP server only; third-party deps are requests / pycryptodome
(used by the vendored engine) and mutagen (tagging downloaded files).
Upstream direct URLs are never returned to clients or written to logs:
playback goes through the signed /stream proxy.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import json
import os
import re
import sqlite3
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
from lenomusic_cli import (KuwoProvider, LenoMusicEngine, SongRow,
                           is_trial_clip)  # noqa: E402

VERSION = "0.1.0"
SOURCES = ("kuwo", "netease", "kugou", "qq", "yinyueku")
FORMATS = ("all", "flac", "mp3", "m4a", "ogg", "wav", "ape")
API_KEY = os.environ.get("MUSIC_API_KEY", "")
DATA_DIR = Path(os.environ.get("MUSIC_DATA_DIR", "/data"))
LIBRARY_DIR = Path(os.environ.get("MUSIC_LIBRARY_DIR", "/library"))
PORT = int(os.environ.get("PORT", "8331"))
HOST = os.environ.get("HOST", "0.0.0.0")
CACHE_TTL = 30 * 60          # reuse resolved direct URL for 30 min
SIGN_TTL = 2 * 60 * 60       # signed stream URL lifetime: 2 h
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36")
REFERERS = {
    "netease": "https://music.163.com/",
    "qq": "https://y.qq.com/",
    "kugou": "https://www.kugou.com/",
    "kuwo": "https://www.kuwo.cn/",
}
MIME = {"mp3": "audio/mpeg", "flac": "audio/flac", "m4a": "audio/mp4",
        "ogg": "audio/ogg", "wav": "audio/wav", "ape": "audio/x-ape"}

ENGINE = LenoMusicEngine()
DB_LOCK = threading.Lock()


def log(msg: str) -> None:
    print(f"{time.strftime('%H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------- sqlite
def db() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DATA_DIR / "music.db", timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    with DB_LOCK, db() as c:
        c.executescript("""
        CREATE TABLE IF NOT EXISTS tracks(
          id TEXT PRIMARY KEY, src TEXT, source_id TEXT, name TEXT,
          artist TEXT, album TEXT, duration INTEGER, ext TEXT,
          size_bytes INTEGER, size_text TEXT, cover_url TEXT,
          cached_url TEXT, cached_at REAL, lyric TEXT,
          downloaded_path TEXT, updated_at REAL);
        CREATE TABLE IF NOT EXISTS jobs(
          id TEXT PRIMARY KEY, track_id TEXT, status TEXT,
          path TEXT, error TEXT, created_at REAL, updated_at REAL);
        """)


def track_id(src: str, source_id: str) -> str:
    return hashlib.sha256(f"{src}\x00{source_id}".encode()).hexdigest()[:24]


def upsert_track(row: SongRow) -> str:
    tid = track_id(row.src, row.id)
    now = time.time()
    with DB_LOCK, db() as c:
        c.execute("""
          INSERT INTO tracks(id,src,source_id,name,artist,album,duration,ext,
            size_bytes,size_text,cover_url,cached_url,cached_at,updated_at)
          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
          ON CONFLICT(id) DO UPDATE SET name=excluded.name,
            artist=excluded.artist, album=excluded.album,
            duration=excluded.duration, ext=excluded.ext,
            size_bytes=excluded.size_bytes, size_text=excluded.size_text,
            cover_url=excluded.cover_url,
            cached_url=CASE WHEN excluded.cached_url<>'' THEN excluded.cached_url
                            ELSE tracks.cached_url END,
            cached_at=CASE WHEN excluded.cached_url<>'' THEN excluded.cached_at
                           ELSE tracks.cached_at END,
            updated_at=excluded.updated_at
        """, (tid, row.src, row.id, row.name, row.artist, row.album,
              row.duration, row.ext, row.bytes, row.size_text, row.cover_url,
              row.url or "", now if row.url else 0, now))
    return tid


def get_track(tid: str) -> sqlite3.Row | None:
    with DB_LOCK, db() as c:
        return c.execute("SELECT * FROM tracks WHERE id=?", (tid,)).fetchone()


def row_of(t: sqlite3.Row, with_url: bool = False) -> SongRow:
    return SongRow(id=t["source_id"], name=t["name"], artist=t["artist"],
                   album=t["album"], duration=t["duration"] or 0,
                   ext=t["ext"] or "", size_text=t["size_text"] or "",
                   bytes=t["size_bytes"] or 0, src=t["src"],
                   url=(t["cached_url"] or "") if with_url else "",
                   cover_url=t["cover_url"] or "")


def public_track(tid: str, row: SongRow) -> dict:
    return {"id": tid, "name": row.name, "artist": row.artist,
            "album": row.album, "duration": row.duration, "ext": row.ext,
            "size_bytes": row.bytes, "size_text": row.size_text,
            "src": row.src, "cover_url": row.cover_url}


# ---------------------------------------------------------------- resolve
def probe_size(url: str, src: str) -> int:
    """Actual upstream byte size via Range probe; 0 = unknown."""
    headers = {"User-Agent": UA, "Range": "bytes=0-0"}
    if src in REFERERS:
        headers["Referer"] = REFERERS[src]
    try:
        r = requests.get(url, headers=headers, stream=True, timeout=(10, 15))
        try:
            cr = r.headers.get("Content-Range", "")
            if "/" in cr and cr.rsplit("/", 1)[1].isdigit():
                return int(cr.rsplit("/", 1)[1])
            if r.status_code == 200 and r.headers.get("Content-Length", "").isdigit():
                return int(r.headers["Content-Length"])
            return 0
        finally:
            r.close()
    except requests.RequestException:
        return 0


def looks_like_junk(t: sqlite3.Row, actual: int) -> bool:
    """Copyright-notice / trial clips are tiny vs the song duration.
    e.g. kuwo official API returns a 16KB mp3 for copyrighted tracks
    whose metadata claims 50MB. <24kbps average = junk."""
    dur = t["duration"] or 0
    return bool(actual and dur > 30 and actual * 8 / dur < 24000)


def resolve_url(t: sqlite3.Row, force: bool = False) -> str:
    """Fresh direct URL for a track; cached <30min unless force.
    Validates actual upstream size; kuwo official junk falls back
    to the script's third-party resolver. Returns "" if only junk."""
    if (not force and t["cached_url"]
            and time.time() - (t["cached_at"] or 0) < CACHE_TTL):
        return t["cached_url"]
    session = requests.Session()
    try:
        url = ENGINE.get_direct_url(session, row_of(t)) or ""
        if url and looks_like_junk(t, probe_size(url, t["src"])):
            log(f"upstream junk clip track={t['id']} src={t['src']}, "
                "trying fallback")
            url = ""
            if t["src"] == "kuwo":
                alt = KuwoProvider.thirdparty_url(session, t["source_id"])
                if alt and not looks_like_junk(t, probe_size(alt, t["src"])):
                    url = alt
    finally:
        session.close()
    if url:
        with DB_LOCK, db() as c:
            c.execute("UPDATE tracks SET cached_url=?,cached_at=? WHERE id=?",
                      (url, time.time(), t["id"]))
    return url


def sign(tid: str, exp: int) -> str:
    return hmac.new(API_KEY.encode(), f"{tid}.{exp}".encode(),
                    hashlib.sha256).hexdigest()


# ---------------------------------------------------------------- tagging
def tag_file(path: str, t: sqlite3.Row) -> None:
    """Best-effort title/artist/album + cover embedding. Never fatal."""
    try:
        cover, mime = b"", "image/jpeg"
        if t["cover_url"]:
            r = requests.get(t["cover_url"], headers={"User-Agent": UA},
                             timeout=10)
            if r.ok and 0 < len(r.content) <= 5 * 1024 * 1024:
                cover = r.content
                mime = r.headers.get("Content-Type", mime).split(";")[0]
        ext = Path(path).suffix.lower().lstrip(".")
        if ext == "mp3":
            from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1
            tags = ID3(path) if _has_id3(path) else ID3()
            tags.setall("TIT2", [TIT2(encoding=3, text=t["name"])])
            tags.setall("TPE1", [TPE1(encoding=3, text=t["artist"])])
            tags.setall("TALB", [TALB(encoding=3, text=t["album"])])
            if cover:
                tags.setall("APIC", [APIC(encoding=3, mime=mime, type=3,
                                          desc="Cover", data=cover)])
            tags.save(path)
        elif ext in ("flac", "ogg"):
            from mutagen.flac import FLAC, Picture
            from mutagen.oggvorbis import OggVorbis
            import base64
            audio = FLAC(path) if ext == "flac" else OggVorbis(path)
            audio["title"], audio["artist"], audio["album"] = \
                t["name"], t["artist"], t["album"]
            if cover:
                pic = Picture()
                pic.type, pic.mime, pic.data = 3, mime, cover
                if ext == "flac":
                    audio.clear_pictures()
                    audio.add_picture(pic)
                else:
                    audio["metadata_block_picture"] = [
                        base64.b64encode(pic.write()).decode()]
            audio.save()
        elif ext in ("m4a", "mp4", "aac"):
            from mutagen.mp4 import MP4, MP4Cover
            audio = MP4(path)
            audio["\xa9nam"], audio["\xa9ART"], audio["\xa9alb"] = \
                [t["name"]], [t["artist"]], [t["album"]]
            if cover:
                fmt = (MP4Cover.FORMAT_PNG if "png" in mime
                       else MP4Cover.FORMAT_JPEG)
                audio["covr"] = [MP4Cover(cover, imageformat=fmt)]
            audio.save()
    except Exception as exc:  # tagging must not fail the download
        log(f"tag failed for {Path(path).name}: {type(exc).__name__}")


def _has_id3(path: str) -> bool:
    try:
        with open(path, "rb") as f:
            return f.read(3) == b"ID3"
    except OSError:
        return False


# ---------------------------------------------------------------- jobs
def run_download(job_id: str, tid: str) -> None:
    def set_job(status, path="", error=""):
        with DB_LOCK, db() as c:
            c.execute("UPDATE jobs SET status=?,path=?,error=?,updated_at=? "
                      "WHERE id=?", (status, path, error, time.time(), job_id))
    try:
        set_job("running")
        t = get_track(tid)
        LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
        url = resolve_url(t)
        if not url:
            set_job("fail", error="上游只返回试听/版权提示片段，换个音源试试")
            return
        row = row_of(t)
        row.url = url
        status, path = ENGINE.download_job(row, str(LIBRARY_DIR))
        if status != "done" or not path or not os.path.getsize(path):
            set_job("fail", error=f"download {status}")
            return
        if looks_like_junk(t, os.path.getsize(path)):
            os.remove(path)
            set_job("fail", error="下载到的只是试听/版权提示片段，已删除，换个音源试试")
            return
        tag_file(path, t)
        with DB_LOCK, db() as c:
            c.execute("UPDATE tracks SET downloaded_path=? WHERE id=?",
                      (path, tid))
        set_job("done", path=path)
        log(f"download done track={tid} file={Path(path).name}")
    except Exception as exc:
        set_job("fail", error=f"{type(exc).__name__}: {exc}"[:300])


def search_rows(kw, sources, limit, probe, fmt):
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(sources)) as pool:
        futs = {pool.submit(ENGINE.search_source, s, kw, limit): s
                for s in sources}
        done, pending = concurrent.futures.wait(futs, timeout=20)
        for f in pending:
            log(f"search source {futs[f]} timed out (>20s), skipped")
            f.cancel()
        for f in done:
            try:
                rows.extend(f.result())
            except Exception:
                continue
    if rows and probe > 0:
        # probe in parallel slices like the engine does
        parts = [rows[i::4] for i in range(4) if rows[i::4]]
        with concurrent.futures.ThreadPoolExecutor(max_workers=len(parts)) as pool:
            list(pool.map(lambda p: ENGINE.probe_rows_budget(p, probe), parts))
    rows = [r for r in rows if r.has_size and not is_trial_clip(r)]
    if fmt != "all":
        rows = [r for r in rows if r.ext.lower() == fmt]
    return rows


# ---------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "music-api/" + VERSION

    def log_message(self, fmt, *args):  # path only, never query (has sig)
        log(f"{self.command} {urllib.parse.urlparse(self.path).path}")

    # -- helpers
    def send_json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def err(self, code: int, msg: str) -> None:
        self.send_json(code, {"error": msg})

    def authed(self) -> bool:
        return hmac.compare_digest(self.headers.get("X-API-Key", ""), API_KEY)

    def body_json(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except (ValueError, OSError):
            return {}

    # -- routes
    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def do_POST(self):
        self.route()

    def route(self):
        u = urllib.parse.urlparse(self.path)
        path, q = u.path, urllib.parse.parse_qs(u.query)
        try:
            if path == "/health" and self.command in ("GET", "HEAD"):
                return self.send_json(200, {"ok": True, "version": VERSION,
                                            "sources": list(SOURCES)})
            m = re.fullmatch(r"/stream/([0-9a-f]{24})", path)
            if m and self.command in ("GET", "HEAD"):
                return self.stream(m.group(1), q)
            if not path.startswith("/api/"):
                return self.err(404, "not found")
            if not self.authed():
                return self.err(401, "bad or missing X-API-Key")
            if path == "/api/search" and self.command == "GET":
                return self.search(q)
            if path == "/api/library" and self.command == "GET":
                return self.library()
            if path == "/api/download" and self.command == "POST":
                return self.download()
            m = re.fullmatch(r"/api/tracks/([0-9a-f]{24})/(lyric|play-url)", path)
            if m:
                if m.group(2) == "lyric" and self.command == "GET":
                    return self.lyric(m.group(1))
                if m.group(2) == "play-url" and self.command == "POST":
                    return self.play_url(m.group(1))
            m = re.fullmatch(r"/api/jobs/([0-9a-f-]{36})", path)
            if m and self.command == "GET":
                return self.job(m.group(1))
            return self.err(404, "not found")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"error {path}: {type(exc).__name__}: {exc}"[:300])
            try:
                self.err(500, f"{type(exc).__name__}: {exc}"[:300])
            except Exception:
                pass

    def search(self, q):
        kw = (q.get("q") or [""])[0].strip()
        if not kw:
            return self.err(400, "missing q")
        raw_src = (q.get("source") or ["all"])[0]
        sources = list(SOURCES) if raw_src == "all" else \
            [s.strip() for s in raw_src.split(",") if s.strip()]
        if not sources or any(s not in SOURCES for s in sources):
            return self.err(400, f"source must be all or subset of {SOURCES}")
        fmt = (q.get("format") or ["all"])[0]
        if fmt not in FORMATS:
            return self.err(400, f"format must be one of {FORMATS}")
        try:
            limit = min(20, max(1, int((q.get("limit") or ["5"])[0])))
            probe = min(30.0, max(0.0, float((q.get("probe") or ["8"])[0])))
        except ValueError:
            return self.err(400, "limit/probe must be numeric")
        t0 = time.time()
        rows = search_rows(kw, sources, limit, probe, fmt)
        tracks = [public_track(upsert_track(r), r) for r in rows]
        log(f"search q={kw!r} sources={sources} -> {len(tracks)} "
            f"in {time.time()-t0:.1f}s")
        self.send_json(200, {"tracks": tracks})

    def lyric(self, tid):
        t = get_track(tid)
        if not t:
            return self.err(404, "unknown track")
        if t["lyric"]:
            return self.send_json(200, {"lyric": t["lyric"]})
        text = ENGINE.fetch_lyric(row_of(t)) or ""
        if text:
            with DB_LOCK, db() as c:
                c.execute("UPDATE tracks SET lyric=? WHERE id=?", (text, tid))
        self.send_json(200, {"lyric": text})

    def play_url(self, tid):
        if not get_track(tid):
            return self.err(404, "unknown track")
        exp = int(time.time()) + SIGN_TTL
        self.send_json(200, {
            "url": f"/stream/{tid}?exp={exp}&sig={sign(tid, exp)}",
            "expires_in": SIGN_TTL})

    def stream(self, tid, q):
        try:
            exp = int((q.get("exp") or ["0"])[0])
        except ValueError:
            exp = 0
        sig = (q.get("sig") or [""])[0]
        if exp < time.time() or not hmac.compare_digest(sig, sign(tid, exp)):
            return self.err(403, "bad or expired signature")
        t = get_track(tid)
        if not t:
            return self.err(404, "unknown track")
        headers = {"User-Agent": UA, "Accept": "*/*"}
        if t["src"] in REFERERS:
            headers["Referer"] = REFERERS[t["src"]]
        if self.headers.get("Range"):
            headers["Range"] = self.headers["Range"]
        upstream = None
        for attempt in (0, 1):  # second pass = forced re-resolve
            url = resolve_url(t, force=bool(attempt))
            if not url:
                return self.err(502, "上游只返回试听/版权提示片段或解析失败，换个音源试试")
            try:
                upstream = requests.get(url, headers=headers, stream=True,
                                        timeout=(10, 30))
            except requests.RequestException as exc:
                if attempt:
                    return self.err(502, f"upstream {type(exc).__name__}")
                continue
            if upstream.status_code in (401, 403, 410) and not attempt:
                upstream.close()
                continue
            break
        if upstream is not None and upstream.status_code == 416:
            self.send_response(416)
            if upstream.headers.get("Content-Range"):
                self.send_header("Content-Range",
                                 upstream.headers["Content-Range"])
            self.send_header("Content-Length", "0")
            self.end_headers()
            upstream.close()
            return
        if upstream is None or upstream.status_code >= 400:
            code = upstream.status_code if upstream is not None else 502
            if upstream is not None:
                upstream.close()
            return self.err(502, f"upstream HTTP {code}")
        ctype = upstream.headers.get("Content-Type", "")
        if not ctype.startswith("audio/"):
            ctype = MIME.get((t["ext"] or "").lower(), "application/octet-stream")
        self.send_response(upstream.status_code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges",
                         upstream.headers.get("Accept-Ranges", "bytes"))
        for h in ("Content-Length", "Content-Range"):
            if upstream.headers.get(h):
                self.send_header(h, upstream.headers[h])
        self.end_headers()
        if self.command == "HEAD":
            upstream.close()
            return
        try:
            for chunk in upstream.iter_content(65536):
                if chunk:
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # client seeked away / stopped; normal
        finally:
            upstream.close()

    def download(self):
        tid = str(self.body_json().get("track_id") or "")
        t = get_track(tid)
        if not t:
            return self.err(404, "unknown track")
        if t["downloaded_path"] and os.path.exists(t["downloaded_path"]):
            return self.send_json(200, {"job_id": None, "status": "done",
                                        "path": t["downloaded_path"],
                                        "deduped": True})
        with DB_LOCK, db() as c:
            running = c.execute(
                "SELECT id FROM jobs WHERE track_id=? AND status IN "
                "('queued','running')", (tid,)).fetchone()
            if running:
                return self.send_json(202, {"job_id": running["id"],
                                            "status": "running"})
            job_id = str(uuid.uuid4())
            c.execute("INSERT INTO jobs VALUES(?,?,?,?,?,?,?)",
                      (job_id, tid, "queued", "", "", time.time(), time.time()))
        threading.Thread(target=run_download, args=(job_id, tid),
                         daemon=True).start()
        self.send_json(202, {"job_id": job_id, "status": "queued"})

    def job(self, job_id):
        with DB_LOCK, db() as c:
            j = c.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not j:
            return self.err(404, "unknown job")
        self.send_json(200, {"status": j["status"], "path": j["path"],
                             "error": j["error"]})

    def library(self):
        with DB_LOCK, db() as c:
            rows = c.execute("SELECT * FROM tracks WHERE downloaded_path "
                             "IS NOT NULL AND downloaded_path<>'' "
                             "ORDER BY updated_at DESC").fetchall()
        self.send_json(200, {"tracks": [
            {**public_track(r["id"], row_of(r)), "path": r["downloaded_path"]}
            for r in rows if os.path.exists(r["downloaded_path"])]})


def main() -> int:
    if not API_KEY:
        print("FATAL: MUSIC_API_KEY env is required (set it in .env)",
              file=sys.stderr, flush=True)
        return 2
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LIBRARY_DIR.mkdir(parents=True, exist_ok=True)
    init_db()
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log(f"music-api {VERSION} listening on {HOST}:{PORT} "
        f"data={DATA_DIR} library={LIBRARY_DIR}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
