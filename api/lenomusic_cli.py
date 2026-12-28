#!/usr/bin/env python3
"""
lenomusic_cli.py — LenoMusic 独立命令行搜索与下载工具（单文件可运行版）
========================================================================
提取自开源仓库: https://github.com/cheng8214/LenoMusic (Apache-2.0 License)

特点:
  - 单文件自包含，无需 LenoLang 运行时，可直接用 Python 3 运行
  - 支持 5 大音源: kuwo (酷我), netease (网易云), kugou (酷狗), qq (QQ音乐), yinyueku (音乐库)
  - 两阶段并发搜索（官方搜索 -> 轮转切片并发探测直链/体积 -> 过滤无体积与试听片段）
  - Range 1MB 分片断点续传、未完成文件 `@` 前缀原子重命名、多线程并行下载、Ctrl+C 优雅中断
  - 支持双语/原文/译文歌词抓取（酷我 yeelion XOR+zlib+GB18030 解码、网易云/QQ/酷狗/音乐库）

依赖安装:
  pip install requests pycryptodome
  （说明: pycryptodome 仅用于网易云 weapi 与 QQ QIMEI36 注册；酷我 DES 已纯 Python 实现）

环境变量（可选）:
  - LENOMUSIC_TIMEOUT     默认 HTTP 超时时间（秒），默认 20
  - LENOMUSIC_QIMEI36     覆盖 QQ 音乐默认回退 QIMEI36 设备指纹
  - LENOMUSIC_VERIFY_SSL  "1" 开启 SSL 证书校验（也可使用命令行 --verify-ssl）

快速示例:
  # 仅搜索（全部音源）
  python3 lenomusic_cli.py search "周杰伦 晴天"

  # 指定音源搜索并限制格式为 flac
  python3 lenomusic_cli.py search "晴天" --source kuwo,kugou --format flac -l 10

  # 交互式搜索并选择编号下载（支持输入如 1,3-5 或 all）
  python3 lenomusic_cli.py download "周杰伦 晴天" -o ./downloads

  # 非交互下载前 3 首，4 线程并发，使用 "歌手 - 歌名" 命名
  python3 lenomusic_cli.py download "晴天" -n 3 -w 4 --name-order artist_name -o ./downloads

  # 仅下载歌词（双语/原文/译文）
  python3 lenomusic_cli.py download "晴天" -n 1 --lyric-only --lyric-mode both

合规声明:
  本工具仅用于协议研究、个人学习与已购内容备份，请遵守各平台服务条款与版权法规。
"""

from __future__ import annotations

import argparse
import base64
import concurrent.futures
import dataclasses
import hashlib
import json
import os
import random
import re
import sys
import threading
import time
import unicodedata
import urllib.parse
import zlib
from typing import Callable, Dict, List, Optional, Sequence, Tuple

try:
    import requests
except ImportError:
    requests = None  # type: ignore[assignment]

try:
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad as pkcs7_pad

    HAS_PYCRYPTODOME = True
except ImportError:
    HAS_PYCRYPTODOME = False


# =============================================================================
# 全局配置（可通过 CLI 参数或环境变量覆盖）
# =============================================================================

VERSION = "0.2.10-py1"
ALL_SOURCES: Tuple[str, ...] = ("kuwo", "netease", "kugou", "qq", "yinyueku")
SOURCE_LABELS: Dict[str, str] = {
    "kuwo": "酷我",
    "netease": "网易云",
    "kugou": "酷狗",
    "qq": "QQ音乐",
    "yinyueku": "音乐库",
}

DEFAULT_TIMEOUT = int(os.getenv("LENOMUSIC_TIMEOUT", "20"))
VERIFY_SSL = os.getenv("LENOMUSIC_VERIFY_SSL", "0") == "1"
CHUNK_SIZE = 1048576  # 1 MB 分片
MAX_RETRY = 3
DL_DEFAULT_WORKERS = 4
PROBE_THREADS = 12
FILE_SAFE_CHARS = r'\/:*?"<>|'
BOM = "\ufeff"

UA_CHROME_134 = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Safari/537.36"
)
UA_CHROME_148 = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
)
UA_OKHTTP = "okhttp/3.10.0"

ProgressCallback = Optional[Callable[[str, int, int, int, str], None]]


# =============================================================================
# 1. 数据契约与通用工具
# =============================================================================

@dataclasses.dataclass
class SongRow:
    id: str = ""
    name: str = ""
    artist: str = ""
    album: str = ""
    duration: int = 0
    ext: str = ""
    size_text: str = ""
    bytes: int = 0
    src: str = "kuwo"
    url: str = ""
    cover_url: str = ""

    @property
    def has_size(self) -> bool:
        return bool(self.size_text) and self.bytes > 0

    def match_filter(self, query: str) -> bool:
        """空格分词 AND 筛选，支持 `歌手:`/`专辑:`/`歌名:` 前缀。"""
        q = query.strip().replace("\u3000", " ")
        if not q:
            return True
        for word in q.split(" "):
            one = word.strip()
            if not one:
                continue
            field = ""
            val = one
            sep = one.find(":")
            if sep < 0:
                sep = one.find("：")
            if sep > 0:
                field = one[:sep].lower()
                val = one[sep + 1 :]
            if field in ("歌手", "artist"):
                hay = self.artist
            elif field in ("专辑", "album"):
                hay = self.album
            elif field in ("歌名", "name", "title"):
                hay = self.name
            else:
                hay = f"{self.name} {self.artist} {self.album}"
            if val.lower() not in hay.lower():
                return False
        return True


def fmt_size(nbytes: int) -> str:
    if nbytes <= 0:
        return ""
    if nbytes >= 1073741824:
        return f"{int(nbytes * 100 / 1073741824) / 100:.2f} GB"
    if nbytes >= 1048576:
        return f"{int(nbytes * 100 / 1048576) / 100:.2f} MB"
    return f"{nbytes // 1024} KB"


def format_duration(secs: int) -> str:
    if secs <= 0:
        return "-:-"
    return f"{secs // 60}:{secs % 60:02d}"


def sanitize_filename(raw: str) -> str:
    out = raw
    for ch in FILE_SAFE_CHARS:
        out = out.replace(ch, "_")
    return out.strip()


def ext_from_url(link: str) -> str:
    low = link.lower().split("?", 1)[0]
    for ext in ("flac", "mp3", "m4a", "ogg", "wav", "ape"):
        if low.endswith("." + ext):
            return ext
    return ""


def total_from_range(content_range: str) -> int:
    if not content_range or "/" not in content_range:
        return -1
    tail = content_range.split("/", 1)[1].strip()
    if not tail or tail == "*" or not tail.isdigit():
        return -1
    return int(tail)


def is_trial_clip(row: SongRow) -> bool:
    """判定是否为 30 秒试听片段（时长 >= 60s 时按码率下限拦截）。"""
    if row.duration < 60 or row.bytes <= 0:
        return False
    min_bps = 20000 if row.ext in ("flac", "wav", "ape") else 5500
    return row.bytes < row.duration * min_bps


def slice_rows_round_robin(rows: List[SongRow], k: int) -> List[List[SongRow]]:
    if not rows:
        return []
    k = max(1, min(k, len(rows)))
    return [rows[j::k] for j in range(k)]


def _require_requests() -> None:
    if requests is None:
        raise RuntimeError("缺少依赖 requests，请先执行: pip install requests pycryptodome")


def _make_session(timeout: int = DEFAULT_TIMEOUT) -> "requests.Session":
    _require_requests()
    s = requests.Session()
    s.verify = VERIFY_SSL
    s.headers.update({"User-Agent": UA_CHROME_134})
    s._leno_timeout = timeout  # type: ignore[attr-defined]
    return s


# =============================================================================
# 2. 加密与签名（kuwo_des / netease_crypto / qq_crypto）
# =============================================================================

