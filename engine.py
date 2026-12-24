"""DupMusic engine: อ่านไฟล์เพลง หาไฟล์ซ้ำ และย้ายไฟล์ลงถังรีไซเคิล (ไม่มีส่วนหน้าจอ)"""
import ctypes
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import unicodedata
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from ctypes import wintypes
from dataclasses import dataclass, field

import numpy as np

AUDIO_EXT = {".mp3", ".m4a", ".aac", ".flac", ".wav", ".wma", ".ogg", ".oga", ".opus",
             ".aif", ".aiff", ".ape", ".wv", ".alac", ".mka", ".dsf", ".dff", ".tta"}
LOSSLESS = {"flac", "alac", "ape", "wavpack", "tta", "wmalossless", "mlp", "truehd"}

RATE, FRAME, HOP = 5512, 2048, 512
MAX_SECONDS = 20 * 60        # ไฟล์ยาวกว่านี้เทียบเสียงแค่ 20 นาทีแรก
DURATION_TOL = 3.0           # วินาที
MAX_SHIFT = 32               # เฟรม (~3 วินาที)
MATCH_AVG = 0.25             # สัดส่วนบิตที่ต่างกันโดยเฉลี่ย (คนละเพลง ~0.5)
MATCH_WORST = 0.36           # ช่วง 10 วินาทีที่ต่างที่สุด
SEGMENT = 108                # เฟรมใน ~10 วินาที
CACHE_VERSION = 1

EXACT, AUDIO, NAME = "exact", "audio", "name"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class Cancelled(Exception):
    pass


@dataclass(eq=False)
class Track:
    path: str
    size: int
    mtime_ns: int
    duration: float = 0.0
    kbps: int = 0
    codec: str = ""
    sample_rate: int = 0
    title: str = ""
    artist: str = ""
    digest: str = ""
    bits: np.ndarray | None = None
    loud: np.ndarray | None = None
    reason: str = ""         # ทำไมถึงถือว่าซ้ำกับไฟล์แรกของกลุ่ม

    @property
    def lossless(self):
        return self.codec in LOSSLESS or self.codec.startswith(("pcm_", "dsd_"))

    @property
    def quality(self):
        """มากกว่า = ควรเก็บ: lossless ก่อน แล้วบิตเรต แล้ว sample rate, แท็กครบ, ไฟล์เก่ากว่า"""
        return (self.lossless, self.kbps, self.sample_rate,
                bool(self.title) + bool(self.artist), -self.mtime_ns, -len(self.path))


@dataclass
class ScanResult:
    groups: list = field(default_factory=list)      # แต่ละกลุ่มเรียงคุณภาพสูงไปต่ำ
    total: int = 0
    unreadable: list = field(default_factory=list)  # (path, เหตุผล)
    online_only: int = 0


def find_tool(name):
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)), name + ".exe")
    for p in (local, shutil.which(name), rf"C:\ffmpeg\bin\{name}.exe"):
        if p and os.path.isfile(p):
            return p
    raise FileNotFoundError(f"ไม่พบ {name}.exe")


# ---------- ค้นหาและอ่านไฟล์ ----------

def collect(folders, result, cancelled):
    tracks, seen = [], set()
    for folder in folders:
        for root, dirs, files in os.walk(folder):
            if cancelled():
                raise Cancelled
            dirs[:] = [d for d in dirs if d.lower() not in ("$recycle.bin", "system volume information")]
            for name in files:
                if os.path.splitext(name)[1].lower() not in AUDIO_EXT or name.startswith("._"):
                    continue
                path = os.path.abspath(os.path.join(root, name))
                try:
                    st = os.stat(path)
                except OSError as e:
                    result.unreadable.append((path, str(e)))
                    continue
                if getattr(st, "st_file_attributes", 0) & 0x441000:
                    result.online_only += 1   # อยู่บนคลาวด์ ไม่เปิดเพื่อไม่ให้ดาวน์โหลดเอง
                    continue
                # ไฟล์เดียวกันที่เจอสองทาง (โฟลเดอร์ซ้อนกัน/hard link) ไม่ใช่ไฟล์ซ้ำ
                key = (st.st_dev, st.st_ino) if st.st_ino else os.path.normcase(path)
                if key not in seen:
                    seen.add(key)
                    tracks.append(Track(path, st.st_size, st.st_mtime_ns))
    return tracks


