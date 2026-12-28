#!/usr/bin/env python3
"""music — Studio-grade terminal music player for music-api (zero external player deps).

Embedded CoreAudio playback (FLAC/MP3/WAV/Vorbis via miniaudio) + 1024-pt real-time FFT spectrum.

Usage:
  music                      Launch full-screen Studio TUI player
  music -q <关键词>          Launch TUI and search immediately
  music search <关键词>      One-shot CLI search
  music play <关键词>        One-shot CLI play first match (Ctrl+C to stop)
  music download <关键词>    One-shot CLI download first match to server library
  music --repl               Classic line-based REPL mode

Config:
  Env MUSIC_API_URL / MUSIC_API_KEY, or
  ~/.config/music-online/config.json {"url": "...", "key": "..."}
"""
from __future__ import annotations

import array
import atexit
from collections import deque
import http.client
import json
import math
import os
import random
import re
import shlex
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import miniaudio

CONFIG_PATH = Path.home() / ".config" / "music-online" / "config.json"


# ---------------------------------------------------------------------------
# Core Config, API, LRC Parser & Thread-safe mpv IPC Controller
# ---------------------------------------------------------------------------

def load_config() -> tuple[str, str]:
    url = os.environ.get("MUSIC_API_URL", "")
    key = os.environ.get("MUSIC_API_KEY", "")
    if (not url or not key) and CONFIG_PATH.exists():
        try:
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            url = url or cfg.get("url", "")
            key = key or cfg.get("key", "")
        except (ValueError, OSError):
            pass
    return url.rstrip("/"), key


class ApiError(Exception):
    pass