class KuwoDES:
    """酷我官方 mobi.s 接口的小端位序 DES 变体（密钥 ylzsxkwm）。"""

    MASK32 = 0xFFFFFFFF
    MASK64 = 0xFFFFFFFFFFFFFFFF
    SECRET_KEY_SONG = "ylzsxkwm"

    ROTLS = [1, 1, 2, 2, 2, 2, 2, 2, 1, 2, 2, 2, 2, 2, 2, 1]
    ROTMASK = [0, 0x100001, 0x300003]
    E = [
        31, 0, 1, 2, 3, 4, -1, -1, 3, 4, 5, 6, 7, 8, -1, -1,
        7, 8, 9, 10, 11, 12, -1, -1, 11, 12, 13, 14, 15, 16, -1, -1,
        15, 16, 17, 18, 19, 20, -1, -1, 19, 20, 21, 22, 23, 24, -1, -1,
        23, 24, 25, 26, 27, 28, -1, -1, 27, 28, 29, 30, 31, 30, -1, -1,
    ]
    IP1 = [
        39, 7, 47, 15, 55, 23, 63, 31, 38, 6, 46, 14, 54, 22, 62, 30,
        37, 5, 45, 13, 53, 21, 61, 29, 36, 4, 44, 12, 52, 20, 60, 28,
        35, 3, 43, 11, 51, 19, 59, 27, 34, 2, 42, 10, 50, 18, 58, 26,
        33, 1, 41, 9, 49, 17, 57, 25, 32, 0, 40, 8, 48, 16, 56, 24,
    ]
    IP2 = [
        57, 49, 41, 33, 25, 17, 9, 1, 59, 51, 43, 35, 27, 19, 11, 3,
        61, 53, 45, 37, 29, 21, 13, 5, 63, 55, 47, 39, 31, 23, 15, 7,
        56, 48, 40, 32, 24, 16, 8, 0, 58, 50, 42, 34, 26, 18, 10, 2,
        60, 52, 44, 36, 28, 20, 12, 4, 62, 54, 46, 38, 30, 22, 14, 6,
    ]
    PBOX = [
        15, 6, 19, 20, 28, 11, 27, 16, 0, 14, 22, 25, 4, 17, 30, 9,
        1, 7, 23, 13, 31, 26, 2, 8, 18, 12, 29, 5, 21, 10, 3, 24,
    ]
    PC1 = [
        56, 48, 40, 32, 24, 16, 8, 0, 57, 49, 41, 33, 25, 17, 9, 1,
        58, 50, 42, 34, 26, 18, 10, 2, 59, 51, 43, 35, 62, 54, 46, 38,
        30, 22, 14, 6, 61, 53, 45, 37, 29, 21, 13, 5, 60, 52, 44, 36,
        28, 20, 12, 4, 27, 19, 11, 3,
    ]
    PC2 = [
        13, 16, 10, 23, 0, 4, -1, -1, 2, 27, 14, 5, 20, 9, -1, -1,
        22, 18, 11, 3, 25, 7, -1, -1, 15, 6, 26, 19, 12, 1, -1, -1,
        40, 51, 30, 36, 46, 54, -1, -1, 29, 39, 50, 44, 32, 47, -1, -1,
        43, 48, 38, 55, 33, 52, -1, -1, 45, 41, 49, 35, 28, 31, -1, -1,
    ]
    SBOX = [
        [14,4,3,15,2,13,5,3,13,14,6,9,11,2,0,5,4,1,10,12,15,6,9,10,1,8,12,7,8,11,7,0,0,15,10,5,14,4,9,10,7,8,12,3,13,1,3,6,15,12,6,11,2,9,5,0,4,2,11,14,1,7,8,13],
        [15,0,9,5,6,10,12,9,8,7,2,12,3,13,5,2,1,14,7,8,11,4,0,3,14,11,13,6,4,1,10,15,3,13,12,11,15,3,6,0,4,10,1,7,8,4,11,14,13,8,0,6,2,15,9,5,7,1,10,12,14,2,5,9],
        [10,13,1,11,6,8,11,5,9,4,12,2,15,3,2,14,0,6,13,1,3,15,4,10,14,9,7,12,5,0,8,7,13,1,2,4,3,6,12,11,0,13,5,14,6,8,15,2,7,10,8,15,4,9,11,5,9,0,14,3,10,7,1,12],
        [7,10,1,15,0,12,11,5,14,9,8,3,9,7,4,8,13,6,2,1,6,11,12,2,3,0,5,14,10,13,15,4,13,3,4,9,6,10,1,12,11,0,2,5,0,13,14,2,8,15,7,4,15,1,10,7,5,6,12,11,3,8,9,14],
        [2,4,8,15,7,10,13,6,4,1,3,12,11,7,14,0,12,2,5,9,10,13,0,3,1,11,15,5,6,8,9,14,14,11,5,6,4,1,3,10,2,12,15,0,13,2,8,5,11,8,0,15,7,14,9,4,12,7,10,9,1,13,6,3],
        [12,9,0,7,9,2,14,1,10,15,3,4,6,12,5,11,1,14,13,0,2,8,7,13,15,5,4,10,8,3,11,6,10,4,6,11,7,9,0,6,4,2,13,1,9,15,3,8,15,3,1,14,12,5,11,0,2,12,14,7,5,10,8,13],
        [4,1,3,10,15,12,5,0,2,11,9,6,8,7,6,9,11,4,12,15,0,3,10,5,14,13,7,8,13,14,1,2,13,6,14,9,4,1,2,14,11,13,5,0,1,10,8,3,0,11,3,5,9,4,15,2,7,8,12,15,10,7,6,12],
        [13,7,10,0,6,9,5,15,8,4,3,10,11,14,12,5,2,11,9,6,15,12,0,3,4,1,14,13,1,2,7,8,1,2,12,15,10,4,0,3,13,14,6,9,7,8,9,6,15,1,5,12,3,10,14,5,8,7,11,0,4,13,2,11],
    ]

    @classmethod
    def _shuffle(cls, table: List[int], bits: int, value: int) -> int:
        out = 0
        for p in range(bits):
            src = table[p]
            if src >= 0 and ((value >> src) & 1):
                out |= 1 << p
        return out & cls.MASK64

    @classmethod
    def _make_subkeys(cls, key_int: int, mode: int = 0) -> List[int]:
        keys: List[int] = []
        cv = cls._shuffle(cls.PC1, 56, key_int)
        for amt in cls.ROTLS:
            mask = cls.ROTMASK[amt]
            cv = (((cv & mask) << (28 - amt)) | ((cv & (cls.MASK64 - mask)) >> amt)) & cls.MASK64
            keys.append(cls._shuffle(cls.PC2, 64, cv))
        return list(reversed(keys)) if mode == 1 else keys

    @classmethod
    def _des64(cls, keys: List[int], block: int) -> int:
        permuted = cls._shuffle(cls.IP2, 64, block)
        left, right = permuted & cls.MASK32, (permuted >> 32) & cls.MASK32
        for k in keys:
            mixed = cls._shuffle(cls.E, 64, right) ^ k
            bits = 0
            for b in range(7, -1, -1):
                idx = (mixed >> (b * 8)) & 0xFF
                bits = (bits << 4) | (cls.SBOX[b][idx] & 15)
            left, right = right, (left ^ cls._shuffle(cls.PBOX, 32, bits)) & cls.MASK32
        pre = ((left & cls.MASK32) << 32) | (right & cls.MASK32)
        return cls._shuffle(cls.IP1, 64, pre) & cls.MASK64

    @classmethod
    def crypt_bytes(cls, msg: bytes, mode: int = 0) -> bytes:
        key_bytes = cls.SECRET_KEY_SONG.encode("utf-8")[:8]
        key_int = int.from_bytes(key_bytes, "little") & cls.MASK64
        keys = cls._make_subkeys(key_int, mode)
        out = bytearray()
        total = len(msg)
        full_blocks = total // 8
        for m in range(full_blocks):
            block = int.from_bytes(msg[m * 8 : m * 8 + 8], "little") & cls.MASK64
            out.extend(cls._des64(keys, block).to_bytes(8, "little"))
        if (total % 8) != 0 or mode == 0:
            tail = msg[full_blocks * 8 :].ljust(8, b"\x00")
            block = int.from_bytes(tail, "little") & cls.MASK64
            out.extend(cls._des64(keys, block).to_bytes(8, "little"))
        return bytes(out)

    @classmethod
    def encrypt_query(cls, query: str) -> str:
        return base64.b64encode(cls.crypt_bytes(query.encode("utf-8"), mode=0)).decode("ascii")


class NeteaseCrypto:
    IV = b"0102030405060708"
    KEY_ONE = b"0CoJUm6Qyw8W8jud"
    KEY_TWO = b"xYz9Kq2LmN8pR4sT"
    PUB_EXP = 65537
    MODULUS = int(
        "e0b509f6259df8642dbc35662901477df22677ec152b5ff68ace615bb7b72515"
        "2b3ab17a876aea8a5aa76d2e417629ec4ee341f56135fccf695280104e0312ec"
        "bda92557c93870114af6c9d05c4f7f0c3685b7a46bee255932575cce10b424d8"
        "13cfe4875d3e82047b97ddef52741d546b8e289dc6935b3ece0462db0a22b8e7",
        16,
    )

    @classmethod
    def _aes_once(cls, text: str, key: bytes) -> str:
        if not HAS_PYCRYPTODOME:
            raise RuntimeError("网易云 weapi 需要 pycryptodome，请执行: pip install pycryptodome")
        cipher = AES.new(key, AES.MODE_CBC, cls.IV)
        encrypted = cipher.encrypt(pkcs7_pad(text.encode("utf-8"), AES.block_size))
        return base64.b64encode(encrypted).decode("ascii")

    @classmethod
    def rsa_encrypt(cls, key: bytes) -> str:
        m = int.from_bytes(key[::-1], "big")
        return format(pow(m, cls.PUB_EXP, cls.MODULUS), "x").zfill(256)

    @staticmethod
    def url_safe_b64(s: str) -> str:
        return s.replace("+", "%2B").replace("/", "%2F").replace("=", "%3D")

    @classmethod
    def weapi_body(cls, json_payload: str) -> str:
        step1 = cls._aes_once(json_payload, cls.KEY_ONE)
        params = cls._aes_once(step1, cls.KEY_TWO)
        enc_sec_key = cls.rsa_encrypt(cls.KEY_TWO)
        return f"params={cls.url_safe_b64(params)}&encSecKey={enc_sec_key}"