def probe(t, ffprobe):
    out = subprocess.run(
        [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
         "-select_streams", "a:0", t.path],
        capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=60)
    info = json.loads(out.stdout or b"{}")
    if not info.get("streams"):
        raise ValueError("ไม่มีเสียงในไฟล์ หรือไฟล์เสีย")
    s, f = info["streams"][0], info.get("format", {})
    t.codec = s.get("codec_name", "")
    t.sample_rate = int(s.get("sample_rate") or 0)
    t.duration = float(s.get("duration") or f.get("duration") or 0)
    rate = float(s.get("bit_rate") or f.get("bit_rate") or 0)
    if not rate and t.duration:
        rate = t.size * 8 / t.duration
    t.kbps = round(rate / 1000)
    tags = {k.lower(): v for d in (s.get("tags", {}), f.get("tags", {})) for k, v in d.items()}
    t.title, t.artist = tags.get("title", "").strip(), tags.get("artist", "").strip()


def file_hash(path):
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


# ---------- ลายนิ้วมือเสียง ----------

_edges = np.geomspace(300, 2000, 34) * FRAME / RATE
_edges = np.round(_edges).astype(int)
_window = np.hanning(FRAME).astype(np.float32)
_weights = (1 << np.arange(32, dtype=np.uint64)).astype(np.uint32)


def fingerprint_pcm(pcm):
    """คืน (bits, loud): 32 บิตต่อเฟรม จากทิศทางการเปลี่ยนพลังงานของย่านความถี่ข้างเคียง"""
    if len(pcm) < FRAME * 8:
        return None, None
    frames = np.lib.stride_tricks.sliding_window_view(pcm, FRAME)[::HOP]
    parts = []
    for i in range(0, len(frames), 1000):
        spec = np.abs(np.fft.rfft(frames[i:i + 1000] * _window, axis=1)) ** 2
        parts.append(np.add.reduceat(spec[:, :_edges[-1]], _edges[:-1], axis=1))
    e = np.concatenate(parts)
    d = e[:, :-1] - e[:, 1:]
    bits = ((d[1:] - d[:-1]) > 0) @ _weights.astype(np.uint64)
    power = e.sum(axis=1)[1:]
    ref = np.percentile(power, 95)
    if ref < 1e6:            # ไฟล์เงียบเกือบทั้งไฟล์ เทียบไม่ได้
        return None, None
    return bits.astype(np.uint32), power > ref * 1e-5