class Api:
    def __init__(self, base: str, key: str):
        if not base or not key:
            raise ApiError(
                "未配置服务地址/Key。设置环境变量 MUSIC_API_URL、MUSIC_API_KEY，"
                f"或写 {CONFIG_PATH}（格式 {{\"url\": \"http://127.0.0.1:8331\", "
                "\"key\": \"...\"})"
            )
        self.base, self.key = base, key

    def call(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        timeout: float = 60,
    ) -> dict:
        req = urllib.request.Request(
            self.base + path,
            method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "X-API-Key": self.key,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                msg = json.loads(e.read() or b"{}").get("error", "")
            except ValueError:
                msg = ""
            raise ApiError(f"服务返回 HTTP {e.code} {msg}".strip()) from None
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            raise ApiError(f"连不上服务 {self.base}：{e}") from None

    def health(self) -> dict:
        req = urllib.request.Request(self.base + "/health", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return json.loads(r.read() or b"{}")
        except Exception as e:
            raise ApiError(f"健康检查失败：{e}") from None

    def search(self, kw: str, source: str = "kuwo,netease", fmt: str = "all") -> list[dict]:
        q = urllib.parse.urlencode({"q": kw, "source": source, "format": fmt})
        return self.call("GET", f"/api/search?{q}", timeout=120).get("tracks", [])

    def stream_url(self, track_id: str) -> str:
        return self.base + self.call("POST", f"/api/tracks/{track_id}/play-url", {})["url"]

    def lyric(self, track_id: str) -> str:
        return self.call("GET", f"/api/tracks/{track_id}/lyric", timeout=20).get("lyric", "") or ""

    def library(self) -> list[dict]:
        return self.call("GET", "/api/library", timeout=20).get("tracks", [])

    def start_download(self, track_id: str) -> dict:
        return self.call("POST", "/api/download", {"track_id": track_id}, timeout=30)

    def job_status(self, job_id: str) -> dict:
        return self.call("GET", f"/api/jobs/{job_id}", timeout=20)


SPECTRUM_NBANDS = 24
AUDIO_RATE = 44100
AUDIO_CHANNELS = 2
FFT_SIZE = 1024


class FftAnalyzer:
    """Fast pure-Python 1024-point Radix-2 Cooley-Tukey FFT binned into 24 logarithmic RTA bands."""

    def __init__(self, sample_rate: int = AUDIO_RATE, n: int = FFT_SIZE, nbands: int = SPECTRUM_NBANDS):
        self.n = n
        self.nbands = nbands
        self.hann = [0.5 * (1.0 - math.cos(2.0 * math.pi * i / (n - 1))) for i in range(n)]
        bits = int(math.log2(n))
        self.bitrev = [int(f"{i:0{bits}b}"[::-1], 2) for i in range(n)]
        self.twiddles: list[tuple[int, int, list[complex]]] = []
        step = 2
        while step <= n:
            half = step >> 1
            ang = -2.0 * math.pi / step
            ws = [complex(math.cos(ang * k), math.sin(ang * k)) for k in range(half)]
            self.twiddles.append((step, half, ws))
            step <<= 1

        # Precompute 24 logarithmic frequency bin spans (43 Hz .. 16 kHz)
        f_min, f_max = 43.0, 16000.0
        bin_hz = sample_rate / n
        max_bin = (n // 2) - 1
        edges = [f_min * ((f_max / f_min) ** (i / nbands)) for i in range(nbands + 1)]
        self.band_bins: list[tuple[int, int]] = []
        self.tilt_db: list[float] = []
        for i in range(nbands):
            b0 = max(1, min(max_bin, int(round(edges[i] / bin_hz))))
            b1 = max(b0 + 1, min(max_bin + 1, int(round(edges[i + 1] / bin_hz)) + 1))
            self.band_bins.append((b0, b1))
            # Studio RTA pink-noise tilt compensation (+0 dB bass -> +16 dB air)
            self.tilt_db.append((i / max(1, nbands - 1)) * 16.0)

    def compute_bands(self, samples: list[float]) -> list[float]:
        n = self.n
        if len(samples) < n:
            return [0.0] * self.nbands
        hann = self.hann
        br = self.bitrev
        a = [complex(samples[br[i]] * hann[br[i]], 0.0) for i in range(n)]
        for step, half, ws in self.twiddles:
            for i in range(0, n, step):
                for k in range(half):
                    u = a[i + k]
                    v = a[i + k + half] * ws[k]
                    a[i + k] = u + v
                    a[i + k + half] = u - v

        inv = 2.0 / n
        mags = [abs(a[k]) * inv for k in range(n // 2)]
        out: list[float] = []
        for (b0, b1), tilt in zip(self.band_bins, self.tilt_db):
            # RMS energy across bins in band
            sq = 0.0
            for k in range(b0, b1):
                m = mags[k]
                sq += m * m
            rms = math.sqrt(sq / max(1, b1 - b0))
            if rms <= 1e-7:
                out.append(0.0)
                continue
            db = 20.0 * math.log10(rms) + tilt
            norm = max(0.0, min(1.0, (db + 52.0) / 44.0))
            out.append(norm ** 1.25)
        return out


_FFT = FftAnalyzer()


def _parse_flac_streaminfo(hdr: bytes) -> tuple[int | None, int | None, float | None]:
    """Parse FLAC STREAMINFO header -> (sample_rate, bits_per_sample, duration_sec)."""
    if len(hdr) < 42 or hdr[:4] != b"fLaC":
        return None, None, None
    block_type = hdr[4] & 0x7F
    if block_type != 0:
        return None, None, None
    # Bytes 8..41 are the 34-byte STREAMINFO payload; bytes 18..25 pack rate/ch/bits/samples
    val = int.from_bytes(hdr[18:26], "big")
    sample_rate = (val >> 44) & 0xFFFFF
    bits_per_sample = ((val >> 36) & 0x1F) + 1
    total_samples = val & 0xFFFFFFFFF
    if sample_rate <= 0:
        return None, None, None
    dur = (total_samples / sample_rate) if total_samples > 0 else None
    return sample_rate, bits_per_sample, dur


class HttpRangeSource(miniaudio.StreamableSource):
    """Block-cached HTTP Range stream with background read-ahead prefetch and instant seek."""

    CHUNK = 262144  # 256 KB per Range block
    MAX_CACHED_BLOCKS = 256  # up to 64 MB in-memory LRU

    def __init__(self, url: str):
        self.url = url
        self.u = urllib.parse.urlsplit(url)
        self.path = self.u.path + (f"?{self.u.query}" if self.u.query else "")
        self.pos = 0
        self.total_size = 0
        self.blocks: dict[int, bytes] = {}
        self._lru: deque[int] = deque()
        self._lock = threading.Lock()
        self._aborted = False
        self._conn: http.client.HTTPConnection | None = None
        self._pf_conn: http.client.HTTPConnection | None = None
        self._pf_target: int | None = None
        self._pf_event = threading.Event()
        self.detected_sr: int | None = None
        self.detected_bits: int | None = None
        self.detected_dur: float | None = None
        self.content_type: str = ""

        # Prime block 0 immediately (gets Content-Length & header info in 1 RTT)
        b0 = self._fetch_block(0, use_prefetch_conn=False)
        sr, bits, dur = _parse_flac_streaminfo(b0)
        self.detected_sr, self.detected_bits, self.detected_dur = sr, bits, dur

        self._pf_thread = threading.Thread(target=self._prefetch_loop, daemon=True)
        self._pf_thread.start()
        self._trigger_prefetch(1)

    def _make_conn(self) -> http.client.HTTPConnection:
        cls = http.client.HTTPSConnection if self.u.scheme == "https" else http.client.HTTPConnection
        port = self.u.port or (443 if self.u.scheme == "https" else 80)
        return cls(self.u.hostname, port, timeout=15)

    def _trigger_prefetch(self, idx: int) -> None:
        if self._aborted:
            return
        if self.total_size and idx * self.CHUNK >= self.total_size:
            return
        with self._lock:
            if idx in self.blocks:
                return
            self._pf_target = idx
        self._pf_event.set()

    def _prefetch_loop(self) -> None:
        while not self._aborted:
            self._pf_event.wait(timeout=0.5)
            self._pf_event.clear()
            if self._aborted:
                break
            with self._lock:
                tgt = self._pf_target
                self._pf_target = None
            if tgt is None:
                continue
            # Prefetch up to 2 blocks ahead sequentially
            for b in (tgt, tgt + 1):
                if self._aborted:
                    break
                if self.total_size and b * self.CHUNK >= self.total_size:
                    break
                with self._lock:
                    if b in self.blocks:
                        continue
                try:
                    self._fetch_block(b, use_prefetch_conn=True)
                except Exception:
                    break

    def _store_block(self, idx: int, data: bytes) -> None:
        with self._lock:
            if idx not in self.blocks:
                self.blocks[idx] = data
                self._lru.append(idx)
                while len(self._lru) > self.MAX_CACHED_BLOCKS:
                    old = self._lru.popleft()
                    if old != 0:  # keep header block 0 always cached for fast seeks
                        self.blocks.pop(old, None)

    def _fetch_block(self, idx: int, use_prefetch_conn: bool = False) -> bytes:
        if self._aborted:
            return b""
        with self._lock:
            cached = self.blocks.get(idx)
            if cached is not None:
                return cached
        start = idx * self.CHUNK
        if self.total_size and start >= self.total_size:
            return b""
        end = start + self.CHUNK - 1
        if self.total_size:
            end = min(end, self.total_size - 1)

        conn_attr = "_pf_conn" if use_prefetch_conn else "_conn"
        for attempt in range(2):
            if self._aborted:
                return b""
            conn = getattr(self, conn_attr)
            try:
                if conn is None:
                    conn = self._make_conn()
                    setattr(self, conn_attr, conn)
                conn.request(
                    "GET",
                    self.path,
                    headers={"Range": f"bytes={start}-{end}", "Connection": "keep-alive"},
                )
                resp = conn.getresponse()
                data = resp.read()
                if not self.content_type:
                    self.content_type = resp.getheader("Content-Type") or ""
                if resp.status == 206:
                    cr = resp.getheader("Content-Range") or ""
                    m = re.search(r"/(\d+)$", cr)
                    if m:
                        self.total_size = int(m.group(1))
                    self._store_block(idx, data)
                    return data
                if resp.status == 200:
                    self.total_size = len(data)
                    for bi in range(0, len(data), self.CHUNK):
                        self._store_block(bi // self.CHUNK, data[bi:bi + self.CHUNK])
                    with self._lock:
                        return self.blocks.get(idx, b"")
                raise ApiError(f"音频流返回 HTTP {resp.status}")
            except ApiError:
                raise
            except Exception:
                try:
                    if conn:
                        conn.close()
                except Exception:
                    pass
                setattr(self, conn_attr, None)
                if attempt == 1 or self._aborted:
                    if self._aborted:
                        return b""
                    raise ApiError("音频流网络读取失败") from None
        return b""

    def read(self, num_bytes: int) -> bytes:
        if self._aborted or (self.total_size and self.pos >= self.total_size):
            return b""
        out = bytearray()
        while len(out) < num_bytes and not self._aborted:
            if self.total_size and self.pos >= self.total_size:
                break
            bidx = self.pos // self.CHUNK
            boff = self.pos % self.CHUNK
            blk = self._fetch_block(bidx, use_prefetch_conn=False)
            if not blk or boff >= len(blk):
                break
            take = min(num_bytes - len(out), len(blk) - boff)
            out.extend(blk[boff:boff + take])
            self.pos += take
            self._trigger_prefetch(bidx + 1)
        return bytes(out)

    def seek(self, offset: int, origin: miniaudio.SeekOrigin) -> bool:
        if self._aborted:
            return False
        if origin == miniaudio.SeekOrigin.START:
            new_pos = offset
        elif origin == miniaudio.SeekOrigin.CURRENT:
            new_pos = self.pos + offset
        elif origin == miniaudio.SeekOrigin.END:
            if not self.total_size:
                return False
            new_pos = self.total_size + offset
        else:
            return False
        if new_pos < 0 or (self.total_size and new_pos > self.total_size):
            return False
        self.pos = new_pos
        return True

    def abort(self) -> None:
        self._aborted = True
        self._pf_event.set()
        for attr in ("_conn", "_pf_conn"):
            c = getattr(self, attr, None)
            if c is not None:
                try:
                    c.close()
                except Exception:
                    pass
                setattr(self, attr, None)

    def close(self) -> None:
        # Called by miniaudio when a decoder generator closes (including during seek);
        # keep block cache & connections alive until explicit abort().
        pass


class AudioEngine:
    """Zero-external-dependency CoreAudio playback + 1024-pt real-time FFT engine via miniaudio."""

    def __init__(self, enable_spectrum: bool = True):
        self.enable_spectrum = enable_spectrum
        self._device: miniaudio.PlaybackDevice | None = None
        self._cb_gen = None
        self._lock = threading.Lock()
        self._buf_lock = threading.Lock()
        self._pcm_queue: deque[array.array] = deque()
        self._wake = threading.Event()
        self._shutdown = False

        # Playback state
        self._session_id: int = 0
        self._active_url: str = ""
        self._active_ext: str = ""
        self._active_title: str = ""
        self._source: HttpRangeSource | None = None
        self._duration: float = 0.0
        self._played_frames: int = 0
        self._paused: bool = False
        self._idle: bool = True
        self._seeking: bool = False
        self._eof_decoded: bool = False
        self._pending_seek_frame: int | None = None
        self._volume: int = 80
        self._muted: bool = False
        self._codec_name: str = ""
        self._audio_info: str = ""
        self._last_error: str = ""

        # Live PCM ring buffer for 1024-pt FFT (zero latency, straight from CoreAudio output)
        self._fft_ring: deque[float] = deque([0.0] * FFT_SIZE, maxlen=FFT_SIZE)
        self._fft_lock = threading.Lock()
        self._fft_ts: float = 0.0

        self._decode_thread: threading.Thread | None = None
        atexit.register(self.quit)

    def is_running(self) -> bool:
        return self._device is not None and not self._shutdown

    def _ensure_device(self) -> None:
        if self._device is not None:
            return
        self._device = miniaudio.PlaybackDevice(
            output_format=miniaudio.SampleFormat.FLOAT32,
            nchannels=AUDIO_CHANNELS,
            sample_rate=AUDIO_RATE,
            buffersize_msec=100,
        )
        self._cb_gen = self._audio_callback()
        next(self._cb_gen)  # prime generator before PlaybackDevice.start()
        self._device.start(self._cb_gen)
        self._apply_volume_locked()
        if self._decode_thread is None or not self._decode_thread.is_alive():
            self._decode_thread = threading.Thread(target=self._decode_loop, daemon=True)
            self._decode_thread.start()

    def _apply_volume_locked(self) -> None:
        if self._device is None:
            return
        gain = 0.0 if self._muted else max(0.0, min(1.0, self._volume / 100.0))
        try:
            self._device.set_master_volume(gain)
        except Exception:
            pass

    def _audio_callback(self):
        """Real-time CoreAudio generator: memory-only, never touches HTTP or decoder."""
        carry = array.array("f")
        carry_off = 0
        frame_count = yield b""
        while not self._shutdown:
            need_floats = max(0, int(frame_count)) * AUDIO_CHANNELS
            if self._paused or self._idle or self._seeking or need_floats == 0:
                frame_count = yield array.array("f", [0.0] * need_floats)
                continue

            out = array.array("f")
            # Drain carry-over first
            if carry_off < len(carry):
                take = min(need_floats, len(carry) - carry_off)
                out.extend(carry[carry_off:carry_off + take])
                carry_off += take
                if carry_off >= len(carry):
                    carry = array.array("f")
                    carry_off = 0

            # Pull pre-decoded chunks from ring buffer
            with self._buf_lock:
                while len(out) < need_floats and self._pcm_queue:
                    blk = self._pcm_queue.popleft()
                    rem = need_floats - len(out)
                    if len(blk) <= rem:
                        out.extend(blk)
                    else:
                        out.extend(blk[:rem])
                        carry = blk
                        carry_off = rem
                eof_now = self._eof_decoded and not self._pcm_queue and carry_off >= len(carry)

            got_frames = len(out) // AUDIO_CHANNELS
            if got_frames > 0:
                self._played_frames += got_frames
                if self.enable_spectrum:
                    # Downmix stereo to mono for real-time 1024-pt FFT
                    mono = [0.5 * (out[i] + out[i + 1]) for i in range(0, got_frames * 2, 2)]
                    with self._fft_lock:
                        self._fft_ring.extend(mono)
                        self._fft_ts = time.monotonic()

            if len(out) < need_floats:
                out.extend([0.0] * (need_floats - len(out)))
                if eof_now and not self._seeking:
                    self._idle = True

            frame_count = yield out

    def _format_hint(self, ext: str, ct: str) -> miniaudio.FileFormat:
        e = (ext or "").lower()
        c = (ct or "").lower()
        if e == "flac" or "flac" in c:
            return miniaudio.FileFormat.FLAC
        if e == "mp3" or "mpeg" in c or "mp3" in c:
            return miniaudio.FileFormat.MP3
        if e == "wav" or "wav" in c:
            return miniaudio.FileFormat.WAV
        if e in ("ogg", "oga") or "ogg" in c or "vorbis" in c:
            return miniaudio.FileFormat.VORBIS
        return miniaudio.FileFormat.UNKNOWN

    def _decode_loop(self) -> None:
        cur_sid = 0
        gen = None
        src: HttpRangeSource | None = None
        fmt_hint = miniaudio.FileFormat.UNKNOWN

        def close_gen() -> None:
            nonlocal gen
            if gen is not None:
                try:
                    gen.close()
                except Exception:
                    pass
                gen = None

        while not self._shutdown:
            # Check for new load session
            if self._session_id != cur_sid:
                close_gen()
                if src is not None:
                    src.abort()
                    src = None
                with self._lock:
                    cur_sid = self._session_id
                    url = self._active_url
                    ext = self._active_ext
                    self._pending_seek_frame = None
                    self._seeking = False
                    self._eof_decoded = False
                if not url:
                    self._wake.wait(0.1)
                    self._wake.clear()
                    continue
                try:
                    src = HttpRangeSource(url)
                    with self._lock:
                        if cur_sid != self._session_id:
                            src.close()
                            src = None
                            continue
                        self._source = src
                        if src.detected_dur:
                            self._duration = src.detected_dur
                        if src.detected_sr:
                            bits_s = f" {src.detected_bits}b" if src.detected_bits else ""
                            self._audio_info = f"{src.detected_sr / 1000.0:g}kHz{bits_s}"
                        else:
                            self._audio_info = "44.1kHz"
                        self._codec_name = (ext or "audio").lower()
                    fmt_hint = self._format_hint(ext, src.content_type)
                    gen = miniaudio.stream_any(
                        src,
                        source_format=fmt_hint,
                        output_format=miniaudio.SampleFormat.FLOAT32,
                        nchannels=AUDIO_CHANNELS,
                        sample_rate=AUDIO_RATE,
                        frames_to_read=1024,
                        seek_frame=0,
                    )
                    self._last_error = ""
                except Exception as e:
                    close_gen()
                    if src is not None:
                        src.close()
                        src = None
                    if cur_sid == self._session_id:
                        self._last_error = str(e)
                        self._eof_decoded = True
                        self._idle = True
                    continue

            # Handle pending seek immediately
            if self._pending_seek_frame is not None and src is not None:
                with self._lock:
                    target = self._pending_seek_frame
                    self._pending_seek_frame = None
                if target is not None:
                    close_gen()
                    with self._buf_lock:
                        self._pcm_queue.clear()
                    try:
                        src.seek(0, miniaudio.SeekOrigin.START)
                        gen = miniaudio.stream_any(
                            src,
                            source_format=fmt_hint,
                            output_format=miniaudio.SampleFormat.FLOAT32,
                            nchannels=AUDIO_CHANNELS,
                            sample_rate=AUDIO_RATE,
                            frames_to_read=1024,
                            seek_frame=target,
                        )
                        self._played_frames = target
                        self._eof_decoded = False
                        self._idle = False
                    except Exception as e:
                        self._last_error = f"seek 失败：{e}"
                    finally:
                        self._seeking = False
                    continue

            if gen is None or self._eof_decoded:
                self._wake.wait(0.05)
                self._wake.clear()
                continue

            # Keep pre-decoded buffer topped up (~0.6s ahead) without over-buffering
            with self._buf_lock:
                qlen = len(self._pcm_queue)
            if qlen >= 26:
                self._wake.wait(0.015)
                self._wake.clear()
                continue

            try:
                chunk = gen.send(1024)
                if cur_sid != self._session_id:
                    continue
                if len(chunk) == 0:
                    self._eof_decoded = True
                    continue
                if not isinstance(chunk, array.array):
                    chunk = array.array("f", chunk)
                with self._buf_lock:
                    if not self._seeking and cur_sid == self._session_id:
                        self._pcm_queue.append(chunk)
            except StopIteration:
                if cur_sid == self._session_id:
                    self._eof_decoded = True
            except Exception as e:
                if cur_sid == self._session_id:
                    self._last_error = str(e)
                    self._eof_decoded = True

        close_gen()
        if src is not None:
            src.abort()

    def load(self, url: str, ext: str = "", duration: float = 0.0, title: str = "") -> None:
        with self._lock:
            self._ensure_device()
            if self._source is not None:
                self._source.abort()
                self._source = None
            with self._buf_lock:
                self._pcm_queue.clear()
            self._session_id += 1
            self._active_url = url
            self._active_ext = ext
            self._active_title = title or url
            self._duration = float(duration or 0.0)
            self._played_frames = 0
            self._paused = False
            self._idle = False
            self._seeking = False
            self._eof_decoded = False
            self._pending_seek_frame = None
            self._audio_info = ""
            self._last_error = ""
            self._apply_volume_locked()
        self._wake.set()

    def cmd(self, *args: Any) -> Any:
        if not args:
            return None
        op = args[0]
        if op == "loadfile":
            url = str(args[1])
            self.load(url)
        elif op == "cycle" and len(args) > 1 and args[1] == "pause":
            self._paused = not self._paused
        elif op == "set_property" and len(args) > 2:
            prop, val = args[1], args[2]
            if prop == "pause":
                self._paused = bool(val)
            elif prop == "volume":
                self._volume = max(0, min(100, int(round(float(val)))))
                self._apply_volume_locked()
            elif prop == "mute":
                self._muted = bool(val)
                self._apply_volume_locked()
        elif op == "seek" and len(args) > 1:
            amount = float(args[1])
            mode = str(args[2]) if len(args) > 2 else "relative"
            cur_sec = self._played_frames / AUDIO_RATE
            target_sec = (cur_sec + amount) if mode == "relative" else amount
            if self._duration > 0:
                target_sec = max(0.0, min(self._duration - 0.5, target_sec))
            else:
                target_sec = max(0.0, target_sec)
            with self._lock:
                self._seeking = True
                self._pending_seek_frame = int(target_sec * AUDIO_RATE)
            with self._buf_lock:
                self._pcm_queue.clear()
            self._wake.set()
        elif op == "stop":
            with self._lock:
                if self._source is not None:
                    self._source.abort()
                    self._source = None
                self._session_id += 1
                self._active_url = ""
                self._idle = True
                self._paused = False
            with self._buf_lock:
                self._pcm_queue.clear()
            self._wake.set()
        elif op == "quit":
            self.quit()
        return None

    def get(self, prop: str, start: bool = False) -> Any:
        snap = self.snapshot()
        return snap.get(prop)

    def snapshot(self) -> dict[str, Any]:
        if self._device is None or self._shutdown:
            return {"running": False}
        pos = self._played_frames / AUDIO_RATE if not self._idle else None
        return {
            "running": True,
            "time-pos": pos,
            "duration": self._duration if self._duration > 0 else None,
            "pause": self._paused,
            "idle-active": self._idle,
            "core-idle": self._paused or self._idle or self._seeking,
            "volume": float(self._volume),
            "mute": self._muted,
            "media-title": self._active_title if not self._idle else None,
            "audio-codec-name": self._codec_name,
            "audio-info": self._audio_info,
            "error": self._last_error,
        }

    def get_spectrum_bands(self) -> tuple[list[float], bool]:
        """Compute genuine 24-band logarithmic FFT spectrum from live CoreAudio PCM samples."""
        if not self.enable_spectrum or self._paused or self._idle or self._seeking:
            return [0.0] * SPECTRUM_NBANDS, False
        if (time.monotonic() - self._fft_ts) > 0.35:
            return [0.0] * SPECTRUM_NBANDS, False
        with self._fft_lock:
            buf = list(self._fft_ring)
        return _FFT.compute_bands(buf), True

    def quit(self) -> None:
        if self._shutdown:
            return
        self._shutdown = True
        self._idle = True
        self._paused = True
        with self._lock:
            if self._source is not None:
                self._source.abort()
                self._source = None
        self._wake.set()
        if self._decode_thread and self._decode_thread.is_alive():
            self._decode_thread.join(timeout=1.0)
        if self._device is not None:
            try:
                self._device.stop()
            except Exception:
                pass
            try:
                self._device.close()
            except Exception:
                pass
            self._device = None


def fmt_dur(sec: float | int | None) -> str:
    if sec is None:
        return "--:--"
    s = max(0, int(sec))
    return f"{s // 60:02d}:{s % 60:02d}"


def trunc_cells(text: str, max_cells: int) -> str:
    if max_cells <= 1:
        return text[:max_cells]
    w = 0
    out: list[str] = []
    for ch in text:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > max_cells - 1:
            return "".join(out) + "…"
        out.append(ch)
        w += cw
    return "".join(out)


_LRC_TS_RE = re.compile(r"\[(\d{1,3}):(\d{2})(?:[.:](\d{1,3}))?\]")
_LRC_OFFSET_RE = re.compile(r"^\[offset:\s*([+-]?\d+)\s*\]$", re.IGNORECASE)
_LRC_META_RE = re.compile(r"^\[(?:ti|ar|al|by|length|re|ve|id|hash|sign|qq|total):.*\]$", re.IGNORECASE)


@dataclass
class LyricEntry:
    ts: float | None
    text: str


def parse_lrc(raw: str) -> tuple[list[LyricEntry], bool]:
    if not raw or not raw.strip():
        return [], False
    text = raw.lstrip("\ufeff")
    offset_sec = 0.0
    timed: list[LyricEntry] = []
    plain: list[LyricEntry] = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        m_off = _LRC_OFFSET_RE.match(line)
        if m_off:
            try:
                offset_sec = int(m_off.group(1)) / 1000.0
            except ValueError:
                pass
            continue
        if _LRC_META_RE.match(line):
            continue
        matches = list(_LRC_TS_RE.finditer(line))
        if matches:
            lyric_text = _LRC_TS_RE.sub("", line).strip()
            if not lyric_text:
                continue
            for m in matches:
                mins = int(m.group(1))
                secs = int(m.group(2))
                frac_str = m.group(3) or "0"
                if len(frac_str) == 1:
                    frac = int(frac_str) / 10.0
                elif len(frac_str) == 2:
                    frac = int(frac_str) / 100.0
                else:
                    frac = int(frac_str[:3]) / 1000.0
                ts = max(0.0, mins * 60 + secs + frac + offset_sec)
                timed.append(LyricEntry(ts=ts, text=lyric_text))
        else:
            plain.append(LyricEntry(ts=None, text=line))

    if timed:
        timed.sort(key=lambda e: e.ts if e.ts is not None else 0.0)
        return timed, True
    return plain, False


def find_lyric_index(entries: list[LyricEntry], pos: float) -> int:
    idx = -1
    for i, e in enumerate(entries):
        if e.ts is not None and pos + 0.15 >= e.ts:
            idx = i
        elif e.ts is not None and e.ts > pos + 0.15:
            break
    return idx


# ---------------------------------------------------------------------------
# Award-Grade Hi-Fi Studio TUI Player (Braun / Teenage Engineering Aesthetic)
# Pure Monochrome Geometric Iconography — Zero Color Emojis
# ---------------------------------------------------------------------------

def build_tui_app(api: Api, initial_query: str = ""):
    from rich.text import Text
    from textual import events, work
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.message import Message
    from textual.widgets import ContentSwitcher, DataTable, Input, Static

    # Design Tokens — Warm Obsidian Console × Signal Vermilion × Brushed Gold
    C_VOID = "#0B0B0D"
    C_SURFACE = "#121216"
    C_RAISED = "#1A1A20"
    C_RULE = "#25252E"
    C_INK = "#F2EFE9"
    C_INK2 = "#948F86"
    C_DIM = "#524E49"
    C_VERMILION = "#F06434"
    C_VERMILION_HI = "#FF8559"
    C_GOLD = "#E5B454"
    C_SAGE = "#5EB88A"
    C_SKY = "#74A8D8"
    C_ERR = "#E85D5D"

    SPINNER = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
    BAR_GLYPHS = " ▁▂▃▄▅▆▇█"

    # Cohesive monochrome geometric iconography (pure text presentation)
    PLAY_MODES = [
        ("repeat_all", "列表循环", "↻", "列表"),
        ("repeat_one", "单曲循环", "↺", "单曲"),
        ("sequential", "顺序播放", "→", "顺序"),
        ("shuffle", "随机播放", "⇄", "随机"),
    ]

    SOURCES = [
        ("酷我+网易", "kuwo,netease"),
        ("仅酷我", "kuwo"),
        ("仅网易云", "netease"),
        ("全源", "all"),
    ]

    FORMATS = [
        ("全部音质", "all"),
        ("无损 FLAC", "flac"),
        ("MP3", "mp3"),
    ]

    # 8-frame rotating Hi-Fi vinyl turntable disc (crisp box + braille groove shimmer)
    VINYL_GROOVE = [
        ("╭─◌─╮", "│ ◉ │", "╰─◌─╯"),
        ("╭──◌╮", "│ ◉ │", "╰◌──╯"),
        ("╭───╮", "│ ◉◌│", "╰───╯"),
        ("╭───╮", "│ ◉ │", "╰──◌╯"),
        ("╭─◌─╮", "│ ◉ │", "╰─◌─╯"),
        ("╭◌──╮", "│ ◉ │", "╰──◌╯"),
        ("╭───╮", "│◌◉ │", "╰───╯"),
        ("╭──◌╮", "│ ◉ │", "╰◌──╯"),
    ]

    class TrackTable(DataTable):
        """DataTable forwarding Left/Right arrows to playback seek."""

        def action_cursor_left(self) -> None:
            self.app.action_seek_back()

        def action_cursor_right(self) -> None:
            self.app.action_seek_forward()

        def action_scroll_left(self) -> None:
            self.app.action_seek_back()

        def action_scroll_right(self) -> None:
            self.app.action_seek_forward()

    class BrandMark(Static):
        """Animated 4-bar monochrome acoustic emblem + spaced wordmark (driven by real audio)."""

        can_focus = False

        def __init__(self, **kwargs: Any) -> None:
            super().__init__("", **kwargs)
            self.levels = [0.12, 0.12, 0.12, 0.12]
            self.render_mark(playing=False, loading=False, phase=0.0, bands=None)

        def render_mark(
            self,
            playing: bool,
            loading: bool,
            phase: float,
            bands: list[float] | None = None,
        ) -> None:
            targets = [0.12, 0.12, 0.12, 0.12]
            if playing and bands and len(bands) >= 4:
                q = len(bands) // 4
                targets = [
                    max(0.14, sum(bands[0:q]) / q),
                    max(0.14, sum(bands[q:2 * q]) / q),
                    max(0.14, sum(bands[2 * q:3 * q]) / q),
                    max(0.14, sum(bands[3 * q:]) / max(1, len(bands) - 3 * q)),
                ]
            elif playing:
                targets = [
                    0.35 + 0.55 * abs(math.sin(phase * 1.9 + i * 1.15))
                    for i in range(4)
                ]
            elif loading:
                idx = int(phase * 4.0) % 4
                targets = [0.75 if i == idx else 0.18 for i in range(4)]

            for i in range(4):
                alpha = 0.55 if targets[i] > self.levels[i] else 0.22
                self.levels[i] += (targets[i] - self.levels[i]) * alpha

            t = Text()
            bar_color = C_VERMILION if playing else (C_GOLD if loading else C_DIM)
            for lvl in self.levels:
                g = BAR_GLYPHS[max(1, min(8, int(round(lvl * 8))))]
                t.append(g, style=f"bold {bar_color}")
            t.append("  M U S I C", style=f"bold {C_INK}")
            self.update(t)

    class StudioStage(Static):
        """Now-playing Hi-Fi vinyl turntable disc + track metadata header."""

        can_focus = False

        def __init__(self, **kwargs: Any) -> None:
            super().__init__("", **kwargs)
            self.track: dict | None = None
            self.audio_info: str = ""
            self.playing: bool = False
            self.paused: bool = False
            self.loading: bool = False
            self.phase: float = 0.0

        def set_context(
            self,
            track: dict | None,
            audio_info: str,
            playing: bool,
            paused: bool,
            loading: bool,
        ) -> None:
            self.track = track
            self.audio_info = audio_info
            self.playing = playing
            self.paused = paused
            self.loading = loading

        def render_frame(self, phase: float) -> None:
            self.phase = phase
            w = max(28, self.size.width)
            text_w = max(14, w - 10)
            out = Text()

            if not self.track:
                out.append("  ╭───╮   ", style=C_DIM)
                out.append(trunc_cells("待机 · Studio Ready", text_w) + "\n", style=f"bold {C_INK2}")
                out.append("  │ ○ │   ", style=C_DIM)
                out.append(trunc_cells("按 / 检索 · Enter 播放", text_w) + "\n", style=C_DIM)
                out.append("  ╰───╯   ", style=C_DIM)
                out.append("─" * min(20, text_w), style="#22222A")
                self.update(out)
                return

            if self.playing and not self.paused and not self.loading:
                fi = int(phase * 3.2) % len(VINYL_GROOVE)
                r0, r1, r2 = VINYL_GROOVE[fi]
                disc_style = C_VERMILION
                hub_style = f"bold {C_GOLD}"
            elif self.loading:
                fi = int(phase * 5.0) % len(VINYL_GROOVE)
                r0, r1, r2 = VINYL_GROOVE[fi]
                disc_style = C_GOLD
                hub_style = f"bold {C_INK}"
            else:
                r0, r1, r2 = ("╭───╮", "│ ❚ │", "╰───╯")
                disc_style = C_DIM
                hub_style = C_INK2

            title = trunc_cells(str(self.track.get("name", "")), text_w)
            sub_parts = [p for p in (self.track.get("artist"), self.track.get("album")) if p]
            sub = trunc_cells(" · ".join(sub_parts), text_w)

            ext = (self.track.get("ext") or "?").upper()
            src = str(self.track.get("src") or "")
            size_txt = str(self.track.get("size_text") or "")

            out.append(f"  {r0}   ", style=disc_style)
            out.append(title, style=f"bold {C_INK}")
            out.append("\n")

            out.append(f"  {r1[:2]}", style=disc_style)
            out.append(r1[2:3], style=hub_style)
            out.append(f"{r1[3:]}   ", style=disc_style)
            out.append(sub, style=C_INK2)
            out.append("\n")

            out.append(f"  {r2}   ", style=disc_style)
            out.append(ext, style=f"bold {C_GOLD}" if ext == "FLAC" else f"bold {C_SKY}")
            compact_size = size_txt.replace(" MB", "MB")
            meta_rest = " · ".join(p for p in (compact_size, src, self.audio_info) if p)
            if meta_rest:
                out.append(" · " + trunc_cells(meta_rest, max(8, text_w - len(ext) - 3)), style=C_DIM)

            self.update(out)

        def on_resize(self, _event: events.Resize) -> None:
            self.render_frame(self.phase)

    class SpectrumPanel(Static):
        """Multi-row real-time Hi-Fi Studio RTA spectrum analyzer with peak-hold physics."""

        can_focus = False

        class CycleModeRequested(Message):
            pass

        def __init__(self, **kwargs: Any) -> None:
            super().__init__("", **kwargs)
            self.num_bars = 20
            self.levels = [0.0] * 32
            self.peaks = [0.0] * 32
            self.peak_hold = [0.0] * 32
            self.mode = "compact"  # compact | expanded | hidden
            self.is_live = False
            self.phase = 0.0

        def on_click(self, _event: events.Click) -> None:
            self.post_message(self.CycleModeRequested())

        def is_decaying(self) -> bool:
            return any(v > 0.015 for v in self.levels) or any(p > 0.015 for p in self.peaks)

        def _resample_bands(self, bands12: list[float], n: int) -> list[float]:
            """Smoothly interpolate 12 logarithmic audio bands to `n` display bars."""
            if n <= 1:
                return [bands12[0] if bands12 else 0.0]
            out: list[float] = []
            max_i = len(bands12) - 1
            for i in range(n):
                pos = (i / (n - 1)) * max_i
                lo = int(math.floor(pos))
                hi = min(max_i, lo + 1)
                frac = pos - lo
                # Cosine interpolation for organic studio RTA curve
                mu = (1.0 - math.cos(frac * math.pi)) * 0.5
                out.append(bands12[lo] * (1.0 - mu) + bands12[hi] * mu)
            return out

        def render_frame(
            self,
            bands12: list[float],
            is_live: bool,
            playing: bool,
            loading: bool,
            muted: bool,
            phase: float,
            dt: float = 0.05,
        ) -> None:
            self.phase = phase
            self.is_live = is_live and playing and not muted

            w = max(28, self.size.width)
            h = max(6, self.size.height)
            expanded = self.mode == "expanded"

            # Layout geometry: 1 header + bar_rows + 1 freq axis (+ bottom border handled by CSS)
            left_gutter = 5 if expanded else 2
            right_gutter = 2
            inner_w = max(14, w - left_gutter - right_gutter)

            # Choose bar width (2-char chunky Hi-Fi LED columns when wide, else 1-char crisp bars)
            if inner_w >= 46:
                bar_w, gap_w = 2, 1
            else:
                bar_w, gap_w = 1, 1
            stride = bar_w + gap_w
            n = max(8, min(32, (inner_w + gap_w) // stride))
            self.num_bars = n

            # Compute targets from real 12-band DSP audio (or gentle buffering wave)
            if playing and not loading and not muted:
                if is_live:
                    targets = self._resample_bands(bands12, n)
                else:
                    # Fallback if a custom mpv build lacks lavfi
                    targets = [
                        min(1.0, max(0.06, (0.45 * abs(math.sin(phase * 2.5 + i * 0.5)) + 0.25 * abs(math.cos(phase * 4.1 - i * 0.8))) * (1.0 - 0.35 * abs((i / max(1, n - 1)) * 2 - 1))))
                        for i in range(n)
                    ]
            elif loading:
                pos = (phase * 7.0) % n
                targets = [max(0.04, 0.55 * math.exp(-((min(abs(i - pos), n - abs(i - pos))) ** 2) / 3.8)) for i in range(n)]
            else:
                targets = [0.0] * n

            # Smooth physics: snappy attack, smooth studio release, peak-hold gravity
            for i in range(n):
                tgt = targets[i]
                cur = self.levels[i]
                alpha = 0.68 if tgt > cur else 0.24
                nxt = cur + (tgt - cur) * alpha
                if nxt < 0.01:
                    nxt = 0.0
                self.levels[i] = nxt

                if nxt >= self.peaks[i]:
                    self.peaks[i] = nxt
                    self.peak_hold[i] = 0.28  # hold peak for 280ms
                else:
                    if self.peak_hold[i] > 0:
                        self.peak_hold[i] = max(0.0, self.peak_hold[i] - dt)
                    else:
                        self.peaks[i] = max(nxt, self.peaks[i] - dt * 0.85)
                        if self.peaks[i] < 0.01:
                            self.peaks[i] = 0.0

            # Available rows for vertical bars (subtract 1 header + 1 freq axis)
            bar_rows = max(3, h - 3)
            out = Text()

            # Header row
            out.append("  RTA", style=f"bold {C_INK2}")
            out.append(" · 实时频谱", style=C_DIM)
            if self.is_live:
                out.append("  ● LIVE", style=f"bold {C_SAGE}")
            elif loading:
                out.append("  ◌ SYNC", style=C_GOLD)
            elif muted and playing:
                out.append("  × MUTE", style=C_DIM)
            else:
                out.append("  ○ IDLE", style=C_DIM)
            mode_hint = "v 隐藏" if expanded else "v 放大"
            used_hdr = 24
            pad_hdr = max(1, w - used_hdr - len(mode_hint) - 2)
            out.append(" " * pad_hdr)
            out.append(mode_hint, style=C_DIM)
            out.append("\n")

            # Vertical bar rows (top row = bar_rows - 1 down to 0)
            bar_block = "█" * bar_w
            cap_block = "▔" * bar_w
            empty_block = " " * bar_w
            gap_str = " " * gap_w

            for r in range(bar_rows - 1, -1, -1):
                if expanded:
                    if r == bar_rows - 1:
                        out.append("  0d ", style=C_DIM)
                    elif r == bar_rows // 2:
                        out.append(" -18 ", style=C_DIM)
                    elif r == 0:
                        out.append(" -48 ", style=C_DIM)
                    else:
                        out.append("     ")
                else:
                    out.append("  ")

                row_ratio = (r + 1) / bar_rows
                if loading:
                    row_color = C_GOLD
                elif row_ratio > 0.82:
                    row_color = C_GOLD
                elif row_ratio > 0.56:
                    row_color = C_VERMILION_HI
                elif row_ratio > 0.28:
                    row_color = C_VERMILION
                else:
                    row_color = "#B34B29"

                for i in range(n):
                    val_rows = self.levels[i] * bar_rows
                    peak_rows = self.peaks[i] * bar_rows
                    peak_r = min(bar_rows - 1, int(math.floor(peak_rows))) if peak_rows > 0.08 else -1

                    if val_rows >= r + 1.0:
                        out.append(bar_block, style=row_color)
                    elif val_rows > r:
                        frac = val_rows - r
                        g = BAR_GLYPHS[max(1, min(8, int(round(frac * 8))))]
                        out.append(g * bar_w, style=row_color)
                    elif peak_r == r and not loading:
                        out.append(cap_block, style=f"bold {C_INK}")
                    elif r == 0:
                        out.append("▁" * bar_w, style="#23232C")
                    else:
                        out.append(empty_block)

                    if i < n - 1:
                        out.append(gap_str)
                out.append("\n")

            # Frequency Axis Row
            axis_w = n * stride - gap_w
            axis_chars = [" "] * axis_w
            labels = [(0.0, "43"), (0.24, "250"), (0.50, "1k"), (0.76, "4k"), (1.0, "16k")]
            for frac, lbl in labels:
                pos = int(round(frac * max(0, axis_w - len(lbl))))
                for j, ch in enumerate(lbl):
                    if 0 <= pos + j < axis_w:
                        axis_chars[pos + j] = ch
            out.append(" " * left_gutter)
            out.append("".join(axis_chars), style=C_DIM)

            self.update(out)

        def on_resize(self, _event: events.Resize) -> None:
            self.render_frame([0.0] * SPECTRUM_NBANDS, False, False, False, False, self.phase, 0.0)

    class SkeletonList(Static):
        """Sweeping shimmer skeleton rows for search loading (no lonely spinner in void)."""

        can_focus = False

        def __init__(self, **kwargs: Any) -> None:
            super().__init__("", **kwargs)
            self.kw = ""
            self.src_label = ""
            self.started_at = 0.0

        def start(self, kw: str, src_label: str) -> None:
            self.kw = kw
            self.src_label = src_label
            self.started_at = time.monotonic()

        def render_shimmer(self, phase: float) -> None:
            elapsed = max(0.0, time.monotonic() - self.started_at)
            spin = SPINNER[int(phase * 6) % len(SPINNER)]
            w = max(44, self.size.width - 4)

            t = Text()
            t.append("\n  ")
            t.append(f"{spin} ", style=f"bold {C_VERMILION}")
            t.append(f"正在检索「{trunc_cells(self.kw, 24)}」", style=f"bold {C_INK}")
            t.append(f"  ·  {self.src_label}  ·  {elapsed:.1f}s\n", style=C_INK2)
            if self.src_label == "仅酷我":
                t.append("    正在从酷我快速获取结果…\n\n", style=C_DIM)
            else:
                t.append("    多音源约 5–30s · 按 ", style=C_DIM)
                t.append("s", style=f"bold {C_INK2}")
                t.append(" 切「仅酷我」可立即重搜\n\n", style=C_DIM)

            # Column header echo
            t.append("  #   曲目                     艺人          音质        时长\n", style="#36353D")
            t.append("  " + "─" * min(62, w) + "\n", style="#1E1E26")

            # 7 skeleton rows with sweeping warm diagonal light wave
            row_specs = [
                (18, 9, 8, 5),
                (22, 8, 7, 5),
                (15, 11, 8, 5),
                (20, 7, 7, 5),
                (16, 10, 8, 5),
                (21, 8, 8, 5),
                (14, 9, 7, 5),
            ]
            wave_pos = (phase * 14.0) % 72.0

            def shimmer_bar(length: int, col_offset: int, row_idx: int) -> None:
                for k in range(length):
                    x = col_offset + k + row_idx * 2.5
                    dist = abs(((x - wave_pos + 36.0) % 72.0) - 36.0)
                    if dist < 2.2:
                        style = "#4B3A34"
                        ch = "━"
                    elif dist < 5.0:
                        style = "#2F2A2B"
                        ch = "━"
                    else:
                        style = "#1D1D24"
                        ch = "─"
                    t.append(ch, style=style)

            for r_idx, (c1, c2, c3, c4) in enumerate(row_specs):
                t.append("  ")
                shimmer_bar(2, 0, r_idx)
                t.append("  ")
                shimmer_bar(c1, 4, r_idx)
                t.append(" " * max(1, 25 - c1))
                shimmer_bar(c2, 29, r_idx)
                t.append(" " * max(1, 14 - c2))
                shimmer_bar(c3, 43, r_idx)
                t.append(" " * max(1, 12 - c3))
                shimmer_bar(c4, 55, r_idx)
                t.append("\n")

            self.update(t)

    class SeekBar(Static):
        """Interactive tactile progress bar with click-to-seek and buffering wave."""

        class SeekRequested(Message):
            def __init__(self, target_sec: float) -> None:
                super().__init__()
                self.target_sec = target_sec

        def __init__(self, **kwargs: Any) -> None:
            super().__init__("", **kwargs)
            self.pos: float = 0.0
            self.dur: float = 0.0
            self.loading: bool = False
            self._pulse_step: float = 0.0
            self._flash_until: float = 0.0
            self._bar_start_x: int = 8
            self._bar_width: int = 20

        def set_progress(self, pos: float, dur: float, loading: bool = False) -> None:
            self.pos = max(0.0, pos)
            self.dur = max(0.0, dur)
            self.loading = loading
            self._redraw()

        def flash(self) -> None:
            self._flash_until = time.monotonic() + 0.18
            self._redraw()

        def tick_loading(self, phase: float) -> None:
            if not self.loading and time.monotonic() > self._flash_until:
                return
            self._pulse_step = phase
            self._redraw()

        def on_resize(self, _event: events.Resize) -> None:
            self._redraw()

        def _redraw(self) -> None:
            total_w = max(24, self.size.width)
            left_s = fmt_dur(self.pos) if self.dur > 0 or self.pos > 0 else "--:--"
            right_s = fmt_dur(self.dur) if self.dur > 0 else "--:--"
            prefix = f"  {left_s}  "
            suffix = f"  {right_s}  "
            bar_w = max(8, total_w - len(prefix) - len(suffix))
            self._bar_start_x = len(prefix)
            self._bar_width = bar_w

            flashing = time.monotonic() <= self._flash_until
            t = Text()
            t.append(prefix, style=C_INK if flashing else C_INK2)

            if self.loading:
                seg_len = max(5, bar_w // 7)
                span = max(1, bar_w - seg_len)
                cycle = span * 2
                step = int(self._pulse_step * 10) % cycle
                start = step if step <= span else cycle - step
                t.append("─" * start, style="#23232C")
                t.append("━" * seg_len, style=f"bold {C_GOLD}")
                t.append("─" * max(0, bar_w - start - seg_len), style="#23232C")
            elif self.dur > 0:
                ratio = min(1.0, max(0.0, self.pos / self.dur))
                filled = int(round(ratio * (bar_w - 1)))
                line_col = C_VERMILION_HI if flashing else C_VERMILION
                head_col = C_INK if flashing else C_VERMILION_HI
                t.append("━" * filled, style=f"bold {line_col}")
                t.append("●", style=f"bold {head_col}")
                t.append("─" * max(0, bar_w - 1 - filled), style="#282832")
            else:
                t.append("─" * bar_w, style="#22222A")

            t.append(suffix, style=C_DIM)
            self.update(t)

        def on_click(self, event: events.Click) -> None:
            if self.dur <= 0 or self._bar_width <= 0:
                return
            rel = event.x - self._bar_start_x
            if 0 <= rel <= self._bar_width:
                ratio = min(1.0, max(0.0, rel / max(1, self._bar_width - 1)))
                self.flash()
                self.post_message(self.SeekRequested(ratio * self.dur))

    class TactileButton(Static):
        """Non-focusable monochrome geometric control button with tactile click flash."""

        can_focus = False

        class Pressed(Message):
            def __init__(self, action_id: str) -> None:
                super().__init__()
                self.action_id = action_id

        def __init__(self, label: Any, action_id: str, **kwargs: Any) -> None:
            super().__init__(label, **kwargs)
            self.action_id = action_id

        def on_click(self, _event: events.Click) -> None:
            self.add_class("pressed")
            self.set_timer(0.14, lambda: self.remove_class("pressed"))
            self.post_message(self.Pressed(self.action_id))

    class LyricLine(Static):
        """Single clickable lyric line."""

        can_focus = False

        class JumpTo(Message):
            def __init__(self, ts: float) -> None:
                super().__init__()
                self.ts = ts

        def __init__(self, entry: LyricEntry, index: int) -> None:
            super().__init__(Text(f"   {entry.text}"), classes="lyric-line")
            self.entry = entry
            self.index = index
            self._state = "future"

        def set_state(self, state: str) -> None:
            if state == self._state:
                return
            self._state = state
            if state == "active":
                t = Text()
                t.append(" ▸ ", style=f"bold {C_VERMILION}")
                t.append(self.entry.text, style=f"bold {C_INK}")
                self.update(t)
                self.remove_class("past")
                self.add_class("active")
            else:
                self.update(Text(f"   {self.entry.text}"))
                self.remove_class("active")
                if state == "past":
                    self.add_class("past")
                else:
                    self.remove_class("past")

        def on_click(self, _event: events.Click) -> None:
            if self.entry.ts is not None:
                self.post_message(self.JumpTo(self.entry.ts))

    class MusicApp(App[int]):
        TITLE = "MUSIC"
        CSS = f"""
        Screen {{
            background: {C_VOID};
            color: {C_INK};
            layout: vertical;
        }}

        .hidden {{
            display: none;
        }}

        /* ── Top Studio Header (Brand + Integrated View Switcher + Server LED) ── */
        #topbar {{
            height: 2;
            background: {C_SURFACE};
            border-bottom: solid {C_RULE};
            padding: 0 2;
            layout: horizontal;
        }}
        #brand {{
            width: 22;
            height: 1;
        }}
        #nav-bar {{
            width: 1fr;
            height: 1;
            layout: horizontal;
            content-align: center middle;
            align: center middle;
        }}
        .nav-tab {{
            width: auto;
            height: 1;
            padding: 0 2;
            color: {C_INK2};
            background: transparent;
        }}
        .nav-tab:hover {{
            color: {C_INK};
        }}
        .nav-tab.active {{
            color: {C_INK};
            text-style: bold;
        }}
        #top-right {{
            width: auto;
            height: 1;
            layout: horizontal;
        }}
        #dl-pill {{
            width: auto;
            color: {C_GOLD};
            margin-right: 2;
        }}
        #server-pill {{
            width: auto;
            color: {C_DIM};
        }}

        /* ── Sleek Single-Line Command & Filter Strip (Zero Clunky Form Chrome) ── */
        #cmd-bar {{
            height: 2;
            background: {C_VOID};
            border-bottom: solid {C_RULE};
            padding: 0 2;
            layout: horizontal;
        }}
        #cmd-prompt {{
            width: 3;
            height: 1;
            color: {C_DIM};
            text-style: bold;
        }}
        #cmd-prompt.focused {{
            color: {C_VERMILION};
        }}
        #search-input {{
            width: 1fr;
            height: 1;
            border: none;
            padding: 0;
            background: {C_VOID};
            color: {C_INK};
        }}
        #search-input:focus {{
            border: none;
            background: {C_VOID};
        }}
        #search-input > .input--placeholder {{
            color: {C_DIM};
        }}
        #search-input > .input--cursor {{
            background: {C_VERMILION};
            color: {C_VOID};
        }}
        .filter-pill {{
            width: auto;
            height: 1;
            padding: 0 1;
            margin-left: 1;
            background: {C_RAISED};
            color: {C_INK2};
        }}
        .filter-pill:hover {{
            background: #24242E;
            color: {C_INK};
        }}
        .filter-pill.pressed {{
            background: {C_VERMILION};
            color: {C_VOID};
            text-style: bold;
        }}

        /* ── Main Split Workspace ── */
        #main-area {{
            height: 1fr;
            layout: horizontal;
        }}

        /* Left Pane */
        #left-pane {{
            width: 3fr;
            height: 1fr;
            background: {C_VOID};
            layout: vertical;
        }}
        #view-switcher {{
            height: 1fr;
            background: {C_VOID};
        }}
        #pane-search, #pane-queue, #pane-library {{
            height: 1fr;
            layout: vertical;
            background: {C_VOID};
        }}
        .empty-state {{
            height: 1fr;
            width: 1fr;
            content-align: center middle;
            text-align: center;
            color: {C_DIM};
            padding: 2 4;
        }}
        #search-skeleton {{
            height: 1fr;
            width: 1fr;
            background: {C_VOID};
        }}

        DataTable {{
            height: 1fr;
            background: {C_VOID};
            color: {C_INK};
            padding: 0 1;
            scrollbar-size: 1 1;
            scrollbar-color: #2B2B36;
            scrollbar-color-hover: #4A4854;
            scrollbar-background: {C_VOID};
        }}
        DataTable > .datatable--header {{
            background: {C_VOID};
            color: {C_DIM};
            text-style: bold;
        }}
        DataTable > .datatable--cursor {{
            background: #1E1A19;
            color: {C_INK};
            text-style: bold;
        }}
        DataTable > .datatable--hover {{
            background: #15151B;
        }}

        /* Right Pane: Studio Stage + Real-Time RTA Spectrum + Lyrics */
        #right-pane {{
            width: 2fr;
            min-width: 32;
            height: 1fr;
            background: {C_SURFACE};
            border-left: solid {C_RULE};
            layout: vertical;
        }}
        #studio-stage {{
            height: 5;
            padding: 1 1 0 0;
            background: {C_SURFACE};
            border-bottom: solid {C_RULE};
        }}
        #spectrum-panel {{
            height: 8;
            padding: 1 0 0 0;
            background: #101014;
            border-bottom: solid {C_RULE};
        }}
        #spectrum-panel.expanded {{
            height: 1fr;
            border-bottom: none;
        }}
        #lyrics-scroll {{
            height: 1fr;
            padding: 1 1;
            background: {C_SURFACE};
            scrollbar-size: 1 1;
            scrollbar-color: #2B2B36;
            scrollbar-color-hover: #4A4854;
            scrollbar-background: {C_SURFACE};
            overflow-x: hidden;
        }}
        .lyric-line {{
            width: 1fr;
            height: auto;
            color: {C_INK2};
            padding: 0;
        }}
        .lyric-line.past {{
            color: {C_DIM};
        }}
        .lyric-line.active {{
            color: {C_INK};
            text-style: bold;
        }}
        .lyric-placeholder {{
            color: {C_DIM};
            padding: 3 2;
            text-align: center;
            width: 1fr;
        }}

        /* ── Bottom Tactile Transport Deck ── */
        #player-dock {{
            height: 4;
            dock: bottom;
            background: {C_SURFACE};
            border-top: solid {C_RULE};
            layout: vertical;
        }}
        #player-row1 {{
            height: 1;
            padding: 0 2;
            layout: horizontal;
        }}
        #now-info {{
            width: 1fr;
            color: {C_INK};
        }}
        .ctl-btn {{
            width: auto;
            height: 1;
            padding: 0 1;
            color: {C_INK2};
            background: transparent;
            margin-left: 1;
        }}
        .ctl-btn:hover {{
            background: {C_RAISED};
            color: {C_INK};
        }}
        .ctl-btn.primary {{
            background: {C_RAISED};
            color: {C_INK};
            text-style: bold;
            padding: 0 2;
        }}
        .ctl-btn.primary:hover {{
            background: {C_VERMILION};
            color: {C_VOID};
        }}
        .ctl-btn.pressed {{
            background: {C_VERMILION};
            color: {C_VOID};
            text-style: bold;
        }}
        #seek-bar {{
            height: 1;
            width: 1fr;
        }}
        #shortcut-bar {{
            height: 1;
            background: {C_VOID};
            color: {C_DIM};
            padding: 0 2;
        }}
        """

        BINDINGS = [
            Binding("slash", "focus_search", "搜索", show=False),
            Binding("escape", "blur_search", "返回列表", show=False),
            Binding("tab", "cycle_view", "切换视图", show=False),
            Binding("space", "toggle_pause", "暂停/继续", show=False),
            Binding("n", "next_track", "下一首", show=False),
            Binding("p", "prev_track", "上一首", show=False),
            Binding("left", "seek_back", "快退5s", show=False),
            Binding("right", "seek_forward", "快进5s", show=False),
            Binding("bracketleft", "seek_back_big", "快退15s", show=False),
            Binding("bracketright", "seek_forward_big", "快进15s", show=False),
            Binding("minus", "vol_down", "音量-", show=False),
            Binding("equals_sign", "vol_up", "音量+", show=False),
            Binding("plus", "vol_up", "音量+", show=False),
            Binding("M", "toggle_mute", "静音", show=False),
            Binding("m", "cycle_mode", "循环模式", show=False),
            Binding("s", "cycle_source", "切换音源", show=False),
            Binding("f", "cycle_format", "切换音质", show=False),
            Binding("a", "add_to_queue", "加入队列", show=False),
            Binding("A", "add_all_to_queue", "全部入队", show=False),
            Binding("d", "download_selected", "下载入库", show=False),
            Binding("x", "remove_from_queue", "移出队列", show=False),
            Binding("delete", "remove_from_queue", "移出队列", show=False),
            Binding("C", "clear_queue", "清空队列", show=False),
            Binding("v", "cycle_spectrum_mode", "切换频谱", show=False),
            Binding("L", "toggle_lyrics", "显隐歌词", show=False),
            Binding("r", "refresh_library", "刷新曲库", show=False),
            Binding("1", "tab_search", "搜索", show=False),
            Binding("2", "tab_queue", "队列", show=False),
            Binding("3", "tab_library", "曲库", show=False),
            Binding("j", "cursor_down", "下移", show=False),
            Binding("k", "cursor_up", "上移", show=False),
            Binding("q", "quit_key", "退出", show=False),
            Binding("ctrl+q", "force_quit", "退出", priority=True, show=False),
        ]

        def __init__(self, api: Api, initial_kw: str = "") -> None:
            super().__init__()
            self.api = api
            self.audio = AudioEngine(enable_spectrum=True)
            self.initial_kw = initial_kw
            self.spectrum_mode: str = "compact"  # compact | expanded | hidden

            # Domain state
            self.search_results: list[dict] = []
            self.queue: list[dict] = []
            self.library_tracks: list[dict] = []
            self.current_index: int = -1
            self.current_track: dict | None = None
            self.active_view: str = "pane-search"

            # Audio / filter controls
            self.source_idx: int = 0  # kuwo,netease
            self.format_idx: int = 0  # all
            self.play_mode_idx: int = 0  # repeat_all
            self.volume: int = 80
            self.muted: bool = False
            self.is_paused: bool = False
            self.is_loading: bool = False
            self.is_searching: bool = False
            self._active_downloads: int = 0

            # Lyrics state
            self.lyric_entries: list[LyricEntry] = []
            self.lyric_synced: bool = False
            self.lyric_widgets: list[LyricLine] = []
            self.active_lyric_idx: int = -1

            # Concurrency / motion state
            self._search_seq: int = 0
            self._play_seq: int = 0
            self._loadfile_sent_seq: int = 0
            self._track_started: bool = False
            self._stopped_manually: bool = False
            self._audio_info: str = ""
            self._anim_phase: float = 0.0
            self._stop_poller = threading.Event()
            self._poller_thread: threading.Thread | None = None

        def compose(self) -> ComposeResult:
            host = self.api.base.replace("http://", "").replace("https://", "")

            with Horizontal(id="topbar"):
                yield BrandMark(id="brand")
                with Horizontal(id="nav-bar"):
                    yield TactileButton("", "view:pane-search", classes="nav-tab active", id="nav-search")
                    yield TactileButton("", "view:pane-queue", classes="nav-tab", id="nav-queue")
                    yield TactileButton("", "view:pane-library", classes="nav-tab", id="nav-library")
                with Horizontal(id="top-right"):
                    yield Static("", id="dl-pill", classes="hidden")
                    yield Static(f"◌ {host}", id="server-pill")

            with Horizontal(id="cmd-bar"):
                yield Static("/", id="cmd-prompt")
                yield Input(
                    placeholder="检索歌名、艺人或专辑，回车确认（Esc 返回列表）…",
                    id="search-input",
                )
                yield TactileButton("", "source", classes="filter-pill", id="pill-source")
                yield TactileButton("", "format", classes="filter-pill", id="pill-format")

            with Horizontal(id="main-area"):
                with Vertical(id="left-pane"):
                    with ContentSwitcher(initial="pane-search", id="view-switcher"):
                        with Vertical(id="pane-search"):
                            yield Static("", id="search-empty", classes="empty-state")
                            yield SkeletonList(id="search-skeleton", classes="hidden")
                            yield TrackTable(
                                id="search-table",
                                cursor_type="row",
                                zebra_stripes=False,
                                classes="hidden",
                            )
                        with Vertical(id="pane-queue"):
                            yield Static("", id="queue-empty", classes="empty-state")
                            yield TrackTable(
                                id="queue-table",
                                cursor_type="row",
                                zebra_stripes=False,
                                classes="hidden",
                            )
                        with Vertical(id="pane-library"):
                            yield Static("", id="library-empty", classes="empty-state")
                            yield TrackTable(
                                id="library-table",
                                cursor_type="row",
                                zebra_stripes=False,
                                classes="hidden",
                            )

                with Vertical(id="right-pane"):
                    yield StudioStage(id="studio-stage")
                    yield SpectrumPanel(id="spectrum-panel")
                    with VerticalScroll(id="lyrics-scroll"):
                        yield Static("选一首歌曲，歌词将随播放实时滚动", classes="lyric-placeholder")

            with Vertical(id="player-dock"):
                with Horizontal(id="player-row1"):
                    yield Static("", id="now-info")
                    yield TactileButton("▕◂", "prev", classes="ctl-btn", id="btn-prev")
                    yield TactileButton("▸", "pause", classes="ctl-btn primary", id="btn-pause")
                    yield TactileButton("▸▏", "next", classes="ctl-btn", id="btn-next")
                    yield TactileButton("↻ 列表", "mode", classes="ctl-btn", id="btn-mode")
                    yield TactileButton("", "mute", classes="ctl-btn", id="btn-vol")
                yield SeekBar(id="seek-bar")
                yield Static("", id="shortcut-bar")

        def _render_shortcut_bar(self, width: int = 116) -> Text:
            items = [
                ("/", "搜索"),
                ("Enter", "播放"),
                ("Space", "暂停"),
                ("←/→", "±5s"),
                ("n/p", "切歌"),
                ("a", "入队"),
                ("d", "入库"),
                ("s", "音源"),
                ("f", "音质"),
                ("v", "频谱"),
                ("m", "模式"),
                ("-/+", "音量"),
                ("L", "歌词"),
                ("q", "退出"),
            ]

            def cell_len(s: str) -> int:
                return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)

            avail = max(32, width - 4)
            # Always keep 'q 退出' anchored at the end, greedily fit items from left
            tail = items[-1]
            tail_w = cell_len(f"  {tail[0]} {tail[1]}")
            chosen: list[tuple[str, str]] = []
            used = 0
            for k, lbl in items[:-1]:
                piece = f"  {k} {lbl}" if chosen else f"{k} {lbl}"
                pw = cell_len(piece)
                if used + pw + tail_w <= avail:
                    chosen.append((k, lbl))
                    used += pw
            chosen.append(tail)

            t = Text()
            for i, (k, lbl) in enumerate(chosen):
                if i:
                    t.append("  ", style=C_DIM)
                t.append(k, style=f"bold {C_INK2}")
                t.append(f" {lbl}", style=C_DIM)
            return t

        def on_resize(self, event: events.Resize) -> None:
            self.query_one("#shortcut-bar", Static).update(self._render_shortcut_bar(event.size.width))

        def _render_empty_states(self) -> None:
            se = Text()
            se.append("╭───╮\n", style=C_DIM)
            se.append("│ ", style=C_DIM)
            se.append("◉", style=C_VERMILION)
            se.append(" │\n", style=C_DIM)
            se.append("╰───╯\n\n", style=C_DIM)
            se.append("输入关键词开始聆听\n", style=f"bold {C_INK}")
            se.append("按 ", style=C_DIM)
            se.append("/", style=f"bold {C_INK2}")
            se.append(" 搜索歌曲  ·  ", style=C_DIM)
            se.append("s", style=f"bold {C_INK2}")
            se.append(" 切换音源  ·  ", style=C_DIM)
            se.append("f", style=f"bold {C_INK2}")
            se.append(" 筛选无损 FLAC", style=C_DIM)
            self.query_one("#search-empty", Static).update(se)

            qe = Text()
            qe.append("播放队列为空\n\n", style=f"bold {C_INK2}")
            qe.append("在搜索结果中按 ", style=C_DIM)
            qe.append("a", style=f"bold {C_INK2}")
            qe.append(" 单首入队，或按 ", style=C_DIM)
            qe.append("Shift+A", style=f"bold {C_INK2}")
            qe.append(" 全部加入队列", style=C_DIM)
            self.query_one("#queue-empty", Static).update(qe)

            le = Text()
            le.append("服务端曲库暂无离线曲目\n\n", style=f"bold {C_INK2}")
            le.append("选中任意歌曲按 ", style=C_DIM)
            le.append("d", style=f"bold {C_INK2}")
            le.append(" 即可无损下载入库，按 ", style=C_DIM)
            le.append("r", style=f"bold {C_INK2}")
            le.append(" 刷新", style=C_DIM)
            self.query_one("#library-empty", Static).update(le)

        def on_mount(self) -> None:
            st = self.query_one("#search-table", DataTable)
            st.add_columns("#", "曲目", "艺人", "音质", "大小", "时长")

            qt = self.query_one("#queue-table", DataTable)
            qt.add_columns("#", "曲目", "艺人", "音质", "时长")

            lt = self.query_one("#library-table", DataTable)
            lt.add_columns("#", "曲目", "艺人", "曲库路径")

            self._render_empty_states()
            self._update_nav_tabs()
            self._update_filter_pills()
            self._update_player_header()
            self.query_one("#shortcut-bar", Static).update(self._render_shortcut_bar(self.size.width))
            self.query_one("#studio-stage", StudioStage).render_frame(0.0)
            self.query_one("#spectrum-panel", SpectrumPanel).render_frame(
                [0.0] * SPECTRUM_NBANDS, False, False, False, False, 0.0, 0.0
            )
            self.query_one("#seek-bar", SeekBar).set_progress(0.0, 0.0)

            self._start_poller()
            self.set_interval(0.05, self._tick_animation)
            self._check_health_worker()
            self._load_library_worker()

            if self.initial_kw:
                inp = self.query_one("#search-input", Input)
                inp.value = self.initial_kw
                self._begin_search(self.initial_kw)
            else:
                self.query_one("#search-input", Input).focus()

        def on_unmount(self) -> None:
            self._stop_poller.set()
            self.audio.quit()

        # -- Focus Styling for Command Prompt
        def on_descendant_focus(self, event: events.DescendantFocus) -> None:
            prompt = self.query_one("#cmd-prompt", Static)
            if event.widget.id == "search-input":
                prompt.add_class("focused")
            else:
                prompt.remove_class("focused")

        def on_descendant_blur(self, event: events.DescendantBlur) -> None:
            if event.widget.id == "search-input":
                self.query_one("#cmd-prompt", Static).remove_class("focused")

        # -- Consolidated 20 Hz Motion & Real-Time RTA Spectrum Engine (Zero CPU when idle)
        def _tick_animation(self) -> None:
            playing = bool(self.current_track and not self.is_paused and not self.is_loading and self._track_started)
            spec = self.query_one("#spectrum-panel", SpectrumPanel)
            need_audio = playing or self.is_loading or spec.is_decaying()

            if not (need_audio or self.is_searching or self._active_downloads > 0):
                return

            self._anim_phase += 0.05

            if need_audio:
                bands, is_live = self.audio.get_spectrum_bands() if playing else ([0.0] * SPECTRUM_NBANDS, False)
                stage = self.query_one("#studio-stage", StudioStage)
                stage.set_context(
                    self.current_track,
                    self._audio_info,
                    playing=playing,
                    paused=self.is_paused,
                    loading=self.is_loading,
                )
                stage.render_frame(self._anim_phase)
                if self.spectrum_mode != "hidden":
                    spec.render_frame(bands, is_live, playing, self.is_loading, self.muted, self._anim_phase, 0.05)
                self.query_one("#brand", BrandMark).render_mark(
                    playing, self.is_loading, self._anim_phase, bands if is_live else None
                )

            if self.is_searching:
                self.query_one("#search-skeleton", SkeletonList).render_shimmer(self._anim_phase)

            if self.is_loading:
                self.query_one("#seek-bar", SeekBar).tick_loading(self._anim_phase)
                self._update_player_header()

            if self._active_downloads > 0:
                sp = SPINNER[int(self._anim_phase * 8) % len(SPINNER)]
                self.query_one("#dl-pill", Static).update(Text(f"{sp} 入库中({self._active_downloads})", style=C_GOLD))

        # -- Non-blocking Audio Engine Poller Thread
        def _start_poller(self) -> None:
            def loop() -> None:
                while not self._stop_poller.is_set():
                    snap = self.audio.snapshot()
                    try:
                        self.call_from_thread(self._apply_audio_snapshot, snap)
                    except Exception:
                        break
                    self._stop_poller.wait(0.15)

            self._poller_thread = threading.Thread(target=loop, daemon=True)
            self._poller_thread.start()

        def _apply_audio_snapshot(self, snap: dict[str, Any]) -> None:
            if not snap.get("running"):
                return
            pos = snap.get("time-pos")
            dur = snap.get("duration")
            paused = bool(snap.get("pause"))
            idle = bool(snap.get("idle-active"))
            vol = snap.get("volume")
            muted = bool(snap.get("mute"))
            audio_info = snap.get("audio-info") or ""
            err = snap.get("error") or ""

            self.is_paused = paused
            if vol is not None:
                self.volume = int(round(float(vol)))
            self.muted = muted
            if audio_info:
                self._audio_info = audio_info

            # Ignore stale snapshots from previous track while next track's URL is still loading
            if self._loadfile_sent_seq != self._play_seq:
                return

            if err and self.is_loading:
                self._on_play_error(err)
                return

            if not idle and pos is not None and pos > 0.0:
                if self.is_loading:
                    self.is_loading = False
                self._track_started = True

            if self._track_started and idle and not self._stopped_manually and not self.is_loading:
                self._track_started = False
                self._on_track_finished(self._play_seq)
                return

            if self.current_track:
                eff_dur = float(dur) if dur else float(self.current_track.get("duration") or 0)
                eff_pos = float(pos) if pos is not None else 0.0
                self.query_one("#seek-bar", SeekBar).set_progress(eff_pos, eff_dur, loading=self.is_loading)
                self._update_player_header()
                stage = self.query_one("#studio-stage", StudioStage)
                stage.set_context(
                    self.current_track,
                    self._audio_info,
                    playing=bool(not self.is_paused and not self.is_loading and self._track_started),
                    paused=self.is_paused,
                    loading=self.is_loading,
                )
                spec = self.query_one("#spectrum-panel", SpectrumPanel)
                if self.is_paused and not spec.is_decaying():
                    stage.render_frame(self._anim_phase)
                    self.query_one("#brand", BrandMark).render_mark(False, False, self._anim_phase)
                if self.lyric_synced and pos is not None:
                    self._sync_lyrics(eff_pos)

        # -- Header, Nav, Pills & Transport Bar Renderers
        def _update_nav_tabs(self) -> None:
            defs = [
                ("nav-search", "pane-search", "搜索中…" if self.is_searching else "搜索", len(self.search_results)),
                ("nav-queue", "pane-queue", "队列", len(self.queue)),
                ("nav-library", "pane-library", "曲库", len(self.library_tracks)),
            ]
            for wid, pane_id, label, count in defs:
                btn = self.query_one(f"#{wid}", TactileButton)
                active = self.active_view == pane_id
                t = Text()
                if active:
                    t.append("● ", style=f"bold {C_VERMILION}")
                    t.append(label, style=f"bold {C_INK}")
                    if count > 0 and not (pane_id == "pane-search" and self.is_searching):
                        t.append(f" {count}", style=C_INK2)
                    btn.add_class("active")
                else:
                    t.append(label, style=C_INK2)
                    if count > 0:
                        t.append(f" {count}", style=C_DIM)
                    btn.remove_class("active")
                btn.update(t)

        def _update_filter_pills(self) -> None:
            src_lbl = SOURCES[self.source_idx][0]
            fmt_lbl = FORMATS[self.format_idx][0]

            sp = Text()
            sp.append("s ", style=C_DIM)
            sp.append(src_lbl, style=C_INK if self.source_idx != 0 else C_INK2)
            self.query_one("#pill-source", TactileButton).update(sp)

            fp = Text()
            fp.append("f ", style=C_DIM)
            fp.append(fmt_lbl, style=f"bold {C_GOLD}" if FORMATS[self.format_idx][1] == "flac" else C_INK2)
            self.query_one("#pill-format", TactileButton).update(fp)

        def _volume_meter_text(self) -> Text:
            t = Text()
            if self.muted or self.volume == 0:
                t.append("× ", style=C_ERR)
                t.append("静音", style=C_DIM)
                return t
            bars = "▁▃▅▆█"
            lit = max(1, int(round((self.volume / 100.0) * len(bars))))
            for i, ch in enumerate(bars):
                if i < lit:
                    t.append(ch, style=C_VERMILION)
                else:
                    t.append("·", style="#36353D")
            t.append(f" {self.volume:>3d}%", style=C_INK2)
            return t

        def _update_player_header(self) -> None:
            now_info = self.query_one("#now-info", Static)
            btn_pause = self.query_one("#btn-pause", TactileButton)
            btn_vol = self.query_one("#btn-vol", TactileButton)

            if not self.current_track:
                t = Text()
                t.append("▪ ", style=C_DIM)
                t.append("未在播放", style=C_DIM)
                now_info.update(t)
                btn_pause.update("▸")
            else:
                if self.is_loading:
                    sp = SPINNER[int(self._anim_phase * 6) % len(SPINNER)]
                    icon, icon_col = sp, C_GOLD
                    btn_pause.update("❚❚")
                elif self.is_paused:
                    icon, icon_col = "❚❚", C_GOLD
                    btn_pause.update("▸")
                else:
                    icon, icon_col = "▸", C_VERMILION
                    btn_pause.update("❚❚")

                tr = self.current_track
                ext = (tr.get("ext") or "?").upper()
                line = Text()
                line.append(f"{icon} ", style=f"bold {icon_col}")
                line.append(trunc_cells(str(tr.get("name", "")), 28), style=f"bold {C_INK}")
                line.append("  ", style=C_DIM)
                line.append(trunc_cells(str(tr.get("artist", "")), 16), style=C_INK2)
                line.append("  ")
                line.append(ext, style=f"bold {C_GOLD}" if ext == "FLAC" else C_SKY)
                now_info.update(line)

            btn_vol.update(self._volume_meter_text())

        # -- Health & Library Workers
        @work(thread=True)
        def _check_health_worker(self) -> None:
            host = self.api.base.replace("http://", "").replace("https://", "")
            try:
                self.api.health()
                self.call_from_thread(self._set_server_pill, "●", host, C_SAGE)
            except ApiError:
                self.call_from_thread(self._set_server_pill, "✕", host, C_ERR)

        def _set_server_pill(self, dot: str, host: str, color: str) -> None:
            t = Text()
            t.append(f"{dot} ", style=f"bold {color}")
            t.append(host, style=C_DIM)
            self.query_one("#server-pill", Static).update(t)

        @work(thread=True)
        def _load_library_worker(self) -> None:
            try:
                tracks = self.api.library()
                self.call_from_thread(self._populate_library, tracks)
            except ApiError:
                pass

        def _populate_library(self, tracks: list[dict]) -> None:
            self.library_tracks = tracks
            lt = self.query_one("#library-table", DataTable)
            le = self.query_one("#library-empty", Static)
            lt.clear()
            if not tracks:
                lt.add_class("hidden")
                le.remove_class("hidden")
            else:
                le.add_class("hidden")
                lt.remove_class("hidden")
                for i, tr in enumerate(tracks, 1):
                    lt.add_row(
                        Text(f"{i:>2}", style=C_DIM),
                        Text(trunc_cells(str(tr.get("name", "")), 24), style=C_INK),
                        Text(trunc_cells(str(tr.get("artist", "")), 14), style=C_INK2),
                        Text(str(tr.get("path", "")), style=C_DIM),
                    )
            self._update_nav_tabs()

        # -- View Switching
        def _switch_view(self, pane_id: str) -> None:
            self.active_view = pane_id
            self.query_one("#view-switcher", ContentSwitcher).current = pane_id
            self._update_nav_tabs()
            _, tbl = self._active_table()
            if not tbl.has_class("hidden"):
                tbl.focus()

        # -- Search Flow with Sweeping Skeleton Shimmer
        def on_input_submitted(self, event: Input.Submitted) -> None:
            if event.input.id == "search-input":
                kw = event.value.strip()
                if kw:
                    self._begin_search(kw)

        def _begin_search(self, kw: str) -> None:
            src_lbl, src_val = SOURCES[self.source_idx]
            fmt_val = FORMATS[self.format_idx][1]
            self.active_view = "pane-search"
            self.query_one("#view-switcher", ContentSwitcher).current = "pane-search"

            self.is_searching = True
            self.query_one("#search-empty").add_class("hidden")
            self.query_one("#search-table").add_class("hidden")
            skel = self.query_one("#search-skeleton", SkeletonList)
            skel.start(kw, src_lbl)
            skel.remove_class("hidden")
            skel.render_shimmer(self._anim_phase)
            self._update_nav_tabs()
            self.set_focus(None)

            self._run_search_worker(kw, src_val, fmt_val)

        @work(thread=True)
        def _run_search_worker(self, kw: str, src: str, fmt: str) -> None:
            self._search_seq += 1
            seq = self._search_seq
            try:
                tracks = self.api.search(kw, source=src, fmt=fmt)
            except ApiError as e:
                if seq == self._search_seq:
                    self.call_from_thread(self._on_search_error, str(e))
                return
            if seq != self._search_seq:
                return
            self.call_from_thread(self._populate_search, kw, tracks)

        def _on_search_error(self, err: str) -> None:
            self.is_searching = False
            self.query_one("#search-skeleton").add_class("hidden")
            if self.search_results:
                self.query_one("#search-table").remove_class("hidden")
            else:
                self.query_one("#search-empty").remove_class("hidden")
            self._update_nav_tabs()
            self.notify(err, title="检索失败", severity="error")

        def _render_search_rows(self, keep_cursor: bool = False) -> None:
            st = self.query_one("#search-table", DataTable)
            prev_row = st.cursor_row if (keep_cursor and st.row_count > 0) else 0
            st.clear()
            cur_id = self.current_track.get("id") if self.current_track else None
            for i, tr in enumerate(self.search_results, 1):
                is_cur = cur_id and tr.get("id") == cur_id
                idx_txt = Text(" ▸" if is_cur else f"{i:>2}", style=f"bold {C_VERMILION}" if is_cur else C_DIM)
                ext = (tr.get("ext") or "?").upper()
                src = tr.get("src") or ""
                qual = Text()
                qual.append(ext, style=f"bold {C_GOLD}" if ext == "FLAC" else C_SKY)
                if src:
                    qual.append(f" · {src}", style=C_DIM)
                st.add_row(
                    idx_txt,
                    Text(
                        trunc_cells(str(tr.get("name", "")), 24),
                        style=f"bold {C_VERMILION}" if is_cur else C_INK,
                    ),
                    Text(trunc_cells(str(tr.get("artist", "")), 14), style=C_INK2),
                    qual,
                    Text(str(tr.get("size_text", "")), style=C_DIM),
                    Text(fmt_dur(tr.get("duration")), style=C_INK2),
                )
            if st.row_count > 0:
                st.move_cursor(row=min(prev_row, st.row_count - 1))

        def _populate_search(self, kw: str, tracks: list[dict]) -> None:
            self.is_searching = False
            self.search_results = tracks
            self.query_one("#search-skeleton").add_class("hidden")
            st = self.query_one("#search-table", DataTable)
            se = self.query_one("#search-empty", Static)

            if tracks:
                se.add_class("hidden")
                st.remove_class("hidden")
                self._render_search_rows(keep_cursor=False)
                st.focus()
            else:
                st.add_class("hidden")
                t = Text()
                t.append(f"未找到「{kw}」\n\n", style=f"bold {C_INK2}")
                t.append("可按 ", style=C_DIM)
                t.append("s", style=f"bold {C_INK2}")
                t.append(" 切换音源或按 ", style=C_DIM)
                t.append("/", style=f"bold {C_INK2}")
                t.append(" 修改关键词重试", style=C_DIM)
                se.update(t)
                se.remove_class("hidden")
            self._update_nav_tabs()

        def _refresh_queue_table(self) -> None:
            qt = self.query_one("#queue-table", DataTable)
            qe = self.query_one("#queue-empty", Static)
            prev_row = qt.cursor_row if qt.row_count > 0 else 0
            qt.clear()
            if not self.queue:
                qt.add_class("hidden")
                qe.remove_class("hidden")
            else:
                qe.add_class("hidden")
                qt.remove_class("hidden")
                for i, tr in enumerate(self.queue):
                    is_cur = i == self.current_index
                    idx_txt = Text(" ▸" if is_cur else f"{i + 1:>2}", style=f"bold {C_VERMILION}" if is_cur else C_DIM)
                    ext = (tr.get("ext") or "?").upper()
                    src = tr.get("src") or ""
                    qual = Text()
                    qual.append(ext, style=f"bold {C_GOLD}" if ext == "FLAC" else C_SKY)
                    if src:
                        qual.append(f" · {src}", style=C_DIM)
                    qt.add_row(
                        idx_txt,
                        Text(
                            trunc_cells(str(tr.get("name", "")), 26),
                            style=f"bold {C_VERMILION}" if is_cur else C_INK,
                        ),
                        Text(trunc_cells(str(tr.get("artist", "")), 14), style=C_INK2),
                        qual,
                        Text(fmt_dur(tr.get("duration")), style=C_INK2),
                    )
                qt.move_cursor(row=min(prev_row, qt.row_count - 1))
            self._update_nav_tabs()

        def _refresh_search_playing_marker(self) -> None:
            if self.search_results and not self.is_searching:
                self._render_search_rows(keep_cursor=True)

        # -- Track Selection & Playback
        def on_data_table_row_selected(self, event: DataTable.RowSelected) -> None:
            tid = event.data_table.id
            row = event.cursor_row
            if tid == "search-table" and 0 <= row < len(self.search_results):
                self._play_from_search(self.search_results[row])
            elif tid == "queue-table" and 0 <= row < len(self.queue):
                self._play_queue_index(row)
            elif tid == "library-table" and 0 <= row < len(self.library_tracks):
                item = self.library_tracks[row]
                if item.get("id"):
                    self._play_from_search(item)
                else:
                    self.notify(f"已存于服务端曲库：{item.get('path', '')}", title="服务端曲库")

        def _play_from_search(self, track: dict) -> None:
            for i, q in enumerate(self.queue):
                if q.get("id") == track.get("id"):
                    self._play_queue_index(i)
                    return
            self.queue.append(track)
            self._play_queue_index(len(self.queue) - 1)

        def _play_queue_index(self, idx: int) -> None:
            if not (0 <= idx < len(self.queue)):
                return
            self.current_index = idx
            track = self.queue[idx]
            self.current_track = track
            self._play_seq += 1
            seq = self._play_seq
            self._track_started = False
            self._stopped_manually = False
            self.is_loading = True
            self._audio_info = ""

            self._refresh_queue_table()
            self._refresh_search_playing_marker()
            self._update_player_header()
            stage = self.query_one("#studio-stage", StudioStage)
            stage.set_context(track, "", False, False, True)
            stage.render_frame(self._anim_phase)
            self.query_one("#seek-bar", SeekBar).set_progress(
                0.0, float(track.get("duration") or 0), loading=True
            )
            self._render_lyrics_placeholder("正在获取同步歌词…")

            self._play_track_worker(track, seq)
            self._fetch_lyrics_worker(track, seq)

        @work(thread=True)
        def _play_track_worker(self, track: dict, seq: int) -> None:
            try:
                url = self.api.stream_url(track["id"])
                if seq != self._play_seq:
                    return
                title = f"{track.get('name', '')} - {track.get('artist', '')}"
                self.audio.cmd("set_property", "volume", self.volume)
                self.audio.cmd("set_property", "mute", self.muted)
                self.audio.load(
                    url,
                    ext=str(track.get("ext") or ""),
                    duration=float(track.get("duration") or 0.0),
                    title=title,
                )
                if seq == self._play_seq:
                    self._loadfile_sent_seq = seq
            except ApiError as e:
                if seq == self._play_seq:
                    self.call_from_thread(self._on_play_error, str(e))

        def _on_play_error(self, err: str) -> None:
            self.is_loading = False
            self.notify(err, title="播放失败", severity="error")
            self._update_player_header()

        # -- Lyrics Fetching & Smooth Sync
        @work(thread=True)
        def _fetch_lyrics_worker(self, track: dict, seq: int) -> None:
            try:
                raw = self.api.lyric(track["id"])
            except ApiError:
                raw = ""
            if seq != self._play_seq:
                return
            entries, synced = parse_lrc(raw)
            self.call_from_thread(self._mount_lyrics, entries, synced, seq)

        def _render_lyrics_placeholder(self, msg: str) -> None:
            scroll = self.query_one("#lyrics-scroll", VerticalScroll)
            scroll.remove_children()
            self.lyric_entries = []
            self.lyric_widgets = []
            self.lyric_synced = False
            self.active_lyric_idx = -1
            scroll.mount(Static(msg, classes="lyric-placeholder"))

        def _mount_lyrics(self, entries: list[LyricEntry], synced: bool, seq: int) -> None:
            if seq != self._play_seq:
                return
            scroll = self.query_one("#lyrics-scroll", VerticalScroll)
            scroll.remove_children()
            self.lyric_entries = entries
            self.lyric_synced = synced
            self.active_lyric_idx = -1
            self.lyric_widgets = []

            if not entries:
                scroll.mount(Static("纯音乐或暂无歌词", classes="lyric-placeholder"))
                return

            widgets = [LyricLine(e, i) for i, e in enumerate(entries)]
            self.lyric_widgets = widgets
            scroll.mount(*widgets)
            scroll.scroll_home(animate=False)

        def _sync_lyrics(self, pos: float) -> None:
            if not self.lyric_entries or not self.lyric_widgets:
                return
            idx = find_lyric_index(self.lyric_entries, pos)
            if idx == self.active_lyric_idx:
                return
            self.active_lyric_idx = idx
            for i, w in enumerate(self.lyric_widgets):
                if i == idx:
                    w.set_state("active")
                elif idx >= 0 and i < idx:
                    w.set_state("past")
                else:
                    w.set_state("future")
            if 0 <= idx < len(self.lyric_widgets):
                scroll = self.query_one("#lyrics-scroll", VerticalScroll)
                scroll.scroll_to_widget(self.lyric_widgets[idx], center=True, animate=True)

        def _on_track_finished(self, seq: int) -> None:
            if seq != self._play_seq or not self.queue:
                return
            mode_key = PLAY_MODES[self.play_mode_idx][0]
            if mode_key == "repeat_one":
                self._play_queue_index(self.current_index)
            elif mode_key == "shuffle":
                if len(self.queue) == 1:
                    self._play_queue_index(0)
                else:
                    choices = [i for i in range(len(self.queue)) if i != self.current_index]
                    self._play_queue_index(random.choice(choices))
            elif mode_key == "repeat_all":
                self._play_queue_index((self.current_index + 1) % len(self.queue))
            else:
                if self.current_index + 1 < len(self.queue):
                    self._play_queue_index(self.current_index + 1)
                else:
                    self._update_player_header()

        # -- Click Events
        def on_seek_bar_seek_requested(self, event: SeekBar.SeekRequested) -> None:
            self._seek_absolute_worker(event.target_sec)

        def on_lyric_line_jump_to(self, event: LyricLine.JumpTo) -> None:
            self.query_one("#seek-bar", SeekBar).flash()
            self._seek_absolute_worker(event.ts)

        def on_spectrum_panel_cycle_mode_requested(
            self, _event: SpectrumPanel.CycleModeRequested
        ) -> None:
            self.action_cycle_spectrum_mode(force=True)

        def on_tactile_button_pressed(self, event: TactileButton.Pressed) -> None:
            aid = event.action_id
            if aid.startswith("view:"):
                self._switch_view(aid.split(":", 1)[1])
            elif aid == "source":
                self.action_cycle_source(force=True)
            elif aid == "format":
                self.action_cycle_format(force=True)
            elif aid == "prev":
                self.action_prev_track()
            elif aid == "pause":
                self.action_toggle_pause()
            elif aid == "next":
                self.action_next_track()
            elif aid == "mode":
                self.action_cycle_mode()
            elif aid == "mute":
                self.action_toggle_mute()

        @work(thread=True)
        def _seek_absolute_worker(self, target_sec: float) -> None:
            if not self.audio.is_running():
                return
            try:
                self.audio.cmd("seek", max(0.0, target_sec), "absolute")
            except ApiError:
                pass

        @work(thread=True)
        def _audio_cmd_worker(self, *args: Any) -> None:
            if not self.audio.is_running():
                return
            try:
                self.audio.cmd(*args)
            except ApiError:
                pass

        # -- Selection & Focus Helpers
        def _is_typing(self) -> bool:
            return isinstance(self.focused, Input)

        def _active_table(self) -> tuple[str, DataTable]:
            if self.active_view == "pane-queue":
                return "queue", self.query_one("#queue-table", DataTable)
            if self.active_view == "pane-library":
                return "library", self.query_one("#library-table", DataTable)
            return "search", self.query_one("#search-table", DataTable)

        def _highlighted_track(self) -> dict | None:
            kind, tbl = self._active_table()
            if tbl.has_class("hidden") or tbl.row_count == 0:
                return None
            row = tbl.cursor_row
            if kind == "search" and 0 <= row < len(self.search_results):
                return self.search_results[row]
            if kind == "queue" and 0 <= row < len(self.queue):
                return self.queue[row]
            return None

        # -- Actions
        def action_focus_search(self) -> None:
            if self._is_typing():
                return
            inp = self.query_one("#search-input", Input)
            inp.focus()
            inp.action_select_all()

        def action_blur_search(self) -> None:
            _, tbl = self._active_table()
            if not tbl.has_class("hidden"):
                tbl.focus()
            else:
                self.set_focus(None)

        def action_cycle_view(self) -> None:
            if self._is_typing():
                return
            order = ("pane-search", "pane-queue", "pane-library")
            nxt = order[(order.index(self.active_view) + 1) % len(order)]
            self._switch_view(nxt)

        def action_cycle_source(self, force: bool = False) -> None:
            if self._is_typing() and not force:
                return
            self.source_idx = (self.source_idx + 1) % len(SOURCES)
            self._update_filter_pills()
            lbl = SOURCES[self.source_idx][0]
            self.notify(f"音源：{lbl}", timeout=1.6)
            # If user switched source mid-search, immediately re-search on new source!
            if self.is_searching:
                kw = self.query_one("#search-input", Input).value.strip()
                if kw:
                    self._begin_search(kw)

        def action_cycle_format(self, force: bool = False) -> None:
            if self._is_typing() and not force:
                return
            self.format_idx = (self.format_idx + 1) % len(FORMATS)
            self._update_filter_pills()
            lbl = FORMATS[self.format_idx][0]
            self.notify(f"音质筛选：{lbl}", timeout=1.6)

        def action_toggle_pause(self) -> None:
            if self._is_typing():
                return
            if not self.current_track:
                if self.queue:
                    self._play_queue_index(0)
                elif self.search_results:
                    self._play_from_search(self.search_results[0])
                return
            self._audio_cmd_worker("cycle", "pause")

        def action_next_track(self) -> None:
            if self._is_typing() or not self.queue:
                return
            mode_key = PLAY_MODES[self.play_mode_idx][0]
            if mode_key == "shuffle" and len(self.queue) > 1:
                choices = [i for i in range(len(self.queue)) if i != self.current_index]
                self._play_queue_index(random.choice(choices))
            else:
                self._play_queue_index((self.current_index + 1) % len(self.queue))

        def action_prev_track(self) -> None:
            if self._is_typing() or not self.queue:
                return
            self._play_queue_index((self.current_index - 1) % len(self.queue))

        def action_seek_back(self) -> None:
            if self._is_typing():
                return
            self.query_one("#seek-bar", SeekBar).flash()
            self._audio_cmd_worker("seek", -5, "relative")

        def action_seek_forward(self) -> None:
            if self._is_typing():
                return
            self.query_one("#seek-bar", SeekBar).flash()
            self._audio_cmd_worker("seek", 5, "relative")

        def action_seek_back_big(self) -> None:
            if self._is_typing():
                return
            self.query_one("#seek-bar", SeekBar).flash()
            self._audio_cmd_worker("seek", -15, "relative")

        def action_seek_forward_big(self) -> None:
            if self._is_typing():
                return
            self.query_one("#seek-bar", SeekBar).flash()
            self._audio_cmd_worker("seek", 15, "relative")

        def action_vol_down(self) -> None:
            if self._is_typing():
                return
            self.volume = max(0, self.volume - 5)
            self._audio_cmd_worker("set_property", "volume", self.volume)
            self._update_player_header()

        def action_vol_up(self) -> None:
            if self._is_typing():
                return
            self.volume = min(100, self.volume + 5)
            self._audio_cmd_worker("set_property", "volume", self.volume)
            self._update_player_header()

        def action_toggle_mute(self) -> None:
            if self._is_typing():
                return
            self.muted = not self.muted
            self._audio_cmd_worker("set_property", "mute", self.muted)
            self._update_player_header()

        def action_cycle_mode(self) -> None:
            if self._is_typing():
                return
            self.play_mode_idx = (self.play_mode_idx + 1) % len(PLAY_MODES)
            _, label, icon, short = PLAY_MODES[self.play_mode_idx]
            self.query_one("#btn-mode", TactileButton).update(f"{icon} {short}")
            self.notify(f"播放模式：{label}", timeout=1.6)

        def action_add_to_queue(self) -> None:
            if self._is_typing():
                return
            kind, tbl = self._active_table()
            if kind != "search" or tbl.has_class("hidden") or not self.search_results:
                return
            row = tbl.cursor_row
            if 0 <= row < len(self.search_results):
                tr = self.search_results[row]
                self.queue.append(tr)
                self._refresh_queue_table()
                self.notify(f"已入队：{tr.get('name', '')} - {tr.get('artist', '')}", timeout=1.8)

        def action_add_all_to_queue(self) -> None:
            if self._is_typing() or not self.search_results:
                return
            existing = {tr.get("id") for tr in self.queue}
            added = 0
            for tr in self.search_results:
                if tr.get("id") not in existing:
                    self.queue.append(tr)
                    existing.add(tr.get("id"))
                    added += 1
            self._refresh_queue_table()
            self.notify(f"已批量入队 {added} 首", timeout=1.8)

        def action_remove_from_queue(self) -> None:
            if self._is_typing():
                return
            kind, tbl = self._active_table()
            if kind != "queue" or tbl.has_class("hidden") or not self.queue:
                return
            row = tbl.cursor_row
            if 0 <= row < len(self.queue):
                removed = self.queue.pop(row)
                if row < self.current_index:
                    self.current_index -= 1
                elif row == self.current_index:
                    self.current_index = -1
                self._refresh_queue_table()
                self.notify(f"已移出队列：{removed.get('name', '')}", timeout=1.8)

        def action_clear_queue(self) -> None:
            if self._is_typing():
                return
            self.queue.clear()
            self.current_index = -1
            self._refresh_queue_table()
            self.notify("播放队列已清空", timeout=1.8)

        def action_download_selected(self) -> None:
            if self._is_typing():
                return
            tr = self._highlighted_track() or self.current_track
            if not tr or not tr.get("id"):
                self.notify("请先选中一首歌曲", severity="warning", timeout=2)
                return
            self._active_downloads += 1
            self.query_one("#dl-pill").remove_class("hidden")
            self._download_worker(tr)

        def _finish_download_badge(self) -> None:
            self._active_downloads = max(0, self._active_downloads - 1)
            if self._active_downloads == 0:
                self.query_one("#dl-pill").add_class("hidden")

        @work(thread=True)
        def _download_worker(self, track: dict) -> None:
            name = f"{track.get('name', '')} - {track.get('artist', '')}"
            self.call_from_thread(self.notify, f"开始下载到服务端曲库：{name}", timeout=2.5)
            try:
                r = self.api.start_download(track["id"])
                if r.get("status") == "done":
                    self.call_from_thread(self.notify, f"已在曲库：{r.get('path')}", timeout=3.5)
                    self._load_library_worker()
                    return
                job_id = r["job_id"]
                for _ in range(300):
                    if self._stop_poller.is_set():
                        return
                    time.sleep(1)
                    j = self.api.job_status(job_id)
                    if j.get("status") == "done":
                        self.call_from_thread(self.notify, f"入库完成：{j.get('path')}", title="下载完成", timeout=4.5)
                        self._load_library_worker()
                        return
                    if j.get("status") == "fail":
                        self.call_from_thread(
                            self.notify,
                            f"下载失败：{j.get('error') or '未知错误'}",
                            severity="error",
                            timeout=4.5,
                        )
                        return
                self.call_from_thread(self.notify, "下载超时，请稍后按 r 刷新曲库", severity="warning")
            except ApiError as e:
                self.call_from_thread(self.notify, f"下载出错：{e}", severity="error")
            finally:
                self.call_from_thread(self._finish_download_badge)

        def action_cycle_spectrum_mode(self, force: bool = False) -> None:
            if self._is_typing() and not force:
                return
            order = ("compact", "expanded", "hidden")
            self.spectrum_mode = order[(order.index(self.spectrum_mode) + 1) % len(order)]
            spec = self.query_one("#spectrum-panel", SpectrumPanel)
            lyrics = self.query_one("#lyrics-scroll")
            spec.mode = self.spectrum_mode
            if self.spectrum_mode == "compact":
                spec.remove_class("hidden")
                spec.remove_class("expanded")
                lyrics.remove_class("hidden")
                self.notify("频谱模式：紧凑 RTA + 歌词", timeout=1.5)
            elif self.spectrum_mode == "expanded":
                spec.remove_class("hidden")
                spec.add_class("expanded")
                lyrics.add_class("hidden")
                self.notify("频谱模式：沉浸大频谱（再按 v 隐藏）", timeout=1.5)
            else:
                spec.add_class("hidden")
                spec.remove_class("expanded")
                lyrics.remove_class("hidden")
                self.notify("频谱模式：已隐藏（按 v 恢复）", timeout=1.5)

        def action_toggle_lyrics(self) -> None:
            if self._is_typing():
                return
            self.query_one("#right-pane").toggle_class("hidden")

        def action_refresh_library(self) -> None:
            if self._is_typing():
                return
            self._load_library_worker()
            self.notify("正在刷新服务端曲库…", timeout=1.4)

        def action_tab_search(self) -> None:
            if not self._is_typing():
                self._switch_view("pane-search")

        def action_tab_queue(self) -> None:
            if not self._is_typing():
                self._switch_view("pane-queue")

        def action_tab_library(self) -> None:
            if not self._is_typing():
                self._switch_view("pane-library")

        def action_cursor_down(self) -> None:
            if self._is_typing():
                return
            _, tbl = self._active_table()
            if tbl.has_focus:
                tbl.action_cursor_down()

        def action_cursor_up(self) -> None:
            if self._is_typing():
                return
            _, tbl = self._active_table()
            if tbl.has_focus:
                tbl.action_cursor_up()

        def action_quit_key(self) -> None:
            if self._is_typing():
                return
            self.action_force_quit()

        def action_force_quit(self) -> None:
            self._stopped_manually = True
            self._stop_poller.set()
            self.audio.quit()
            self.exit(0)

    return MusicApp(api, initial_kw=initial_query)


def run_tui(initial_query: str = "") -> int:
    url, key = load_config()
    api = Api(url, key)
    app = build_tui_app(api, initial_query=initial_query)
    return app.run() or 0


# ---------------------------------------------------------------------------
# Classic One-shot CLI & Fallback REPL (compatible with original music.py)
# ---------------------------------------------------------------------------

class CliClient:
    def __init__(self) -> None:
        url, key = load_config()
        self.api = Api(url, key)
        self.audio = AudioEngine(enable_spectrum=False)
        self.results: list[dict] = []

    def do_search(self, kw: str, source: str = "kuwo,netease", fmt: str = "all") -> None:
        print(f"搜索中：{kw}（音源 {source}，可能要几秒）…")
        self.results = self.api.search(kw, source, fmt)
        self.show_list()

    def show_list(self) -> None:
        if not self.results:
            print("无结果，换个关键词或音源试试。")
            return
        for i, t in enumerate(self.results, 1):
            print(
                f"{i:>3}. {t['name']} - {t['artist']}  "
                f"[{t['src']}/{t['ext'] or '?'} {t['size_text'] or ''} "
                f"{fmt_dur(t['duration'])}]"
            )

    def pick(self, arg: str) -> dict:
        try:
            n = int(arg)
        except ValueError:
            raise ApiError("用法：p <编号>，编号来自最近一次搜索") from None
        if not 1 <= n <= len(self.results):
            raise ApiError(f"编号超出范围（共 {len(self.results)} 条），先 s 搜索")
        return self.results[n - 1]

    def play(self, t: dict, append: bool = False) -> None:
        url = self.api.stream_url(t["id"])
        self.audio.load(
            url,
            ext=str(t.get("ext") or ""),
            duration=float(t.get("duration") or 0.0),
            title=f"{t['name']} - {t['artist']}",
        )
        print(f"播放：{t['name']} - {t['artist']}")

    def download(self, t: dict) -> None:
        r = self.api.start_download(t["id"])
        if r.get("status") == "done":
            print(f"已在曲库：{r.get('path')}")
            return
        print(f"下载中：{t['name']} - {t['artist']} …")
        job = r["job_id"]
        for _ in range(300):
            time.sleep(1)
            j = self.api.job_status(job)
            if j["status"] == "done":
                print(f"下载完成：{j['path']}")
                return
            if j["status"] == "fail":
                raise ApiError(f"下载失败：{j.get('error') or '未知错误'}")
        raise ApiError("下载超时，稍后用 library 命令查看")

    def lyric(self, t: dict) -> None:
        text = self.api.lyric(t["id"])
        if not text:
            print("这首没有歌词。")
            return
        lines = text.splitlines()
        print("\n".join(lines[:40]))
        if len(lines) > 40:
            print(f"…（共 {len(lines)} 行）")

    def now(self) -> None:
        title = self.audio.get("media-title")
        if not title:
            print("当前没有播放。")
            return
        pos, dur = self.audio.get("time-pos"), self.audio.get("duration")
        paused = "（暂停）" if self.audio.get("pause") else ""
        print(f"{title}  {fmt_dur(pos)}/{fmt_dur(dur)}{paused}")

    def repl(self) -> int:
        print(
            "music (REPL) — s <关键词> 搜索 | p <n> 播放 | d <n> 下载 | "
            "l <n> 歌词 | pause/stop/now/vol/seek | q 退出"
        )
        while True:
            try:
                line = input("music> ").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            try:
                if self.dispatch(line):
                    break
            except ApiError as e:
                print(f"错误：{e}")
        self.audio.quit()
        return 0

    def dispatch(self, line: str) -> bool:
        parts = shlex.split(line)
        cmd, args = parts[0].lower(), parts[1:]
        if cmd in ("q", "quit", "exit"):
            return True
        if cmd in ("s", "search"):
            source, fmt, words = "kuwo,netease", "all", []
            it = iter(args)
            for a in it:
                if a == "--source":
                    source = next(it, "kuwo,netease")
                elif a == "--format":
                    fmt = next(it, "all")
                else:
                    words.append(a)
            if not words:
                raise ApiError("用法：s <关键词> [--source kuwo,netease] [--format flac]")
            self.do_search(" ".join(words), source, fmt)
        elif cmd in ("list", "ls"):
            self.show_list()
        elif cmd in ("p", "play"):
            self.play(self.pick(args[0] if args else ""))
        elif cmd in ("a", "add"):
            self.play(self.pick(args[0] if args else ""), append=True)
        elif cmd in ("d", "download"):
            self.download(self.pick(args[0] if args else ""))
        elif cmd in ("l", "lyric"):
            self.lyric(self.pick(args[0] if args else ""))
        elif cmd in ("pause", "resume"):
            self.audio.cmd("cycle", "pause")
            self.now()
        elif cmd == "stop":
            self.audio.cmd("stop")
        elif cmd == "now":
            self.now()
        elif cmd == "vol" and args:
            self.audio.cmd("set_property", "volume", max(0, min(100, float(args[0]))))
        elif cmd == "seek" and args:
            self.audio.cmd("seek", float(args[0]), "relative")
        elif cmd == "library":
            tracks = self.api.library()
            if not tracks:
                print("曲库为空。")
            for t in tracks:
                print(f"{t['name']} - {t['artist']}  {t['path']}")
        elif cmd in ("h", "help"):
            print(
                "s <关键词> [--source ..] [--format ..] | list | p/a/d/l <n> | "
                "pause resume next prev stop now vol <0-100> seek <秒> | library | q"
            )
        else:
            print(f"未知命令：{cmd}（h 看帮助）")
        return False


HELP = """music — Studio 级全屏终端音乐播放器（零外部播放器依赖 · 内嵌 CoreAudio + 1024 点实时 FFT 频谱）

用法:
  music                     启动全屏 Studio TUI 播放器
  music -q <关键词>         启动 TUI 并立即搜索
  music search <关键词>     一次性 CLI 搜索并列出结果
  music play <关键词>       一次性 CLI 搜索并播放第一条（Ctrl+C 停止）
  music download <关键词>   一次性 CLI 搜索并下载第一条到服务端曲库
  music --repl              旧版命令行交互模式

TUI 常用快捷键:
  /         聚焦搜索框      Enter   播放选中曲目      a / A   单首/全部入队
  s / f     切换音源/音质   Space   暂停 / 继续       ← / →   快退/快进 5 秒
  n / p     下一首 / 上一首  - / +   调节音量          M       静音
  v         切换频谱模式     m       切换循环模式      d       下载到服务端曲库
  Tab / 1-3 切搜索/队列/曲库 L       显隐右侧歌词台    q       退出

配置: 环境变量 MUSIC_API_URL / MUSIC_API_KEY，
  或 ~/.config/music-online/config.json {"url": "...", "key": "..."}
"""


def main(argv: list[str]) -> int:
    if argv and argv[0] in ("-h", "--help", "help"):
        print(HELP)
        return 0
    try:
        if not argv:
            return run_tui()
        if argv[0] in ("-q", "--query", "tui"):
            return run_tui(" ".join(argv[1:]).strip())
        if argv[0] == "--repl":
            return CliClient().repl()

        cmd, kw = argv[0], " ".join(argv[1:])
        if cmd not in ("search", "play", "download") or not kw:
            print(HELP)
            return 2
        client = CliClient()
        client.do_search(kw)
        if cmd == "search" or not client.results:
            return 0 if client.results else 1
        if cmd == "download":
            client.download(client.results[0])
            return 0
        client.play(client.results[0])
        print("播放中，Ctrl+C 停止。")
        try:
            while True:
                time.sleep(0.5)
                if client.audio.get("idle-active"):
                    break
        except KeyboardInterrupt:
            print()
        client.audio.quit()
        return 0
    except ApiError as e:
        print(f"错误：{e}", file=sys.stderr)
        return 1


def entry() -> None:
    raise SystemExit(main(sys.argv[1:]))


if __name__ == "__main__":
    entry()