class QQCrypto:
    SECRET = "ZdJqM15EeO2zWc08"
    APP_KEY = "0AND0HD6FE4HY80F"
    PROXY = "https://api.tencentmusic.com/tme/trpc/proxy"
    PROXY_APPID = "qimei_qq_android"
    PROXY_SIGN_SALT = "qimei_qq_androidpzAuCmaFAaFaHrdakPjLIEqKrGnSOOvH"
    APP_VERSION = "13.2.5.8"
    RAND_CHARS = "adbcdef1234567890"
    MODULUS = int(
        "c4231830a2eb5fc2827170641e79d80fec51bda9a22e4b4ab37d1f205a4ae44d"
        "928cda25879f66a3429051663312a127faf8a246bdaaf63918417e90d7c95b59"
        "08aa6a2d0f852e4a6770294a548ac1c2fe8f1f252fb826f4ac86ab9a00e7ce47"
        "d002a56e7c4b51eb889acc60ca6adbc9f72e81f4d31b1dd7464805264530ab1d",
        16,
    )
    PUB_EXP = 65537
    FALLBACK_Q36 = os.getenv("LENOMUSIC_QIMEI36", "6c9d3cd110abca9b16311cee10001e717614")

    @classmethod
    def _rsa_pkcs1_v15_b64(cls, data: bytes) -> str:
        k = 128
        ps = bytes(random.randint(1, 255) for _ in range(k - 3 - len(data)))
        em = b"\x00\x02" + ps + b"\x00" + data
        c = pow(int.from_bytes(em, "big"), cls.PUB_EXP, cls.MODULUS)
        return base64.b64encode(c.to_bytes(k, "big")).decode("ascii")

    @classmethod
    def _aes_cbc_b64(cls, text: str, key: bytes) -> str:
        cipher = AES.new(key, AES.MODE_CBC, key)
        encrypted = cipher.encrypt(pkcs7_pad(text.encode("utf-8"), AES.block_size))
        return base64.b64encode(encrypted).decode("ascii")

    @staticmethod
    def _random_imei() -> str:
        digits = [random.randint(0, 9) for _ in range(14)]
        total = 0
        for i, d in enumerate(digits):
            if i % 2 == 1:
                d *= 2
                if d > 9:
                    d -= 9
            total += d
        return "".join(str(x) for x in digits) + str((10 - (total % 10)) % 10)

    @classmethod
    def register_qimei(cls) -> str:
        if not HAS_PYCRYPTODOME or requests is None:
            return cls.FALLBACK_Q36
        try:
            crypt_key = "".join(random.choice(cls.RAND_CHARS) for _ in range(16)).encode("ascii")
            ts = int(time.time())
            nonce = "".join(random.choice(cls.RAND_CHARS) for _ in range(16))
            extra = '{"appKey":"' + cls.APP_KEY + '"}'
            beacon = "".join(f"k{i}:{random.randint(0, 999999)};" for i in range(1, 41))
            payload = json.dumps(
                {
                    "appKey": cls.APP_KEY,
                    "appVersion": cls.APP_VERSION,
                    "channelId": "10003505",
                    "sdkVersion": "1.2.13.6",
                    "targetSdkVersion": 33,
                    "osVersion": "10",
                    "model": "MI 6",
                    "brand": "Xiaomi",
                    "packageName": "com.tencent.qqmusic",
                    "imei": cls._random_imei(),
                    "beaconIdSrc": beacon,
                    "reserved": json.dumps({"harmony": "0", "clone": "0"}),
                },
                separators=(",", ":"),
            )
            key_b64 = cls._rsa_pkcs1_v15_b64(crypt_key)
            params_b64 = cls._aes_cbc_b64(payload, crypt_key)
            sign = hashlib.md5(
                f"{key_b64}{params_b64}{ts * 1000}{nonce}{cls.SECRET}{extra}".encode("utf-8")
            ).hexdigest()
            hsign = hashlib.md5(
                f"{cls.PROXY_APPID}{cls.PROXY_SIGN_SALT}{ts}".encode("utf-8")
            ).hexdigest()
            headers = {
                "Host": "api.tencentmusic.com",
                "method": "GetQimei",
                "service": "trpc.tme_datasvr.qimeiproxy.QimeiProxy",
                "appid": cls.PROXY_APPID,
                "sign": hsign,
                "user-agent": "QQMusic",
                "timestamp": str(ts),
                "Content-Type": "application/json",
            }
            body = {
                "app": 0,
                "os": 1,
                "qimeiParams": {
                    "key": key_b64,
                    "params": params_b64,
                    "time": str(ts),
                    "nonce": nonce,
                    "sign": sign,
                    "extra": extra,
                },
            }
            resp = requests.post(
                cls.PROXY, headers=headers, json=body, timeout=DEFAULT_TIMEOUT, verify=VERIFY_SSL
            )
            if not resp.ok:
                return cls.FALLBACK_Q36
            raw_data = resp.json().get("data", "")
            mid = json.loads(raw_data) if isinstance(raw_data, str) else raw_data
            if isinstance(mid, dict):
                q36 = (mid.get("data") or {}).get("q36") or mid.get("q36") or ""
                if q36:
                    return str(q36)
        except Exception:
            pass
        return cls.FALLBACK_Q36


# =============================================================================
# 3. 第三方直链解析与体积探测
# =============================================================================

class ThirdPartyResolver:
    NETEASE_LEVELS = ["jymaster", "hires", "lossless", "exhigh", "standard"]
    QQ_QUALITIES = [14, 13, 12, 11, 10, 9]
    KUGOU_BRS = ["2000", "999000"]

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._wy_no_flac = False

    @staticmethod
    def remote_len(session: "requests.Session", url: str) -> int:
        try:
            r = session.head(url, timeout=6, allow_redirects=True)
            cl = r.headers.get("content-length", "").strip()
            if cl.isdigit() and int(cl) > 0:
                return int(cl)
        except Exception:
            pass
        try:
            r2 = requests.head(
                url,
                headers={"User-Agent": UA_CHROME_148, "Range": "bytes=0-0"},
                timeout=6,
                allow_redirects=True,
                verify=VERIFY_SSL,
            )
            return total_from_range(r2.headers.get("content-range", ""))
        except Exception:
            return -1

    @staticmethod
    def _redirect_target(session: "requests.Session", api: str) -> str:
        try:
            r = session.get(api, timeout=6, allow_redirects=False)
            loc = r.headers.get("Location", "") or r.headers.get("location", "")
            if loc.startswith("http") and loc != api:
                return loc
            if r.text.strip().startswith("{"):
                link = str(r.json().get("url", ""))
                if link.startswith("http") and link != api:
                    return link
        except Exception:
            pass
        return ""

    def _payload(self, session: "requests.Session", link: str, size: int) -> Optional[Tuple[str, str, int]]:
        if not link.startswith("http"):
            return None
        if size <= 0:
            size = self.remote_len(session, link)
        return (link, ext_from_url(link), max(0, size))

    def netease_url(self, session: "requests.Session", song_id: str) -> Optional[Tuple[str, str, int]]:
        with self._lock:
            skip_ql = self._wy_no_flac
        if not skip_ql:
            for level in self.NETEASE_LEVELS:
                api = (
                    f"https://music.qinglvai.top/api/index.php"
                    f"?route=/music/url&id={song_id}&level={level}&use=play&source=netease"
                )
                try:
                    r = session.get(api, timeout=6)
                    if not r.ok:
                        continue
                    root = r.json()
                    code = int(root.get("code", -1))
                    if code == 42903:
                        with self._lock:
                            self._wy_no_flac = True
                        break
                    if code == 0:
                        song = (root.get("data") or {}).get("song") or {}
                        link = str(song.get("url", ""))
                        size = int(song.get("size", 0) or 0)
                        if link.startswith("http"):
                            return self._payload(session, link, size)
                except Exception:
                    continue
        api = f"https://musicapi.haitangw.net/music/wy.php?id={song_id}&level=jymaster&type=json"
        try:
            r = session.get(api, timeout=6)
            if r.ok:
                link = str((r.json().get("data") or {}).get("url", ""))
                if link.startswith("http"):
                    return self._payload(session, link, 0)
        except Exception:
            pass
        return None

    def qq_url(self, session: "requests.Session", mid: str) -> Optional[Tuple[str, str, int]]:
        for q in self.QQ_QUALITIES:
            api = f"https://api.vkeys.cn/music/tencent/song/link?mid={mid}&quality={q}"
            try:
                r = session.get(api, timeout=6)
                if r.ok:
                    link = str((r.json().get("data") or {}).get("url", ""))
                    if link.startswith("http"):
                        return self._payload(session, link, 0)
            except Exception:
                continue
        api = f"https://api.baka.plus/meting/?server=tencent&type=url&id={mid}&br=999000"
        link = self._redirect_target(session, api)
        return self._payload(session, link, 0) if link else None

    def kugou_url(self, session: "requests.Session", file_hash: str) -> Optional[Tuple[str, str, int]]:
        for br in self.KUGOU_BRS:
            api = f"https://api.baka.plus/meting/?server=kugou&type=url&id={file_hash}&br={br}"
            link = self._redirect_target(session, api)
            if link:
                return self._payload(session, link, 0)
        return None

    def resolve(self, session: "requests.Session", src: str, song_id: str) -> Optional[Tuple[str, str, int]]:
        if src == "netease":
            return self.netease_url(session, song_id)
        if src == "qq":
            return self.qq_url(session, song_id)
        if src == "kugou":
            return self.kugou_url(session, song_id)
        return None


# =============================================================================
# 4. 五大音源实现
# =============================================================================