def fingerprint(t, ffmpeg):
    out = subprocess.run(
        [ffmpeg, "-v", "error", "-nostdin", "-t", str(MAX_SECONDS), "-i", t.path, "-map", "0:a:0",
         "-ac", "1", "-ar", str(RATE), "-f", "s16le", "-"],
        capture_output=True, stdin=subprocess.DEVNULL, creationflags=NO_WINDOW, timeout=600)
    pcm = np.frombuffer(out.stdout[:len(out.stdout) // 2 * 2], dtype=np.int16)
    if not len(pcm):
        raise ValueError("ถอดรหัสเสียงไม่ได้")
    if t.duration < MAX_SECONDS:
        # ใช้ความยาวที่ถอดได้จริง ไฟล์ที่ขาดกลางเพลงจึงไม่ถูกนับว่าซ้ำกับไฟล์เต็ม
        t.duration = len(pcm) / RATE
    t.bits, t.loud = fingerprint_pcm(pcm)


def _errors(a, la, b, lb, shift):
    i, j = max(shift, 0), max(-shift, 0)
    n = min(len(a) - i, len(b) - j)
    use = la[i:i + n] | lb[j:j + n]
    return np.bitwise_count(a[i:i + n] ^ b[j:j + n]) * use, use


def same_audio(x, y):
    """(ซ้ำหรือไม่, ความเหมือน 0-1)"""
    if x.bits is None or y.bits is None:
        return False, 0.0
    a, la, b, lb = x.bits, x.loud, y.bits, y.loud
    n = min(len(a), len(b))
    if n < 2 * MAX_SHIFT + 16:
        shifts = range(-min(MAX_SHIFT, n // 4), min(MAX_SHIFT, n // 4) + 1)
    else:
        shifts = range(-MAX_SHIFT, MAX_SHIFT + 1)
        # คัดออกเร็ว ๆ ด้วยท่อนกลางเพลง
        size = min(256, n - 2 * MAX_SHIFT)
        s = (n - size) // 2
        if la[s:s + size].mean() > 0.8:
            wins = np.lib.stride_tricks.sliding_window_view(b[s - MAX_SHIFT:s + size + MAX_SHIFT], size)
            ber = np.bitwise_count(wins ^ a[s:s + size]).mean(axis=1) / 32
            if ber.min() > MATCH_WORST:
                return False, 1 - float(ber.min())
    best, best_err, best_use = 1.0, None, None
    for shift in shifts:
        err, use = _errors(a, la, b, lb, shift)
        ber = err.sum() / max(1, use.sum() * 32)
        if ber < best:
            best, best_err, best_use = ber, err, use
    if best > MATCH_AVG:
        return False, 1 - float(best)
    # ทุกช่วง ~10 วินาทีต้องเหมือนด้วย: กันเวอร์ชันที่ต่างกันแค่บางท่อน
    starts = np.arange(0, max(1, len(best_err) - SEGMENT // 2), SEGMENT)
    e = np.add.reduceat(best_err.astype(np.int64), starts)
    u = np.add.reduceat(best_use.astype(np.int64), starts)
    ok = u > 20
    worst = (e[ok] / (u[ok] * 32)).max() if ok.any() else best
    return bool(worst <= MATCH_WORST), 1 - float(best)


# ---------- ชื่อเพลง ----------

def normalize(text):
    s = unicodedata.normalize("NFKC", text).casefold()
    s = re.sub(r"[\[(]\s*\d{2,4}\s*k(bps|b/s|b)?\s*[\])]|\b\d{2,4}\s*kbps\b", " ", s)
    s = re.sub(r"^\s*\d{1,3}\s*[.\-_)]+\s*", "", s)                       # เลขแทร็ก
    s = re.sub(r"(\s*\(\d{1,2}\)|\s*-\s*(copy|สำเนา)(\s*\(\d+\))?)+\s*$", "", s)
    return "".join(c for c in s if unicodedata.category(c)[0] not in "PSZC")


def name_keys(t):
    keys = set()
    if t.title and t.artist:
        keys.add(("tag", normalize(t.title), normalize(t.artist)))
    stem = normalize(os.path.splitext(os.path.basename(t.path))[0])
    if stem:
        keys.add(("file", stem))
    return keys


# ---------- แคช ----------

class Cache:
    def __init__(self, path):
        self.db = sqlite3.connect(path) if path else None
        if self.db:
            self.db.execute("create table if not exists t (path text, size int, mtime int, ver int, "
                            "meta text, bits blob, loud blob, primary key(path))")

    def load(self, t, need_audio):
        if not self.db:
            return False
        r = self.db.execute("select meta, bits, loud from t where path=? and size=? and mtime=? and ver=?",
                            (t.path, t.size, t.mtime_ns, CACHE_VERSION)).fetchone()
        if not r:
            return False
        m = json.loads(r[0])
        if need_audio and not m["audio"]:
            return False
        t.duration, t.kbps, t.codec, t.sample_rate, t.title, t.artist = m["v"]
        if r[1]:
            t.bits, t.loud = np.frombuffer(r[1], np.uint32), np.frombuffer(r[2], np.bool_)
        return True

    def save(self, t, audio):
        if self.db:
            meta = {"audio": audio, "v": [t.duration, t.kbps, t.codec, t.sample_rate, t.title, t.artist]}
            self.db.execute("replace into t values (?,?,?,?,?,?,?)",
                            (t.path, t.size, t.mtime_ns, CACHE_VERSION, json.dumps(meta),
                             t.bits.tobytes() if t.bits is not None else None,
                             t.loud.tobytes() if t.loud is not None else None))

    def close(self):
        if self.db:
            self.db.commit()
            self.db.close()


# ---------- สแกน ----------

def group_tracks(tracks, use_audio, progress=lambda *a: None, cancelled=lambda: False):
    """จับกลุ่มโดยเทียบกับไฟล์ที่ดีที่สุดของกลุ่มโดยตรงเสมอ จึงไม่มีการซ้ำแบบต่อทอด"""
    leaders = defaultdict(list)     # ความยาวเป็นวินาที -> กลุ่ม
    by_hash, groups = {}, []
    ordered = sorted(tracks, key=lambda t: t.quality, reverse=True)
    for n, t in enumerate(ordered):
        if cancelled():
            raise Cancelled
        if n % 20 == 0:
            progress("กำลังเทียบเพลง", n, len(ordered))
        home, reason = by_hash.get(t.digest) if t.digest else None, EXACT
        if home is None:
            best = 0.0
            tol = DURATION_TOL
            for sec in range(int(t.duration - tol), int(t.duration + tol) + 1):
                for g in leaders.get(sec, ()):
                    if abs(g[0].duration - t.duration) > tol:
                        continue
                    if use_audio:
                        ok, score = same_audio(g[0], t)
                    else:
                        ok, score = bool(name_keys(g[0]) & name_keys(t)), 1.0
                    if ok and score > best:
                        home, best, reason = g, score, AUDIO if use_audio else NAME
        if home is None:
            home = [t]
            groups.append(home)
            leaders[int(t.duration)].append(home)
        else:
            t.reason = reason
            home.append(t)
        if t.digest:
            by_hash.setdefault(t.digest, home)
    return [g for g in groups if len(g) > 1]


def scan(folders, use_audio=True, progress=lambda *a: None, cancelled=lambda: False, cache_path=None):
    ffprobe, ffmpeg = find_tool("ffprobe"), find_tool("ffmpeg")
    result = ScanResult()
    progress("กำลังค้นหาไฟล์เพลง", 0, 0)
    tracks = collect(folders, result, cancelled)
    result.total = len(tracks) + len(result.unreadable)
    sizes = defaultdict(int)
    for t in tracks:
        sizes[t.size] += 1

    cache = Cache(cache_path)

    def work(t, cached):
        if cancelled():
            raise Cancelled
        if sizes[t.size] > 1:
            t.digest = file_hash(t.path)
        if not cached:
            probe(t, ffprobe)
            if use_audio:
                fingerprint(t, ffmpeg)
        return t

    good = []
    pool = ThreadPoolExecutor(max(2, min(8, os.cpu_count() or 4)))
    try:
        jobs = {}
        for t in tracks:
            hit = cache.load(t, use_audio)
            jobs[pool.submit(work, t, hit)] = (t, hit)
        for n, job in enumerate(as_completed(jobs), 1):
            if cancelled():
                raise Cancelled
            t, hit = jobs[job]
            try:
                job.result()
                good.append(t)
                if not hit:
                    cache.save(t, use_audio)
            except Cancelled:
                raise
            except Exception as e:
                result.unreadable.append((t.path, str(e)))
            progress("กำลังวิเคราะห์เสียง" if use_audio else "กำลังอ่านข้อมูลเพลง", n, len(tracks))
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
        cache.close()
    result.groups = group_tracks(good, use_audio, progress, cancelled)
    return result


# ---------- ลบ ----------

class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", ctypes.c_void_p),
                ("pTo", ctypes.c_void_p), ("fFlags", ctypes.c_ushort), ("aborted", wintypes.BOOL),
                ("mappings", ctypes.c_void_p), ("title", wintypes.LPCWSTR)]


def has_recycle_bin(path):
    """เฉพาะไดรฟ์ในเครื่อง (DRIVE_FIXED) ที่มีถังรีไซเคิลแน่นอน"""
    root = os.path.splitdrive(os.path.abspath(path))[0] + "\\"
    return ctypes.windll.kernel32.GetDriveTypeW(root) == 3


def unchanged(t):
    try:
        st = os.stat(t.path)
    except OSError:
        return False
    return (st.st_size, st.st_mtime_ns) == (t.size, t.mtime_ns)


def recycle(path):
    """ย้ายลงถังรีไซเคิล คืน None ถ้าสำเร็จ หรือข้อความผิดพลาด"""
    if not has_recycle_bin(path):
        return "ไดรฟ์นี้ไม่มีถังรีไซเคิล จึงไม่ลบให้"
    buf = ctypes.create_unicode_buffer(path + "\0")
    # ALLOWUNDO | NOCONFIRMATION | SILENT | NOERRORUI | WANTNUKEWARNING (เตือนถ้าจะเป็นการลบถาวร)
    op = _SHFILEOPSTRUCTW(None, 3, ctypes.cast(buf, ctypes.c_void_p), None,
                          0x40 | 0x10 | 0x4 | 0x400 | 0x4000, False, None, None)
    code = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
    if not os.path.exists(path):
        return None
    return "ยกเลิกการลบ" if op.aborted else f"ลบไม่ได้ (รหัส {code}) ไฟล์อาจเปิดอยู่"


def delete_marked(groups, marked, progress=lambda *a: None):
    """ลบเฉพาะไฟล์ใน marked โดยแต่ละกลุ่มต้องมีไฟล์ที่เก็บไว้เหลืออยู่จริง คืน (ลบแล้ว, ผิดพลาด)"""
    done, failed = [], []
    total, n = len(marked), 0
    for g in groups:
        victims = [t for t in g if t in marked]
        if not victims:
            continue
        safe = any(unchanged(t) for t in g if t not in marked)
        for t in victims:
            n += 1
            progress("กำลังลบ", n, total)
            if not safe:
                failed.append((t.path, "ไม่พบไฟล์ที่จะเก็บไว้ของกลุ่มนี้ จึงไม่ลบ"))
            elif not unchanged(t):
                failed.append((t.path, "ไฟล์ถูกแก้หรือย้ายหลังสแกน"))
            else:
                err = recycle(t.path)
                if err:
                    failed.append((t.path, err))
                else:
                    done.append(t)
    return done, failed