class KuwoProvider:
    SEARCH_BASE = "http://www.kuwo.cn/search/searchMusicBykeyWord"

    @staticmethod
    def headers() -> Dict[str, str]:
        return {"User-Agent": UA_CHROME_148}

    @staticmethod
    def _parse_cell_size(raw: str) -> int:
        s = raw.strip().lower()
        for suffix, factor in (("kb", 1024.0), ("mb", 1048576.0), ("gb", 1073741824.0), ("b", 1.0)):
            if s.endswith(suffix):
                num = s[: -len(suffix)].strip()
                if re.fullmatch(r"\d+(\.\d+)?", num):
                    return int(float(num) * factor)
                return -1
        return -1

    @classmethod
    def _parse_minfo(cls, minfo: str) -> Tuple[str, str, int]:
        best_size, best_fmt, best_text = -1, "", ""
        for level in minfo.split(";"):
            kv = dict(part.split(":", 1) for part in level.split(",") if ":" in part)
            raw_size = kv.get("size", "").strip()
            sz = cls._parse_cell_size(raw_size)
            if sz > best_size:
                best_size = sz
                best_fmt = kv.get("format", "").strip().lower()
                low = raw_size.lower()
                best_text = f"{raw_size[:-2]} {raw_size[-2:].upper()}" if low.endswith(("kb", "mb", "gb")) else raw_size
        return best_fmt, best_text, max(0, best_size)

    @classmethod
    def search(cls, session: "requests.Session", keyword: str, limit: int = 10) -> List[SongRow]:
        params = {
            "vipver": "1", "client": "kt", "ft": "music", "cluster": "0",
            "strategy": "2012", "encoding": "utf8", "rformat": "json",
            "mobi": "1", "issubtitle": "1", "show_copyright_off": "1",
            "pn": "0", "rn": str(limit), "all": keyword,
        }
        r = session.get(cls.SEARCH_BASE, params=params, headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
        if not r.ok:
            return []
        out: List[SongRow] = []
        for item in (r.json().get("abslist") or []):
            try:
                sid = str(item.get("MUSICRID", "")).replace("MUSIC_", "")
                if not sid:
                    continue
                ext, size_text, size_bytes = cls._parse_minfo(str(item.get("MINFO", "")))
                out.append(SongRow(
                    id=sid,
                    name=str(item.get("SONGNAME", "")),
                    artist=str(item.get("ARTIST", "")),
                    album=str(item.get("ALBUM", "")),
                    duration=int(item.get("DURATION", 0) or 0),
                    ext=ext,
                    size_text=size_text,
                    bytes=size_bytes,
                    src="kuwo",
                ))
            except Exception:
                continue
        return out

    @staticmethod
    def _extract_url_from_mobi(body: str) -> str:
        for raw_line in body.splitlines():
            line = raw_line.strip()
            if line.startswith("url="):
                candidate = re.split(r"[$ ]", line[4:].strip(), maxsplit=1)[0].strip()
                if candidate.startswith("http"):
                    return candidate
        return ""

    @classmethod
    def official_url(cls, song_id: str, fmt: str = "flac") -> str:
        query = (
            f"user=0&corp=kuwo&source=kwplayer_ar_5.1.0.0_B_jiakong_vh.apk"
            f"&p2p=1&type=convert_url2&sig=0&format={fmt}&rid={song_id}"
        )
        url = "http://mobi.kuwo.cn/mobi.s?f=kuwo&q=" + urllib.parse.quote(KuwoDES.encrypt_query(query))
        try:
            r = requests.get(url, headers={"User-Agent": UA_OKHTTP}, timeout=DEFAULT_TIMEOUT, verify=VERIFY_SSL)
            if r.ok:
                return cls._extract_url_from_mobi(r.text)
        except Exception:
            pass
        return ""

    @classmethod
    def thirdparty_url(cls, session: "requests.Session", song_id: str) -> str:
        for api in (
            f"http://music.nxinxz.com/kw.php?id={song_id}&level=lossless&type=json",
            f"https://musicapi.haitangw.net/music/kw.php?id={song_id}&level=lossless&type=json",
        ):
            try:
                r = session.get(api, timeout=DEFAULT_TIMEOUT)
                if r.ok:
                    link = str((r.json().get("data") or {}).get("url", ""))
                    if link.startswith("http"):
                        return link
            except Exception:
                continue
        return ""

    @classmethod
    def get_direct_url(cls, session: "requests.Session", song_id: str) -> str:
        return cls.official_url(song_id, "flac") or cls.official_url(song_id, "mp3") or cls.thirdparty_url(session, song_id)


class NeteaseProvider:
    BASE = "https://music.163.com"
    SEARCH_URL = BASE + "/weapi/search/get?csrf_token="
    URL_API = BASE + "/weapi/song/enhance/player/url/v1?csrf_token="
    DETAIL_API = BASE + "/api/v3/song/detail"

    @staticmethod
    def headers() -> Dict[str, str]:
        return {
            "User-Agent": UA_CHROME_134,
            "Referer": "https://music.163.com/",
            "Content-Type": "application/x-www-form-urlencoded",
        }

    @classmethod
    def search(cls, session: "requests.Session", keyword: str, limit: int = 10) -> List[SongRow]:
        payload = json.dumps({"s": keyword, "type": "1", "limit": str(limit), "offset": "0"})
        r = session.post(cls.SEARCH_URL, data=NeteaseCrypto.weapi_body(payload), headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
        if not r.ok:
            return []
        rows: List[SongRow] = []
        ids: List[str] = []
        for s in ((r.json().get("result") or {}).get("songs") or []):
            sid = str(s.get("id", ""))
            if not sid:
                continue
            artists = s.get("artists") or s.get("ar") or []
            artist_str = "/".join(str(a.get("name", "")) for a in artists if isinstance(a, dict))
            album = s.get("album") or s.get("al") or {}
            rows.append(SongRow(
                id=sid,
                name=str(s.get("name", "")),
                artist=artist_str,
                album=str(album.get("name", "")),
                duration=int(s.get("duration") or s.get("dt") or 0) // 1000,
                src="netease",
            ))
            ids.append(sid)

        if ids:
            try:
                c_param = json.dumps([{"id": int(i)} for i in ids], separators=(",", ":"))
                dr = session.get(cls.DETAIL_API, params={"c": c_param}, headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
                if dr.ok:
                    cov_map = {
                        str(item.get("id", "")): str((item.get("al") or item.get("album") or {}).get("picUrl", "")).split("?", 1)[0] + "?param=500y500"
                        for item in (dr.json().get("songs") or [])
                        if (item.get("al") or item.get("album") or {}).get("picUrl")
                    }
                    for row in rows:
                        row.cover_url = cov_map.get(row.id, "")
            except Exception:
                pass
            try:
                u_payload = json.dumps({"ids": "[" + ",".join(ids) + "]", "level": "exhigh", "encodeType": "mp3"})
                ur = session.post(cls.URL_API, data=NeteaseCrypto.weapi_body(u_payload), headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
                if ur.ok:
                    sz_map = {
                        str(d.get("id", "")): int(d.get("size", 0) or 0)
                        for d in (ur.json().get("data") or [])
                        if d.get("url")
                    }
                    for row in rows:
                        sz = sz_map.get(row.id, 0)
                        if sz > 0:
                            row.ext, row.bytes, row.size_text = "mp3", sz, fmt_size(sz)
            except Exception:
                pass
        return rows

    @classmethod
    def get_direct_url(cls, session: "requests.Session", song_id: str) -> str:
        payload = json.dumps({"ids": f"[{song_id}]", "level": "exhigh", "encodeType": "mp3"})
        r = session.post(cls.URL_API, data=NeteaseCrypto.weapi_body(payload), headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
        if not r.ok:
            return ""
        for d in (r.json().get("data") or []):
            if str(d.get("id", "")) == str(song_id):
                return str(d.get("url") or "")
        return ""


class KugouProvider:
    SEARCH_API = "https://mobilecdn.kugou.com/api/v3/search/song"
    WEB_SEARCH_API = "https://songsearch.kugou.com/song_search_v2"
    CDN_API = "https://trackercdn.kugou.com/i/v2/"

    @staticmethod
    def headers() -> Dict[str, str]:
        return {"User-Agent": UA_CHROME_134}

    @staticmethod
    def _tier_ok(item: dict, h: str, sz: int) -> bool:
        if not h or sz <= 0:
            return False
        for k in ("pay_type", "pay_type_320", "pay_type_sq", "price", "price_320", "price_sq", "privilege", "320privilege", "sqprivilege"):
            if int(item.get(k, 0) or 0) != 0:
                return False
        return True

    @classmethod
    def search(cls, session: "requests.Session", keyword: str, limit: int = 10) -> List[SongRow]:
        r = session.get(
            cls.SEARCH_API,
            params={"format": "json", "keyword": keyword, "page": 1, "pagesize": limit, "showtype": 1},
            headers=cls.headers(),
            timeout=DEFAULT_TIMEOUT,
        )
        if not r.ok:
            return []
        rows: List[SongRow] = []
        for item in ((r.json().get("data") or {}).get("info") or []):
            chosen_hash, ext, sz = str(item.get("hash", "")), "", 0
            for hk, sk, fmt in (("sqhash", "sqfilesize", "flac"), ("320hash", "320filesize", "mp3"), ("hash", "filesize", "mp3")):
                h, s = str(item.get(hk, "")), int(item.get(sk, 0) or 0)
                if cls._tier_ok(item, h, s):
                    chosen_hash, ext, sz = h, fmt, s
                    break
            if not chosen_hash:
                continue
            rows.append(SongRow(
                id=chosen_hash,
                name=str(item.get("songname", "")),
                artist=str(item.get("singername", "")),
                album=str(item.get("album_name", "")),
                duration=int(item.get("duration", 0) or 0),
                ext=ext,
                size_text=fmt_size(sz),
                bytes=sz,
                src="kugou",
            ))
        try:
            wr = session.get(
                cls.WEB_SEARCH_API,
                params={"format": "json", "keyword": keyword, "platform": "WebFilter", "page": 1, "pagesize": limit},
                headers=cls.headers(),
                timeout=DEFAULT_TIMEOUT,
            )
            if wr.ok:
                res_map: Dict[str, Tuple[str, int]] = {}
                img_map: Dict[str, str] = {}
                for it in ((wr.json().get("data") or {}).get("lists") or []):
                    rh, rs = str(it.get("ResFileHash", "")), int(it.get("ResFileSize", 0) or 0)
                    img = str(it.get("Image") or it.get("AlbumImage") or "")
                    img = img.replace("{size}", "480") if "imge.kugou.com/stdmusic" in img else ""
                    for k in ("FileHash", "HQFileHash", "SQFileHash", "ResFileHash"):
                        hk = str(it.get(k, "")).upper()
                        if hk:
                            if rh and rs > 0 and k != "ResFileHash":
                                res_map[hk] = (rh, rs)
                            if img:
                                img_map[hk] = img
                for row in rows:
                    hk = row.id.upper()
                    if row.ext and hk in res_map and res_map[hk][1] > row.bytes:
                        row.id, row.bytes = res_map[hk]
                        row.ext, row.size_text, row.url = "flac", fmt_size(row.bytes), ""
                    if hk in img_map:
                        row.cover_url = img_map[hk]
        except Exception:
            pass
        return rows

    @staticmethod
    def cdn_key(file_hash: str) -> str:
        return hashlib.md5((file_hash + "kgcloudv2").encode("utf-8")).hexdigest()

    @classmethod
    def get_direct_url(cls, session: "requests.Session", file_hash: str) -> str:
        params = {
            "cdnBackup": "1", "behavior": "download", "pid": "1",
            "cmd": "21", "appid": "1001", "hash": file_hash, "key": cls.cdn_key(file_hash),
        }
        r = session.get(cls.CDN_API, params=params, headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
        if not r.ok:
            return ""
        data = r.json()
        if int(data.get("status", 0)) != 1:
            return ""
        urls = data.get("mp3Url") or []
        if isinstance(urls, list):
            for u in urls:
                if isinstance(u, str) and u.startswith("http"):
                    return u
        elif isinstance(urls, str) and urls.startswith("http"):
            return urls
        return ""


class QQProvider:
    API = "https://u.y.qq.com/cgi-bin/musicu.fcg"
    TIERS = [
        ("F000", "flac", "size_flac"),
        ("A000", "ape", "size_ape"),
        ("M800", "mp3", "size_320mp3"),
        ("O600", "ogg", "size_192ogg"),
        ("M500", "mp3", "size_128mp3"),
    ]
    _q36_local = threading.local()

    @staticmethod
    def headers() -> Dict[str, str]:
        return {
            "User-Agent": UA_CHROME_134,
            "Referer": "https://y.qq.com/",
            "Origin": "https://y.qq.com",
            "Content-Type": "application/json",
        }

    @classmethod
    def _q36(cls) -> str:
        val = getattr(cls._q36_local, "val", "")
        if not val:
            val = QQCrypto.register_qimei()
            cls._q36_local.val = val
        return val

    @classmethod
    def _comm(cls, ct: str) -> dict:
        return {
            "ct": ct, "cv": 13020508, "v": 13020508, "QIMEI36": cls._q36(),
            "tmeAppID": "qqmusic", "format": "json", "inCharset": "-utf-8",
            "outCharset": "-utf-8", "uid": "3931641530",
        }

    @staticmethod
    def parse_id(song_id: str) -> Tuple[str, str]:
        if "#" in song_id:
            mid, prefix = song_id.split("#", 1)
            return mid, prefix or "M500"
        return song_id, "M500"

    @classmethod
    def search(cls, session: "requests.Session", keyword: str, limit: int = 10) -> List[SongRow]:
        body = {
            "comm": cls._comm("11"),
            "req": {
                "method": "DoSearchForQQMusicMobile",
                "module": "music.search.SearchCgiService",
                "param": {
                    "searchid": str(random.randint(1000000000, 9999999999)) + str(int(time.time())),
                    "query": keyword, "search_type": 0, "num_per_page": limit,
                    "page_num": 1, "highlight": 1, "grp": 1,
                },
            },
        }
        items = []
        for delay in (0.0, 0.3, 0.6, 1.2):
            if delay:
                time.sleep(delay)
            try:
                r = session.post(cls.API, json=body, headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
                if r.ok:
                    items = (((r.json().get("req") or {}).get("data") or {}).get("body") or {}).get("item_song") or []
                    if items:
                        break
            except Exception:
                continue

        rows: List[SongRow] = []
        for s in items:
            mid = str(s.get("mid", ""))
            if not mid:
                continue
            pay_down = int(((s.get("pay") or {}).get("pay_down", 0)) or 0)
            finfo = s.get("file") or {}
            prefix, ext, sz = "M500", "", 0
            if pay_down == 0:
                for p, e, sk in cls.TIERS:
                    cand = int(finfo.get(sk, 0) or 0)
                    if cand > 0:
                        prefix, ext, sz = p, e, cand
                        break
            artist = "/".join(str(x.get("name", "")) for x in (s.get("singer") or []) if isinstance(x, dict))
            album = s.get("album") or {}
            albummid = str(album.get("mid") or album.get("albummid") or s.get("albummid") or "")
            cover = f"https://y.gtimg.cn/music/photo_new/T002R500x500M000{albummid}.jpg" if albummid else ""
            rows.append(SongRow(
                id=f"{mid}#{prefix}",
                name=str(s.get("name", "")),
                artist=artist,
                album=str(album.get("name", "")),
                duration=int(s.get("interval", 0) or 0),
                ext=ext,
                size_text=fmt_size(sz),
                bytes=sz,
                src="qq",
                cover_url=cover,
            ))
        return rows

    @classmethod
    def _vkey(cls, session: "requests.Session", mid: str, prefix: str, ext: str) -> str:
        body = {
            "comm": cls._comm("19"),
            "req_0": {
                "module": "music.vkey.GetVkey",
                "method": "UrlGetVkey",
                "param": {
                    "guid": "1000000000", "songmid": [mid], "songtype": [0],
                    "uin": "0", "loginflag": 1, "platform": "20",
                    "filename": [f"{prefix}{mid}.{ext}"],
                },
            },
        }
        try:
            r = session.post(cls.API, json=body, headers=cls.headers(), timeout=DEFAULT_TIMEOUT)
            if not r.ok:
                return ""
            data = (r.json().get("req_0") or {}).get("data") or {}
            sip = (data.get("sip") or [""])[0]
            purl = ((data.get("midurlinfo") or [{}])[0]).get("purl", "")
            return f"{sip}{purl}" if sip and purl else ""
        except Exception:
            return ""

    @classmethod
    def get_direct_url(cls, session: "requests.Session", song_id: str) -> str:
        mid, req_prefix = cls.parse_id(song_id)
        ext_map = {p: e for p, e, _ in cls.TIERS}
        seen = set()
        for p, e in ((req_prefix, ext_map.get(req_prefix, "mp3")), ("M800", "mp3"), ("M500", "mp3")):
            if p in seen:
                continue
            seen.add(p)
            link = cls._vkey(session, mid, p, e)
            if link:
                return link
        return ""


class YinyuekuProvider:
    API = "http://yinyueku.cn/api.php"

    @staticmethod
    def headers() -> Dict[str, str]:
        return {"User-Agent": UA_CHROME_134, "Content-Type": "application/x-www-form-urlencoded"}

    @staticmethod
    def make_id(usrc: str, sid: str, sign: str, lyric_id: str, pic_id: str = "") -> str:
        parts = [usrc, sid, sign, lyric_id]
        if pic_id:
            parts.append(pic_id)
        return "#".join(parts)

    @staticmethod
    def parse_id(song_id: str) -> List[str]:
        parts = song_id.split("#")
        while len(parts) < 5:
            parts.append("")
        return parts[:5]

    @classmethod
    def search(cls, session: "requests.Session", keyword: str, limit: int = 10) -> List[SongRow]:
        r = session.post(
            cls.API,
            data={"types": "search", "count": str(limit), "pages": "1", "name": keyword},
            headers=cls.headers(),
            timeout=DEFAULT_TIMEOUT,
        )
        if not r.ok or not isinstance(r.json(), list):
            return []
        rows: List[SongRow] = []
        for it in r.json():
            if not isinstance(it, dict):
                continue
            artists = it.get("artist") or []
            artist = "/".join(str(a) for a in artists) if isinstance(artists, list) else str(artists)
            rows.append(SongRow(
                id=cls.make_id(
                    str(it.get("source", "")), str(it.get("id", "")),
                    str(it.get("sign", "")), str(it.get("lyric_id", "")), str(it.get("pic_id", "")),
                ),
                name=str(it.get("name", "")),
                artist=artist,
                album=str(it.get("album", "")),
                src="yinyueku",
            ))
        return rows

    @classmethod
    def get_direct_url(cls, session: "requests.Session", song_id: str) -> str:
        usrc, sid, sign, _, _ = cls.parse_id(song_id)
        r = session.post(
            cls.API,
            data={"types": "url", "id": sid, "source": usrc, "sign": sign},
            headers=cls.headers(),
            timeout=DEFAULT_TIMEOUT,
        )
        if not r.ok:
            return ""
        text = r.text.strip()
        if text.startswith("http"):
            return text
        try:
            link = str(r.json().get("url", ""))
            return link if link.startswith("http") else ""
        except Exception:
            return ""


# =============================================================================
# 5. 歌词抓取与解码
# =============================================================================

class NeteaseLyric:
    URL = "https://music.163.com/weapi/song/lyric?csrf_token="
    _TAG_RE = re.compile(r"^\s*(\[[0-9:.]{4,}\])(.*)$")

    @classmethod
    def merge_translation(cls, lrc: str, tlyric: str) -> str:
        if not tlyric:
            return lrc
        trans: Dict[str, str] = {}
        for ln in tlyric.splitlines():
            m = cls._TAG_RE.match(ln)
            if m and m.group(2):
                trans[m.group(1)] = m.group(2)
        if not trans:
            return lrc
        out: List[str] = []
        for ln in lrc.splitlines():
            if not ln:
                continue
            out.append(ln)
            m = cls._TAG_RE.match(ln)
            if m and m.group(1) in trans:
                out.append(m.group(1) + trans[m.group(1)])
        return "\r\n".join(out) + ("\r\n" if out else "")

    @classmethod
    def compose_lrc(cls, lrc: str, tlyric: str, mode: str = "both") -> str:
        if not lrc:
            return ""
        if mode == "orig" or not tlyric:
            return "\r\n".join(ln for ln in lrc.splitlines() if ln) + "\r\n"
        if mode == "trans":
            return "\r\n".join(ln for ln in tlyric.splitlines() if ln) + "\r\n"
        return cls.merge_translation(lrc, tlyric)

    @classmethod
    def fetch(cls, song_id: str, mode: str = "both") -> str:
        payload = json.dumps({"id": str(song_id), "lv": "-1", "kv": "-1", "tv": "-1", "csrf_token": ""})
        try:
            r = requests.post(
                cls.URL, data=NeteaseCrypto.weapi_body(payload),
                headers=NeteaseProvider.headers(), timeout=DEFAULT_TIMEOUT, verify=VERIFY_SSL,
            )
            if not r.ok or int(r.json().get("code", -1)) != 200:
                return ""
            root = r.json()
            lrc = str((root.get("lrc") or {}).get("lyric", "")).replace("\r\n", "\n")
            tly = str((root.get("tlyric") or {}).get("lyric", "")).replace("\r\n", "\n")
            return (BOM + cls.compose_lrc(lrc, tly, mode)) if lrc else ""
        except Exception:
            return ""


class KuwoLyric:
    KEY = b"yeelion"
    URL = "http://newlyric.kuwo.cn/newlyric.lrc?"

    @classmethod
    def _xor(cls, data: bytes) -> bytes:
        klen = len(cls.KEY)
        return bytes(b ^ cls.KEY[i % klen] for i, b in enumerate(data))

    @classmethod
    def encrypt_params(cls, song_id: str, lrcx: bool = False) -> str:
        raw = f"user=12345,web,web,web&requester=localhost&req=1&rid=MUSIC_{song_id}"
        if lrcx:
            raw += "&lrcx=1"
        return base64.b64encode(cls._xor(raw.encode("utf-8"))).decode("ascii").replace("+", "%2B")

    @classmethod
    def _decode_body(cls, raw: bytes, lrcx: bool = False) -> str:
        if not raw.startswith(b"tp=content"):
            return ""
        sep = b"\r\n\r\n" if b"\r\n\r\n" in raw else b"\n\n"
        if sep not in raw:
            return ""
        body = raw.split(sep, 1)[1]
        if len(body) < 2 or (body[0] & 0x0F) != 8:
            return ""
        try:
            inflated = zlib.decompress(body)
        except zlib.error:
            inflated = zlib.decompress(body[2:], -zlib.MAX_WBITS)
        if lrcx:
            inner = cls._xor(base64.b64decode(inflated)).decode("gb18030", errors="ignore")
            return inner if ("[0" in inner and "<" in inner) else ""
        return inflated.decode("gb18030", errors="ignore")

    @classmethod
    def fetch(cls, song_id: str, lrcx: bool = False) -> str:
        try:
            r = requests.get(
                cls.URL + cls.encrypt_params(song_id, lrcx=lrcx),
                headers={"User-Agent": UA_CHROME_148, "Referer": "http://www.kuwo.cn/"},
                timeout=15,
                verify=VERIFY_SSL,
            )
            if r.ok:
                return cls._decode_body(r.content, lrcx=lrcx)
        except Exception:
            pass
        return ""


class KugouLyric:
    KRCS_API = "https://krcs.kugou.com/search"
    LYRICS_API = "https://lyrics.kugou.com/download"

    @classmethod
    def fetch(cls, file_hash: str, name: str, artist: str, duration_sec: int) -> str:
        try:
            sr = requests.get(
                cls.KRCS_API,
                params={"ver": "1", "man": "yes", "client": "mobi", "keyword": f"{name} - {artist}", "duration": str(duration_sec), "hash": file_hash},
                headers={"User-Agent": UA_CHROME_134},
                timeout=DEFAULT_TIMEOUT,
                verify=VERIFY_SSL,
            )
            cands = (sr.json().get("candidates") or []) if sr.ok else []
            if not cands:
                return ""
            dr = requests.get(
                cls.LYRICS_API,
                params={"ver": "1", "client": "pc", "id": cands[0].get("id", ""), "accesskey": cands[0].get("accesskey", ""), "fmt": "lrc", "charset": "utf8"},
                headers={"User-Agent": UA_CHROME_134},
                timeout=DEFAULT_TIMEOUT,
                verify=VERIFY_SSL,
            )
            if not dr.ok or int(dr.json().get("status", 0)) != 200:
                return ""
            text = base64.b64decode(dr.json().get("content", "")).decode("utf-8", errors="ignore")
            return text if len(text) > 16 else ""
        except Exception:
            return ""


class QQLyric:
    URL = "https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"

    @classmethod
    def fetch(cls, song_id: str) -> str:
        mid, _ = QQProvider.parse_id(song_id)
        try:
            r = requests.get(
                cls.URL,
                params={"songmid": mid, "format": "json", "g_tk": "5381", "loginUin": "0", "hostUin": "0", "inCharset": "utf8", "outCharset": "utf-8", "notice": "0", "platform": "yqq", "needNewCode": "0"},
                headers={"User-Agent": UA_CHROME_134, "Referer": "https://y.qq.com/portal/player.html"},
                timeout=DEFAULT_TIMEOUT,
                verify=VERIFY_SSL,
            )
            if not r.ok or int(r.json().get("retcode", -1)) != 0:
                return ""
            text = base64.b64decode(r.json().get("lyric", "")).decode("utf-8", errors="ignore").replace("\r\n", "\n")
            return (text if text.startswith(BOM) else BOM + text) if text else ""
        except Exception:
            return ""


class YinyuekuLyric:
    @classmethod
    def fetch(cls, song_id: str) -> str:
        usrc, sid, sign, lyric_id, _ = YinyuekuProvider.parse_id(song_id)
        try:
            r = requests.post(
                YinyuekuProvider.API,
                data={"types": "lyric", "id": lyric_id or sid, "source": usrc, "song": sid, "sign": sign},
                headers=YinyuekuProvider.headers(),
                timeout=DEFAULT_TIMEOUT,
                verify=VERIFY_SSL,
            )
            if not r.ok:
                return ""
            root = r.json()
            lrc = str(root.get("lyric", "")).replace("\r\n", "\n")
            tly = str(root.get("tlyric", "")).replace("\r\n", "\n")
            return (BOM + NeteaseLyric.merge_translation(lrc, tly)) if lrc else ""
        except Exception:
            return ""


# =============================================================================
# 6. 核心引擎层
# =============================================================================

class LenoMusicEngine:
    SOURCES = ALL_SOURCES

    def __init__(self, name_order: str = "name_artist", lyric_mode: str = "both") -> None:
        self.name_order = name_order
        self.lyric_mode = lyric_mode
        self.resolver = ThirdPartyResolver()

    def name_base(self, name: str, artist: str) -> str:
        raw = f"{artist} - {name}" if self.name_order == "artist_name" else f"{name} - {artist}"
        return sanitize_filename(raw)

    def search_source(self, src: str, keyword: str, limit: int = 10) -> List[SongRow]:
        session = _make_session()
        try:
            if src == "kuwo":
                return KuwoProvider.search(session, keyword, limit)
            if src == "netease":
                return NeteaseProvider.search(session, keyword, limit)
            if src == "kugou":
                return KugouProvider.search(session, keyword, limit)
            if src == "qq":
                return QQProvider.search(session, keyword, limit)
            if src == "yinyueku":
                return YinyuekuProvider.search(session, keyword, limit)
            return []
        finally:
            session.close()

    def probe_rows_budget(self, rows: List[SongRow], budget_sec: float = 0.0) -> List[SongRow]:
        if not rows:
            return rows
        t0 = time.monotonic()
        session = _make_session(timeout=6)
        try:
            for row in rows:
                if budget_sec > 0 and (time.monotonic() - t0) > budget_sec:
                    break
                if row.has_size:
                    continue
                if row.src == "yinyueku":
                    link = YinyuekuProvider.get_direct_url(session, row.id)
                    if link:
                        row.url = link
                        row.ext = ext_from_url(link) or row.ext
                        sz = ThirdPartyResolver.remote_len(session, link)
                        if sz > 0:
                            row.bytes, row.size_text = sz, fmt_size(sz)
                elif row.src in ("netease", "qq", "kugou"):
                    qid = QQProvider.parse_id(row.id)[0] if row.src == "qq" else row.id
                    tp = self.resolver.resolve(session, row.src, qid)
                    if tp:
                        link, ext, sz = tp
                        row.url = link
                        if ext:
                            row.ext = ext
                        if sz > 0:
                            row.bytes, row.size_text = sz, fmt_size(sz)
        finally:
            session.close()
        return rows

    def search_all(
        self,
        keyword: str,
        sources: Sequence[str] = ALL_SOURCES,
        limit: int = 10,
        probe_budget_sec: float = 15.0,
        filter_trial: bool = True,
        preferred_format: str = "all",
        query_filter: str = "",
    ) -> List[SongRow]:
        rows: List[SongRow] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(sources))) as pool:
            futs = [pool.submit(self.search_source, s, keyword, limit) for s in sources]
            for f in concurrent.futures.as_completed(futs):
                try:
                    rows.extend(f.result())
                except Exception:
                    continue

        parts = slice_rows_round_robin(rows, PROBE_THREADS)
        if parts:
            with concurrent.futures.ThreadPoolExecutor(max_workers=len(parts)) as pool:
                futs = [pool.submit(self.probe_rows_budget, p, probe_budget_sec) for p in parts]
                concurrent.futures.wait(futs)

        if filter_trial:
            rows = [r for r in rows if r.has_size and not is_trial_clip(r)]
        if preferred_format and preferred_format.lower() != "all":
            pf = preferred_format.lower()
            rows = [r for r in rows if r.ext.lower() == pf]
        if query_filter:
            rows = [r for r in rows if r.match_filter(query_filter)]
        return rows

    def get_direct_url(self, session: "requests.Session", row: SongRow) -> str:
        if row.url:
            return row.url
        if row.src == "netease":
            return NeteaseProvider.get_direct_url(session, row.id)
        if row.src == "kugou":
            return KugouProvider.get_direct_url(session, row.id)
        if row.src == "qq":
            return QQProvider.get_direct_url(session, row.id)
        if row.src == "yinyueku":
            return YinyuekuProvider.get_direct_url(session, row.id)
        return KuwoProvider.get_direct_url(session, row.id)

    def fetch_lyric(self, row: SongRow) -> str:
        if row.src == "kugou":
            return KugouLyric.fetch(row.id, row.name, row.artist, row.duration)
        if row.src == "netease":
            return NeteaseLyric.fetch(row.id, mode=self.lyric_mode)
        if row.src == "qq":
            return QQLyric.fetch(row.id)
        if row.src == "yinyueku":
            return YinyuekuLyric.fetch(row.id)
        return KuwoLyric.fetch(row.id, lrcx=False)

    @staticmethod
    def download_range_resumable(
        session: "requests.Session",
        link: str,
        out_path: str,
        job_idx: int = 0,
        cancel_event: Optional[threading.Event] = None,
        on_progress: ProgressCallback = None,
    ) -> int:
        got = os.path.getsize(out_path) if os.path.exists(out_path) else 0
        total = -1
        retries = 0

        while True:
            if cancel_event and cancel_event.is_set():
                return -2
            end = got + CHUNK_SIZE - 1
            try:
                r = session.get(link, headers={"Range": f"bytes={got}-{end}"}, timeout=30)
            except Exception:
                retries += 1
                if retries > MAX_RETRY:
                    return -1
                continue

            if r.status_code == 200:
                with open(out_path, "wb") as f:
                    f.write(r.content)
                n = os.path.getsize(out_path)
                if on_progress:
                    on_progress("progress", job_idx, n, n, out_path)
                return n

            if r.status_code == 416:
                if got > 0:
                    return got
                retries += 1
                if retries > 1:
                    return -1
                continue

            if r.status_code != 206:
                retries += 1
                if retries > MAX_RETRY:
                    return -1
                continue

            raw = r.content
            blen = len(raw)
            if blen == 0:
                return got if got > 0 else -1

            mode = "wb" if got == 0 else "ab"
            with open(out_path, mode) as f:
                f.write(raw)
            got = os.path.getsize(out_path)

            t = total_from_range(r.headers.get("content-range", ""))
            if t > 0:
                total = t
            if on_progress:
                on_progress("progress", job_idx, got, total, out_path)
            retries = 0

            if total > 0:
                if got >= total:
                    return got
                if blen < CHUNK_SIZE:
                    retries += 1
                    if retries > MAX_RETRY:
                        return -1
                    continue
            elif blen < CHUNK_SIZE:
                return got

    def download_job(
        self,
        row: SongRow,
        out_dir: str,
        job_idx: int = 0,
        want_lyric: bool = True,
        lyric_only: bool = False,
        cancel_event: Optional[threading.Event] = None,
        on_progress: ProgressCallback = None,
    ) -> Tuple[str, str]:
        os.makedirs(out_dir, exist_ok=True)
        base = self.name_base(row.name, row.artist)
        lrc_path = os.path.join(out_dir, f"{base}.lrc")

        if lyric_only:
            text = self.fetch_lyric(row)
            if text:
                with open(lrc_path, "w", encoding="utf-8", newline="") as f:
                    f.write(text)
                if on_progress:
                    on_progress("lyric", job_idx, len(text.encode("utf-8")), 0, lrc_path)
                return ("done", lrc_path)
            return ("fail", "")

        session = _make_session(timeout=30)
        try:
            if on_progress:
                on_progress("resolve", job_idx, 0, 0, "")
            link = self.get_direct_url(session, row)
            if not link:
                return ("fail", "")
            real_ext = ext_from_url(link) or row.ext or "flac"
            final_path = os.path.join(out_dir, f"{base}.{real_ext}")
            temp_path = os.path.join(out_dir, f"@{base}.{real_ext}")
            target = final_path if (not os.path.exists(temp_path) and os.path.exists(final_path)) else temp_path

            if on_progress:
                on_progress("start", job_idx, 0, row.bytes, target)
            got = self.download_range_resumable(
                session, link, target, job_idx=job_idx, cancel_event=cancel_event, on_progress=on_progress
            )
            if got == -2:
                return ("cancelled", target)
            if got <= 0:
                return ("fail", "")

            saved = target
            if target != final_path:
                try:
                    if os.path.exists(final_path):
                        os.remove(final_path)
                    os.replace(target, final_path)
                    saved = final_path
                except OSError:
                    saved = target
            return ("done", saved)
        finally:
            session.close()
            if want_lyric and not (cancel_event and cancel_event.is_set()):
                try:
                    lrc_text = self.fetch_lyric(row)
                    if lrc_text:
                        with open(lrc_path, "w", encoding="utf-8", newline="") as f:
                            f.write(lrc_text)
                        if on_progress:
                            on_progress("lyric", job_idx, len(lrc_text.encode("utf-8")), 0, lrc_path)
                except Exception:
                    pass


# =============================================================================
# 7. CLI 展示、编号解析与命令编排
# =============================================================================

def display_width(text: str) -> int:
    """计算终端显示宽度（中文/全角字符占 2 列）。"""
    w = 0
    for ch in text:
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def pad_cell(text: str, width: int) -> str:
    """按终端显示宽度截断并右补空格。"""
    s = text.replace("\n", " ").replace("\r", " ")
    cur = 0
    out: List[str] = []
    for ch in s:
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if cur + cw > width:
            if width >= 2 and out:
                out.pop()
                out.append("…")
            break
        out.append(ch)
        cur += cw
    rendered = "".join(out)
    rem = width - display_width(rendered)
    return rendered + (" " * max(0, rem))


def format_results_table(rows: Sequence[SongRow]) -> str:
    if not rows:
        return "（未找到匹配的可下载结果）"
    cols = [
        ("序号", 4),
        ("歌名", 26),
        ("歌手", 18),
        ("专辑", 18),
        ("时长", 6),
        ("格式", 5),
        ("大小", 10),
        ("来源", 6),
    ]
    header = "  ".join(pad_cell(title, width) for title, width in cols)
    sep = "-" * display_width(header)
    lines = [header, sep]
    for i, r in enumerate(rows, 1):
        vals = [
            str(i),
            r.name,
            r.artist,
            r.album,
            format_duration(r.duration),
            (r.ext or "-").lower(),
            r.size_text or "-",
            SOURCE_LABELS.get(r.src, r.src),
        ]
        lines.append("  ".join(pad_cell(v, w) for v, (_, w) in zip(vals, cols)))
    return "\n".join(lines)


def parse_sources(raw: str) -> Tuple[str, ...]:
    s = (raw or "all").strip().lower()
    if s == "all":
        return ALL_SOURCES
    chosen: List[str] = []
    for part in s.split(","):
        name = part.strip()
        if not name:
            continue
        if name not in ALL_SOURCES:
            raise ValueError(f"不支持的音源: {name!r}（可选: all 或 {', '.join(ALL_SOURCES)}）")
        if name not in chosen:
            chosen.append(name)
    if not chosen:
        raise ValueError("至少需要指定一个有效音源")
    return tuple(chosen)


def parse_selection(spec: str, max_index: int) -> List[int]:
    """
    将用户输入的编号表达式解析为 0-based 索引列表（去重并保持顺序）。
    支持: "1", "1,3,5", "2-4", "1, 3-5, 8", "all" / "*"。
    """
    s = spec.strip().lower()
    if not s or s in ("q", "quit", "exit"):
        return []
    if s in ("all", "*"):
        return list(range(max_index))
    result: List[int] = []
    seen = set()
    for token in re.split(r"[,，\s]+", s):
        if not token:
            continue
        if "-" in token:
            parts = token.split("-", 1)
            if not (parts[0].isdigit() and parts[1].isdigit()):
                raise ValueError(f"无效的范围表达式: {token!r}")
            start, end = int(parts[0]), int(parts[1])
            if start > end:
                start, end = end, start
            rng = range(start, end + 1)
        elif token.isdigit():
            rng = range(int(token), int(token) + 1)
        else:
            raise ValueError(f"无效的编号: {token!r}")
        for idx in rng:
            if 1 <= idx <= max_index:
                z = idx - 1
                if z not in seen:
                    seen.add(z)
                    result.append(z)
            else:
                raise ValueError(f"编号超出范围 (1..{max_index}): {idx}")
    return result


class _ProgressPrinter:
    def __init__(self, jobs: Sequence[SongRow]) -> None:
        self._jobs = jobs
        self._lock = threading.Lock()
        self._last_pct: Dict[int, int] = {}

    def __call__(self, kind: str, idx: int, got: int, total: int, path: str) -> None:
        label = f"[{idx + 1}] {self._jobs[idx].name} - {self._jobs[idx].artist}"
        with self._lock:
            if kind == "resolve":
                print(f"{label}  正在解析直链...")
            elif kind == "start":
                print(f"{label}  开始 -> {os.path.basename(path)}")
            elif kind == "progress":
                if total > 0:
                    pct = min(100, int(got * 100 / total))
                    prev = self._last_pct.get(idx, -10)
                    if pct >= prev + 20 or pct == 100:
                        self._last_pct[idx] = pct
                        print(f"{label}  进度 {pct}% ({fmt_size(got)} / {fmt_size(total)})")
                else:
                    prev = self._last_pct.get(idx, 0)
                    if got - prev >= 2 * CHUNK_SIZE:
                        self._last_pct[idx] = got
                        print(f"{label}  已下载 {fmt_size(got)}")
            elif kind == "lyric":
                print(f"{label}  歌词已保存 -> {os.path.basename(path)}")


def _add_search_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("keyword", nargs="+", help="搜索关键词（多个词会用空格拼接）")
    p.add_argument(
        "--source", "--sources",
        dest="source",
        default="all",
        help=f"音源列表，逗号分隔或 all（默认 all；可选: {', '.join(ALL_SOURCES)}）",
    )
    p.add_argument("-l", "--limit", type=int, default=10, help="每个音源拉取条数（默认 10）")
    p.add_argument("--probe-budget", type=float, default=15.0, help="阶段 B 直链/体积探测预算秒数（默认 15）")
    p.add_argument("--format", dest="preferred_format", default="all", choices=("all", "flac", "mp3", "m4a", "ogg", "wav", "ape"), help="按扩展名筛选结果（默认 all）")
    p.add_argument("--filter", dest="query_filter", default="", help="二次筛选，如 '歌手:周杰伦' 或 '专辑:叶惠美'")
    p.add_argument("--no-filter", action="store_true", help="不过滤无体积或疑似试听片段的行")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help=f"HTTP 超时秒数（默认 {DEFAULT_TIMEOUT}）")
    p.add_argument("--verify-ssl", action="store_true", default=VERIFY_SSL, help="开启 TLS/SSL 证书校验（默认关闭以对齐原仓库）")


def _add_download_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("-o", "--out", dest="out", default="./downloads", help="下载输出目录（默认 ./downloads）")
    p.add_argument("-w", "--workers", type=int, default=DL_DEFAULT_WORKERS, help=f"并行下载线程数（默认 {DL_DEFAULT_WORKERS}）")
    p.add_argument("-n", "--top", type=int, default=0, help="非交互模式：直接下载前 N 首")
    p.add_argument("--pick", default="", help="非交互模式：按编号下载（例如 '1,3-5' 或 'all'）")
    p.add_argument("--no-lyric", action="store_true", help="不下载歌词")
    p.add_argument("--lyric-only", action="store_true", help="仅下载歌词（跳过音频）")
    p.add_argument("--lyric-mode", choices=("both", "orig", "trans"), default="both", help="歌词模式：both(双语)/orig(原文)/trans(译文)")
    p.add_argument("--name-order", choices=("name_artist", "artist_name"), default="name_artist", help="文件名顺序（默认 name_artist）")


def build_parser() -> argparse.ArgumentParser:
    epilog = """示例:
  python3 lenomusic_cli.py search "周杰伦 晴天"
  python3 lenomusic_cli.py search "晴天" --source kuwo,kugou --format flac
  python3 lenomusic_cli.py download "周杰伦 晴天" -o ./downloads
  python3 lenomusic_cli.py download "晴天" -n 3 -w 4 --name-order artist_name
  python3 lenomusic_cli.py download "晴天" --pick 1,3-5 --lyric-only
  python3 lenomusic_cli.py -s "晴天"   # 兼容简写：仅搜索
"""
    parser = argparse.ArgumentParser(
        prog="lenomusic_cli.py",
        description=f"LenoMusic 独立 CLI 搜索与下载工具 (v{VERSION})",
        epilog=epilog,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {VERSION}")
    sub = parser.add_subparsers(dest="command")

    p_search = sub.add_parser("search", help="搜索歌曲并打印结果表格")
    _add_search_args(p_search)
    p_search.add_argument("--json", action="store_true", help="以 JSON 格式输出搜索结果")

    p_dl = sub.add_parser("download", help="搜索并选择下载（支持交互输入或 -n/--pick）")
    _add_search_args(p_dl)
    _add_download_args(p_dl)
    p_dl.add_argument("-s", "--search-only", action="store_true", help="仅搜索不下载")

    return parser


def _normalize_argv(argv: Sequence[str]) -> List[str]:
    """若省略子命令且不是全局 -h/--help/--version，则默认路由到 download 子命令。"""
    if not argv:
        return ["--help"]
    first = argv[0]
    if first in ("search", "download", "-h", "--help", "--version"):
        return list(argv)
    return ["download", *argv]


def run_downloads(
    engine: LenoMusicEngine,
    selected: Sequence[SongRow],
    out_dir: str,
    workers: int,
    want_lyric: bool,
    lyric_only: bool,
) -> Tuple[int, int, int]:
    cancel_event = threading.Event()
    printer = _ProgressPrinter(selected)
    ok = fail = cancelled = 0
    max_w = max(1, min(workers, len(selected)))

    def _task(idx: int, row: SongRow) -> Tuple[str, str]:
        return engine.download_job(
            row=row,
            out_dir=out_dir,
            job_idx=idx,
            want_lyric=want_lyric,
            lyric_only=lyric_only,
            cancel_event=cancel_event,
            on_progress=printer,
        )

    try:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_w) as pool:
            futs = {pool.submit(_task, i, r): (i, r) for i, r in enumerate(selected)}
            for fut in concurrent.futures.as_completed(futs):
                i, r = futs[fut]
                try:
                    status, path = fut.result()
                except Exception as exc:
                    print(f"[{i + 1}] {r.name} - {r.artist}  失败: {exc}")
                    fail += 1
                    continue
                if status == "done":
                    ok += 1
                    print(f"[{i + 1}] {r.name} - {r.artist}  完成 -> {path}")
                elif status == "cancelled":
                    cancelled += 1
                    print(f"[{i + 1}] {r.name} - {r.artist}  已取消（断点保留于 {path}）")
                else:
                    fail += 1
                    print(f"[{i + 1}] {r.name} - {r.artist}  失败")
    except KeyboardInterrupt:
        print("\n收到 Ctrl+C，正在通知工作线程优雅停止（已下载分片会保留 `@` 临时文件以便续传）...")
        cancel_event.set()
        cancelled = max(cancelled, len(selected) - ok - fail)
    return ok, fail, cancelled


def main(argv: Optional[Sequence[str]] = None) -> int:
    global DEFAULT_TIMEOUT, VERIFY_SSL

    parser = build_parser()
    norm_argv = _normalize_argv(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(norm_argv)

    DEFAULT_TIMEOUT = max(1, int(args.timeout))
    VERIFY_SSL = bool(args.verify_ssl)

    try:
        sources = parse_sources(args.source)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2

    keyword = " ".join(args.keyword).strip()
    if not keyword:
        print("参数错误: 关键词不能为空", file=sys.stderr)
        return 2

    try:
        _require_requests()
    except RuntimeError as exc:
        print(f"依赖错误: {exc}", file=sys.stderr)
        return 1

    name_order = getattr(args, "name_order", "name_artist")
    lyric_mode = getattr(args, "lyric_mode", "both")
    engine = LenoMusicEngine(name_order=name_order, lyric_mode=lyric_mode)

    print(f"正在搜索: {keyword!r}  音源: {', '.join(sources)} ...")
    try:
        rows = engine.search_all(
            keyword=keyword,
            sources=sources,
            limit=max(1, args.limit),
            probe_budget_sec=max(0.0, args.probe_budget),
            filter_trial=not args.no_filter,
            preferred_format=args.preferred_format,
            query_filter=args.query_filter,
        )
    except KeyboardInterrupt:
        print("\n搜索已中断。")
        return 130
    except Exception as exc:
        print(f"搜索失败: {exc}", file=sys.stderr)
        return 1

    if args.command == "search" and getattr(args, "json", False):
        print(json.dumps([dataclasses.asdict(r) for r in rows], ensure_ascii=False, indent=2))
        return 0

    print()
    print(format_results_table(rows))
    print(f"\n共 {len(rows)} 条结果。")

    if args.command == "search" or getattr(args, "search_only", False) or not rows:
        return 0

    # 选择下载编号
    indices: List[int]
    if args.pick:
        try:
            indices = parse_selection(args.pick, len(rows))
        except ValueError as exc:
            print(f"参数错误: {exc}", file=sys.stderr)
            return 2
    elif args.top > 0:
        indices = list(range(min(args.top, len(rows))))
    else:
        try:
            raw = input("\n请输入要下载的编号（如 1,3-5 / all / 回车退出）: ")
            indices = parse_selection(raw, len(rows))
        except (EOFError, KeyboardInterrupt):
            print("\n已取消。")
            return 130
        except ValueError as exc:
            print(f"输入无效: {exc}", file=sys.stderr)
            return 2

    if not indices:
        print("未选择任何曲目，已退出。")
        return 0

    selected = [rows[i] for i in indices]
    want_lyric = (not args.no_lyric) or args.lyric_only
    print(f"\n开始下载 {len(selected)} 首 -> {os.path.abspath(args.out)} (workers={max(1, args.workers)})")
    ok, fail, cancelled = run_downloads(
        engine=engine,
        selected=selected,
        out_dir=args.out,
        workers=args.workers,
        want_lyric=want_lyric,
        lyric_only=args.lyric_only,
    )
    print(f"\n任务结束: 成功 {ok}，失败 {fail}，取消 {cancelled}。")
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())