#!/usr/bin/env python3
"""Movie Trailer Generator — FAST single-file edition (no console popups)."""
from __future__ import annotations

import array
import bisect
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

# ============================================================================
# Hide all child console windows on Windows
# ============================================================================
_NO_WINDOW_KW: dict = {}
if sys.platform == "win32":
    try:
        _si = subprocess.STARTUPINFO()
        _si.dwFlags |= 0x00000001        # STARTF_USESHOWWINDOW
        _si.wShowWindow = 0              # SW_HIDE
        _NO_WINDOW_KW = {
            "creationflags": 0x08000000, # CREATE_NO_WINDOW
            "startupinfo": _si,
        }
    except Exception:
        _NO_WINDOW_KW = {}


def _sp_run(*args, **kwargs):
    """subprocess.run — never opens a console window on Windows."""
    for k, v in _NO_WINDOW_KW.items():
        kwargs.setdefault(k, v)
    return subprocess.run(*args, **kwargs)


def _sp_popen(*args, **kwargs):
    """subprocess.Popen — never opens a console window on Windows."""
    for k, v in _NO_WINDOW_KW.items():
        kwargs.setdefault(k, v)
    return subprocess.Popen(*args, **kwargs)


# ============================================================================
# Paths + headless-safe stdio
# ============================================================================
APP_DIR = Path.home() / ".movie_trailer_generator"
CONFIG_FILE = APP_DIR / "config.json"
DB_FILE = APP_DIR / "mtg.db"
CACHE_DIR = APP_DIR / "cache"
MUSIC_CACHE = CACHE_DIR / "music"
LOCAL_MUSIC = APP_DIR / "music"
HW_CACHE_FILE = APP_DIR / "hw_cache.json"
RUNTIME_LOG = APP_DIR / "runtime.log"


def _safe_stdio() -> None:
    """When launched with pythonw.exe, stdout/stderr are None. Redirect to log."""
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        log = open(RUNTIME_LOG, "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = log
        if sys.stderr is None:
            sys.stderr = log
    except Exception:
        import io
        null = io.StringIO()
        if sys.stdout is None:
            sys.stdout = null
        if sys.stderr is None:
            sys.stderr = null


_safe_stdio()


def _show_native_error(msg: str, title: str = "Error") -> None:
    """Show an error dialog even with no console."""
    if sys.platform == "win32":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, title, 0x10)
            return
        except Exception:
            pass
    try:
        if sys.stderr is not None:
            sys.stderr.write(f"{title}: {msg}\n")
    except Exception:
        pass
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(APP_DIR / "error.log", "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {title}: {msg}\n")
    except Exception:
        pass


def _log_startup() -> None:
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        with open(RUNTIME_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] App started\n")
            f.write(f"  platform: {sys.platform}\n")
            f.write(f"  executable: {sys.executable}\n")
            f.write(f"  console_hidden: {bool(_NO_WINDOW_KW)}\n")
            f.write(f"  ffmpeg: {shutil.which('ffmpeg')}\n")
            f.write(f"  ffprobe: {shutil.which('ffprobe')}\n")
    except Exception:
        pass


# ============================================================================
# Constants
# ============================================================================
DEFAULT_GENRES = [
    "Action", "Adventure", "Comedy", "Drama", "Horror", "Thriller",
    "Science Fiction", "Fantasy", "Romance", "Mystery", "Crime", "Documentary",
]

GENRE_TAGS = {
    "Action":          ["action", "epic", "intense", "percussion", "trailer"],
    "Adventure":       ["adventure", "epic", "cinematic", "orchestral"],
    "Comedy":          ["comedy", "fun", "upbeat", "playful", "quirky"],
    "Drama":           ["drama", "emotional", "piano", "orchestral", "cinematic"],
    "Horror":          ["horror", "dark", "suspense", "ambient", "eerie"],
    "Thriller":        ["thriller", "suspense", "tension", "pulse"],
    "Science Fiction": ["sci-fi", "synth", "electronic", "space", "ambient"],
    "Fantasy":         ["fantasy", "magical", "ethereal", "orchestral", "celtic"],
    "Romance":         ["romance", "love", "romantic", "piano", "acoustic"],
    "Mystery":         ["mystery", "suspense", "enigmatic", "noir"],
    "Crime":           ["crime", "noir", "dark", "jazz", "gritty"],
    "Documentary":     ["documentary", "ambient", "minimal", "inspiring", "cinematic"],
}

# Extra tags used when an English vocal track is requested.
VOCAL_EXTRA_TAGS = ["vocals", "vocal", "song", "singer", "lyrics", "english"]

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v",
              ".ts", ".wmv", ".mpg", ".mpeg"}
SUB_EXTS = {".srt", ".vtt"}
OUT_W, OUT_H, OUT_FPS = 1080, 1920, 30
MAX_CLIPS = 12
TITLE_CARD_SECONDS = 3.6          # intro title card length

# Preferred fonts (Latin-capable serif faces), in order of elegance.
_FONT_CANDIDATES = [
    "C:/Windows/Fonts/georgia.ttf",
    "C:/Windows/Fonts/constan.ttf",
    "C:/Windows/Fonts/times.ttf",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
    "/System/Library/Fonts/Supplemental/Georgia.ttf",
    "/System/Library/Fonts/Supplemental/Times New Roman.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSerif-Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
]

# Fonts known to cover Georgian (Mkhedruli), tried first for Georgian titles.
_GEO_FONT_CANDIDATES = [
    "C:/Windows/Fonts/sylfaen.ttf",
    "C:/Windows/Fonts/bpg_nino_mtavruli_normal.ttf",
    "C:/Windows/Fonts/bpg_glaho.ttf",
    "C:/Windows/Fonts/bpg_glaho_sylfaen.ttf",
    "C:/Windows/Fonts/bpg_ingiri.ttf",
    "C:/Windows/Fonts/bpg_mrgvlovani_caps_2010.ttf",
    "C:/Windows/Fonts/alk_life.ttf",
    "C:/Windows/Fonts/alk_saneti.ttf",
    "C:/Windows/Fonts/notosansgeorgian.ttf",
    "/System/Library/Fonts/Supplemental/Sylfaen.ttf",
    "/Library/Fonts/Sylfaen.ttf",
    "/System/Library/Fonts/Supplemental/NotoSansGeorgian-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSansGeorgian-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSerifGeorgian-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSerif.ttf",
]

_FONT_DIRS = [
    "C:/Windows/Fonts",
    "/usr/share/fonts",
    "/usr/local/share/fonts",
    "/Library/Fonts",
    "/System/Library/Fonts",
]


def ensure_dirs() -> None:
    for p in (APP_DIR, CACHE_DIR, MUSIC_CACHE, LOCAL_MUSIC):
        p.mkdir(parents=True, exist_ok=True)


# ============================================================================
# Database
# ============================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS music_tracks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL, artist TEXT, genre TEXT,
    music_type TEXT NOT NULL, source TEXT NOT NULL,
    source_url TEXT NOT NULL UNIQUE, license TEXT NOT NULL,
    local_path TEXT NOT NULL, duration REAL,
    verified INTEGER NOT NULL DEFAULT 0,
    cached_at REAL NOT NULL
);
"""

_db_local = threading.local()


def _db() -> sqlite3.Connection:
    if not hasattr(_db_local, "conn"):
        ensure_dirs()
        c = sqlite3.connect(DB_FILE, check_same_thread=False)
        c.execute("PRAGMA journal_mode=WAL")
        c.executescript(SCHEMA)
        _db_local.conn = c
    return _db_local.conn


@dataclass
class TrackRow:
    title: str
    artist: str
    genre: str
    music_type: str
    source: str
    source_url: str
    license: str
    local_path: str
    duration: float
    verified: bool


def _db_key(display: str) -> str:
    return "instrumental" if display == "Instrumental" else "english_vocal"


def upsert_track(t: TrackRow) -> None:
    c = _db()
    c.execute(
        """INSERT INTO music_tracks
           (title, artist, genre, music_type, source, source_url, license,
            local_path, duration, verified, cached_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(source_url) DO UPDATE SET
             local_path=excluded.local_path, duration=excluded.duration,
             verified=excluded.verified, cached_at=excluded.cached_at""",
        (t.title, t.artist, t.genre, t.music_type, t.source, t.source_url,
         t.license, t.local_path, t.duration, int(t.verified), time.time()),
    )
    c.commit()


_SELECT_COLS = """SELECT title, artist, genre, music_type, source, source_url,
                         license, local_path, duration, verified
                  FROM music_tracks"""


def find_cached(genre: str, display_type: str, limit: int = 10) -> list:
    key = _db_key(display_type)
    rows = _db().execute(
        f"""{_SELECT_COLS}
            WHERE genre=? AND music_type=? AND verified=1
            ORDER BY cached_at DESC LIMIT ?""",
        (genre, key, limit),
    ).fetchall()
    return [TrackRow(*r) for r in rows]


def find_cached_by_type(music_type_key: str, limit: int = 30) -> list:
    """Cached tracks of a type, across every genre."""
    rows = _db().execute(
        f"""{_SELECT_COLS}
            WHERE music_type=? AND verified=1
            ORDER BY cached_at DESC LIMIT ?""",
        (music_type_key, limit),
    ).fetchall()
    return [TrackRow(*r) for r in rows]


def find_any_cached(limit: int = 30) -> list:
    """Any verified track at all — used as a last-resort fallback."""
    rows = _db().execute(
        f"""{_SELECT_COLS}
            WHERE verified=1 ORDER BY cached_at DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    return [TrackRow(*r) for r in rows]


# ============================================================================
# Settings
# ============================================================================
@dataclass
class Settings:
    title: str = ""
    input_path: str = ""
    output_dir: str = str(Path.home() / "Videos" / "Trailers")
    genre: str = "Action"
    music_type: str = "Instrumental"
    music_volume: float = 0.10
    duration: int = 170
    speed: str = "Fast"
    clip_length: float = 18.0
    gap: float = 6.0
    scene_threshold: float = 0.4

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        known = {f for f in cls.__dataclass_fields__}
        data = {k: v for k, v in d.items() if k in known}
        s = cls(**data)
        s.duration = max(20, min(180, int(s.duration)))
        s.music_volume = max(0.0, min(1.0, float(s.music_volume)))
        return s


def load_settings() -> Settings:
    if CONFIG_FILE.is_file():
        try:
            return Settings.from_dict(
                json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
        except Exception:
            pass
    return Settings()


def save_settings(s: Settings) -> None:
    ensure_dirs()
    CONFIG_FILE.write_text(json.dumps(s.to_dict(), indent=2), encoding="utf-8")


# ============================================================================
# FFmpeg helpers
# ============================================================================
class FFmpegMissing(RuntimeError):
    pass


def require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise FFmpegMissing(f"'{tool}' not found on PATH. Install FFmpeg.")


def run_ffmpeg(cmd: list, *, total_seconds: float = 0.0, label: str = "run",
               on_progress=None, cwd=None) -> None:
    full = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
    with tempfile.TemporaryFile(mode="w+b") as err:
        proc = _sp_popen(full, stdout=subprocess.PIPE, stderr=err,
                         text=True, cwd=cwd)
        assert proc.stdout is not None
        for line in proc.stdout:
            if line.startswith("out_time_ms=") and on_progress and total_seconds > 0:
                try:
                    secs = int(line.split("=", 1)[1]) / 1_000_000
                except ValueError:
                    continue
                on_progress(min(1.0, secs / total_seconds), label)
        rc = proc.wait()
        err.seek(0)
        text = err.read().decode("utf-8", errors="replace")
    if rc != 0:
        raise RuntimeError(f"ffmpeg failed ({label}):\n{text[-2000:]}")


_probe_cache: dict = {}


def probe_duration(path: Path) -> float:
    key = str(path)
    if key in _probe_cache:
        return _probe_cache[key]
    out = _sp_run(
        ["ffprobe", "-v", "error", "-print_format", "json",
         "-show_format", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    d = float(json.loads(out)["format"]["duration"])
    _probe_cache[key] = d
    return d


# ============================================================================
# Hardware encoder detection
# ============================================================================
_hw_encoder = None
_hw_checked = False


def detect_hw_encoder():
    global _hw_encoder, _hw_checked
    if _hw_checked:
        return _hw_encoder
    if HW_CACHE_FILE.is_file():
        try:
            data = json.loads(HW_CACHE_FILE.read_text(encoding="utf-8"))
            _hw_encoder = data.get("encoder") or None
            _hw_checked = True
            return _hw_encoder
        except Exception:
            pass
    try:
        r = _sp_run(["ffmpeg", "-hide_banner", "-encoders"],
                    capture_output=True, text=True, timeout=5)
        encoders = r.stdout
    except Exception:
        _hw_checked = True
        return None
    for codec_name, key in [("h264_nvenc", "nvenc"),
                            ("h264_videotoolbox", "videotoolbox"),
                            ("h264_qsv", "qsv")]:
        if codec_name not in encoders:
            continue
        try:
            test = _sp_run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error",
                 "-f", "lavfi", "-i", "testsrc=duration=0.2:size=64x64:rate=1",
                 "-c:v", codec_name, "-f", "null", "-"],
                capture_output=True, timeout=8)
            if test.returncode == 0:
                _hw_encoder = key
                _hw_checked = True
                try:
                    HW_CACHE_FILE.write_text(json.dumps({"encoder": key}),
                                             encoding="utf-8")
                except Exception:
                    pass
                return key
        except Exception:
            pass
    _hw_checked = True
    try:
        HW_CACHE_FILE.write_text(json.dumps({"encoder": ""}), encoding="utf-8")
    except Exception:
        pass
    return None


def quality_args(speed: str) -> list:
    hw = detect_hw_encoder()
    if speed in ("Max Speed", "Fast"):
        if hw == "nvenc":
            return ["-c:v", "h264_nvenc", "-preset", "p1", "-tune", "ll",
                    "-rc", "constqp", "-qp", "28"]
        if hw == "qsv":
            return ["-c:v", "h264_qsv", "-preset", "veryfast",
                    "-global_quality", "28"]
        if hw == "videotoolbox":
            return ["-c:v", "h264_videotoolbox", "-q:v", "55", "-realtime", "1"]
        return ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-x264-params", "keyint=48:min-keyint=48:ref=1:bframes=0"]
    if speed == "Balanced":
        if hw == "nvenc":
            return ["-c:v", "h264_nvenc", "-preset", "p4",
                    "-rc", "constqp", "-qp", "24"]
        if hw == "qsv":
            return ["-c:v", "h264_qsv", "-preset", "medium",
                    "-global_quality", "24"]
        if hw == "videotoolbox":
            return ["-c:v", "h264_videotoolbox", "-q:v", "65"]
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"]
    if hw == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p6",
                "-rc", "constqp", "-qp", "22"]
    if hw == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "slow", "-global_quality", "22"]
    if hw == "videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-q:v", "75"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", "20"]


# ============================================================================
# Archive handling
# ============================================================================
class ArchiveError(RuntimeError):
    pass


def _safe(base: Path, target: Path) -> bool:
    try:
        return (os.path.commonpath([str(base.resolve()), str(target.resolve())])
                == str(base.resolve()))
    except ValueError:
        return False


def extract_archive(archive: Path, dest: Path) -> None:
    if not archive.is_file():
        raise ArchiveError(f"archive not found: {archive}")
    dest.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    try:
        if name.endswith(".zip"):
            import zipfile
            with zipfile.ZipFile(archive) as zf:
                for m in zf.namelist():
                    if not _safe(dest, dest / m):
                        raise ArchiveError(f"unsafe path: {m}")
                zf.extractall(dest)
        elif name.endswith((".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tar.xz")):
            import tarfile
            with tarfile.open(archive) as tf:
                for m in tf.getmembers():
                    if not _safe(dest, dest / m.name):
                        raise ArchiveError(f"unsafe path: {m.name}")
                if hasattr(tarfile, "data_filter"):
                    tf.extractall(dest, filter="data")
                else:
                    tf.extractall(dest)
        elif name.endswith((".rar", ".7z")):
            tool = next((t for t in ("7z", "7zz", "unrar", "bsdtar")
                         if shutil.which(t)), None)
            if not tool:
                raise ArchiveError(".rar/.7z requires 7z, unrar, or bsdtar")
            if tool in ("7z", "7zz"):
                cmd = [tool, "x", "-y", f"-o{dest}", str(archive)]
            elif tool == "unrar":
                cmd = [tool, "x", "-y", str(archive), str(dest) + os.sep]
            else:
                cmd = [tool, "-xf", str(archive), "-C", str(dest)]
            _sp_run(cmd, check=True, stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE)
        else:
            raise ArchiveError(f"unsupported archive: {archive.name}")
    except ArchiveError:
        raise
    except Exception as e:
        raise ArchiveError(f"extract failed: {e}") from e


def find_media(root: Path):
    files = [p for p in root.rglob("*") if p.is_file()]
    videos = [p for p in files if p.suffix.lower() in VIDEO_EXTS]
    if not videos:
        raise ArchiveError("no video in archive")
    video = max(videos, key=lambda p: p.stat().st_size)
    subs = [p for p in files if p.suffix.lower() in SUB_EXTS]
    if not subs:
        return video, None
    same = [s for s in subs if s.stem.lower() == video.stem.lower()]
    if same:
        return video, same[0]
    return video, (subs[0] if len(subs) == 1 else None)


# ============================================================================
# Scene detection
# ============================================================================
def detect_scene_cuts_fast(video: Path, threshold: float, on_progress=None) -> list:
    if on_progress:
        on_progress(0.0, "scene detect")
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats",
        "-skip_frame", "nokey",
        "-i", str(video),
        "-an", "-sn", "-dn",
        "-vf", f"scale=160:-2,select='gt(scene,{threshold})',showinfo",
        "-f", "null", "-",
    ]
    try:
        proc = _sp_run(cmd, capture_output=True, text=True, timeout=600)
        text = proc.stderr
    except subprocess.TimeoutExpired:
        text = ""
    cuts = sorted({float(m.group(1))
                   for m in re.finditer(r"pts_time:([0-9.]+)", text)})
    if on_progress:
        on_progress(1.0, "scene detect")
    return cuts


# ============================================================================
# Clip selection
# ============================================================================
@dataclass
class Clip:
    start: float
    end: float
    score: float

    @property
    def duration(self) -> float:
        return self.end - self.start


def even_clips(duration: float, target: float, clip_len: float) -> list:
    n = max(2, int(round(target / clip_len)))
    usable_start = duration * 0.05
    usable_end = duration * 0.90
    span = usable_end - usable_start
    if span <= clip_len * n:
        clip_len = max(3.0, span / n)
    step = span / n
    clips = []
    for i in range(n):
        center = usable_start + (i + 0.5) * step
        start = max(usable_start, center - clip_len / 2)
        end = min(duration, start + clip_len)
        if end - start >= 2.0:
            clips.append(Clip(start, end, 0.5))
    return clips


def pick_clips_by_scenes(score, duration, target, clip_len, gap):
    prefix = [0.0]
    for v in score:
        prefix.append(prefix[-1] + v)
    length = max(1, int(round(clip_len)))
    lo = int(duration * 0.03)
    hi = int(duration * 0.92)
    candidates = []
    for s in range(lo, max(lo + 1, hi - length)):
        mean = (prefix[s + length] - prefix[s]) / length
        candidates.append((mean, s))
    candidates.sort(reverse=True)
    chosen = []
    total = 0.0
    for mean, s in candidates:
        e = s + length
        if any(s < c.end + gap and c.start < e + gap for c in chosen):
            continue
        chosen.append(Clip(float(s), float(e), mean))
        total += length
        if total >= target:
            break
    return chosen


def build_score_from_cuts(duration, cuts):
    n = int(duration)
    cut_count = [0] * n
    for c in cuts:
        if 0 <= int(c) < n:
            cut_count[int(c)] += 1
    return [min(1.0, sum(cut_count[max(0, t - 3):min(n, t + 4)]) / 3.0)
            for t in range(n)]


def cap_clips(clips, max_n):
    if len(clips) <= max_n:
        return clips
    return sorted(sorted(clips, key=lambda c: c.score, reverse=True)[:max_n],
                  key=lambda c: c.start)


# ============================================================================
# Font selection (script-aware)
# ============================================================================
_GEO_RANGES = ((0x10A0, 0x10FF), (0x1C90, 0x1CBF), (0x2D00, 0x2D2F))
_font_cov_cache: dict = {}


def _is_georgian(text: str) -> bool:
    for ch in text:
        cp = ord(ch)
        for lo, hi in _GEO_RANGES:
            if lo <= cp <= hi:
                return True
    return False


def _cmap_codepoints(data: bytes) -> Optional[set]:
    """Parse a TrueType/OpenType cmap; return covered codepoints or None."""
    try:
        num_tables = int.from_bytes(data[4:6], "big")
        cmap_off = None
        for i in range(num_tables):
            rec = 12 + i * 16
            if data[rec:rec + 4] == b"cmap":
                cmap_off = int.from_bytes(data[rec + 8:rec + 12], "big")
                break
        if cmap_off is None:
            return None
        n_sub = int.from_bytes(data[cmap_off + 2:cmap_off + 4], "big")
        covered: set = set()
        for i in range(n_sub):
            rec = cmap_off + 4 + i * 8
            sub_off = cmap_off + int.from_bytes(data[rec + 4:rec + 8], "big")
            fmt = int.from_bytes(data[sub_off:sub_off + 2], "big")
            if fmt == 4:
                seg = int.from_bytes(data[sub_off + 6:sub_off + 8], "big") // 2
                ends_base = sub_off + 14
                starts_base = sub_off + 16 + seg * 2
                for k in range(seg):
                    s = int.from_bytes(
                        data[starts_base + k * 2:starts_base + k * 2 + 2], "big")
                    e = int.from_bytes(
                        data[ends_base + k * 2:ends_base + k * 2 + 2], "big")
                    if s == 0xFFFF and e == 0xFFFF:
                        continue
                    if e - s < 0x2000:
                        covered.update(range(s, e + 1))
                    else:
                        covered.add(s)
                        covered.add(e)
            elif fmt == 12:
                n_groups = int.from_bytes(data[sub_off + 12:sub_off + 16], "big")
                for g in range(n_groups):
                    o = sub_off + 16 + g * 12
                    s = int.from_bytes(data[o:o + 4], "big")
                    e = int.from_bytes(data[o + 4:o + 8], "big")
                    if e - s < 0x2000:
                        covered.update(range(s, e + 1))
                    else:
                        covered.add(s)
                        covered.add(e)
        return covered
    except Exception:
        return None


def _font_covers(path: Path, needed: frozenset) -> bool:
    if not needed:
        return True
    key = (str(path), hash(needed))
    if key in _font_cov_cache:
        return _font_cov_cache[key]
    ok = False
    try:
        covered = _cmap_codepoints(path.read_bytes())
        if covered is not None:
            ok = needed.issubset(covered)
    except Exception:
        ok = False
    _font_cov_cache[key] = ok
    return ok


def _fc_match(spec: str) -> Optional[str]:
    exe = shutil.which("fc-match")
    if not exe:
        return None
    try:
        out = _sp_run([exe, "-f", "%{file}", spec],
                      capture_output=True, text=True, timeout=5).stdout.strip()
        return out or None
    except Exception:
        return None


def _scan_font_dirs(needed: frozenset, limit: int = 400) -> Optional[str]:
    seen = 0
    for d in _FONT_DIRS:
        base = Path(d)
        if not base.is_dir():
            continue
        try:
            files = sorted(base.rglob("*"))
        except Exception:
            continue
        for p in files:
            if p.suffix.lower() not in (".ttf", ".otf", ".ttc"):
                continue
            seen += 1
            if seen > limit:
                return None
            if _font_covers(p, needed):
                return str(p)
    return None


def _find_font(text: str) -> Optional[str]:
    """Pick a font that actually contains every glyph the text needs."""
    needed = frozenset(ord(c) for c in text if not c.isspace())
    georgian = _is_georgian(text)

    pool = (_GEO_FONT_CANDIDATES + _FONT_CANDIDATES if georgian
            else _FONT_CANDIDATES)
    for cand in pool:
        p = Path(cand)
        if p.is_file() and _font_covers(p, needed):
            return cand

    if georgian:
        for spec in ("sans:lang=ka", "serif:lang=ka", "Noto Sans Georgian"):
            found = _fc_match(spec)
            if found and Path(found).is_file() and _font_covers(
                    Path(found), needed):
                return found
        found = _scan_font_dirs(needed)
        if found:
            return found

    for cand in pool:
        if Path(cand).is_file():
            return cand
    return None


def _filter_path(p: Path) -> str:
    return str(p).replace("\\", "/").replace(":", "\\:")


def _tracked(text: str) -> str:
    """Letterspace each word for the small kicker line."""
    return "   ".join(" ".join(w) for w in text.split())


def _wrap_title(text: str, max_chars: int = 16, max_lines: int = 3) -> str:
    words = text.split()
    lines: list = []
    cur = ""
    cut = False
    for w in words:
        if not cur:
            cur = w
        elif len(cur) + 1 + len(w) <= max_chars:
            cur = f"{cur} {w}"
        else:
            lines.append(cur)
            cur = w
            if len(lines) == max_lines:
                cut = True
                break
    if cur and len(lines) < max_lines:
        lines.append(cur)
    if cut:
        lines[-1] = lines[-1].rstrip(" ,.") + "…"
    return "\n".join(lines)


# ============================================================================
# Title card
# ============================================================================
def _title_card_filters(settings: Settings, card_dur: float, work: Path) -> list:
    """Elegant, eye-comfortable intro card with the film title."""
    title = settings.title.strip()
    georgian = _is_georgian(title)

    max_chars = 12 if georgian else 16
    wrapped = _wrap_title(title, max_chars=max_chars)
    lines = wrapped.split("\n")
    longest = max(len(ln) for ln in lines)
    size = (80 if georgian else 96) if longest <= (10 if georgian else 14) else 66
    if len(lines) >= 3:
        size = min(size, 60)

    kicker_size = 28
    line_spacing = 26 if georgian else 30

    # Optical centre, a little above the geometric middle: reads comfortably.
    block_centre = int(OUT_H * (0.41 if georgian else 0.44))
    approx_line = size * 1.22 + line_spacing
    block_h = approx_line * len(lines) - line_spacing
    title_y = max(int(OUT_H * 0.20), block_centre - block_h // 2)
    kicker_y = max(int(OUT_H * 0.12), title_y - 74)

    kicker_text = _tracked(f"A {settings.genre} TRAILER")
    font = _find_font(f"{title} {kicker_text}")
    font_arg = f"fontfile='{_filter_path(Path(font))}':" if font else ""
    if georgian and not font:
        print("[title] no Georgian-capable font found; install one "
              "(e.g. Sylfaen, BPG Glaho, Noto Sans Georgian).")

    title_file = work / "title.txt"
    kicker_file = work / "kicker.txt"
    title_file.write_text(wrapped, encoding="utf-8")
    kicker_file.write_text(kicker_text, encoding="utf-8")
    tf = _filter_path(title_file)
    kf = _filter_path(kicker_file)

    fade_out = max(0.3, card_dur - 0.9)

    return [
        f"color=c=0x0A0C10:s={OUT_W}x{OUT_H}:d={card_dur:.3f}:r={OUT_FPS}"
        f"[titlebg]",
        "[titlebg]vignette=PI/5,eq=contrast=1.03:saturation=0.85,"
        "noise=alls=4:allf=t[tcard0]",
        f"[tcard0]drawtext={font_arg}textfile='{kf}':fontsize={kicker_size}:"
        f"fontcolor=0xAAB6C6:x=(w-text_w)/2:y={kicker_y}:"
        "shadowcolor=black@0.5:shadowx=0:shadowy=2[kick]",
        f"[kick]drawtext={font_arg}textfile='{tf}':fontsize={size}:"
        f"fontcolor=white:x=(w-text_w)/2:y={title_y}:"
        f"line_spacing={line_spacing}:"
        "shadowcolor=black@0.65:shadowx=0:shadowy=5[ttxt]",
        f"[ttxt]fade=t=in:st=0:d=0.8,fade=t=out:st={fade_out:.3f}:d=0.9,"
        f"setsar=1,fps={OUT_FPS},format=yuv420p[vT]",
        f"anullsrc=r=44100:cl=stereo,atrim=0:{card_dur:.3f},"
        f"asetpts=N/SR/TB,"
        f"aformat=sample_fmts=fltp:sample_rates=44100:"
        f"channel_layouts=stereo[aT]",
    ]
# ============================================================================
# Single-pass renderer
# ============================================================================
def render_single_pass(video, clips, music_path, out_path, settings, on_progress):
    if not clips:
        raise RuntimeError("No clips to render")

    title = (settings.title or "").strip()
    card_dur = TITLE_CARD_SECONDS if title else 0.0
    n = len(clips)
    total_dur = sum(c.duration for c in clips) + card_dur
    volume = settings.music_volume
    has_music = music_path is not None and Path(music_path).is_file()

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]
    for clip in clips:
        cmd += ["-ss", f"{clip.start:.3f}", "-t", f"{clip.duration:.3f}",
                "-sn", "-dn", "-i", str(video.resolve())]
    if has_music:
        cmd += ["-stream_loop", "-1", "-i", str(Path(music_path).resolve())]
    music_idx = n

    work = Path(tempfile.mkdtemp(prefix="mtgtitle_")) if card_dur else None
    try:
        filters = []
        if card_dur:
            filters.extend(_title_card_filters(settings, card_dur, work))

        for i, clip in enumerate(clips):
            fade_out = max(0.1, clip.duration - 0.4)
            filters.append(f"[{i}:v]split=2[bg_src{i}][fg_src{i}]")
            filters.append(
                f"[bg_src{i}]scale=270:480:force_original_aspect_ratio=increase,"
                f"crop=270:480,boxblur=8:1,"
                f"scale={OUT_W}:{OUT_H}:flags=bilinear[bg{i}]")
            filters.append(
                f"[fg_src{i}]scale={OUT_W}:{OUT_H}:"
                f"force_original_aspect_ratio=decrease:"
                f"force_divisible_by=2[fg{i}]")
            filters.append(
                f"[bg{i}][fg{i}]overlay=(W-w)/2:(H-h)/2,"
                f"eq=contrast=1.05:saturation=1.08,"
                f"fade=t=in:st=0:d=0.25,fade=t=out:st={fade_out:.3f}:d=0.35,"
                f"setsar=1,fps={OUT_FPS},format=yuv420p[v{i}]")
            filters.append(
                f"[{i}:a]aformat=sample_fmts=fltp:sample_rates=44100:"
                f"channel_layouts=stereo,"
                f"afade=t=in:st=0:d=0.25,afade=t=out:st={fade_out:.3f}:d=0.35,"
                f"asetpts=N/SR/TB[a{i}]")

        vid_in = ("[vT]" if card_dur else "") + "".join(
            f"[v{i}]" for i in range(n))
        aud_in = ("[aT]" if card_dur else "") + "".join(
            f"[a{i}]" for i in range(n))
        total_inputs = n + (1 if card_dur else 0)
        filters.append(f"{vid_in}concat=n={total_inputs}:v=1:a=0[vcat]")
        filters.append(f"{aud_in}concat=n={total_inputs}:v=0:a=1[acat]")

        if has_music:
            music_fade_out = max(0.1, total_dur - 2.5)
            filters.append(
                f"[{music_idx}:a]aformat=channel_layouts=stereo,"
                f"atrim=0:{total_dur:.3f},asetpts=N/SR/TB,"
                f"volume={volume:.4f},"
                f"afade=t=in:st=0:d=1.2,"
                f"afade=t=out:st={music_fade_out:.3f}:d=1.8[music]")
            filters.append(
                f"[acat][music]amix=inputs=2:duration=first:normalize=0,"
                f"alimiter=limit=0.95:level=0[aout]")
        else:
            filters.append("[acat]alimiter=limit=0.95:level=0[aout]")

        fc = ";".join(filters)
        cmd += ["-filter_complex", fc]
        cmd += ["-map", "[vcat]", "-map", "[aout]"]
        cmd += quality_args(settings.speed)
        cmd += ["-pix_fmt", "yuv420p", "-r", str(OUT_FPS)]
        cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]
        cmd += ["-movflags", "+faststart", "-threads", "0"]
        cmd += [str(out_path.resolve())]

        run_ffmpeg(cmd, total_seconds=total_dur, label="render",
                   on_progress=on_progress)
    finally:
        if work:
            shutil.rmtree(work, ignore_errors=True)
    return total_dur


# ============================================================================
# Music pipeline
# ============================================================================
class NoVerifiedTrack(RuntimeError):
    pass


_INSTR_RE = re.compile(
    r"\b(instrumental|no\s*vocals|karaoke|backing\s*track|piano|orchestral|"
    r"ambient|synth|soundtrack|score|theme|instrumental\s*version)\b", re.I)
_VOCAL_RE = re.compile(
    r"\b(vocal|vocals|song|singer|feat\.?|ft\.?|lyrics?|choir|acapella|"
    r"a\s*cappella|ballad)\b", re.I)
_ENGLISH_HINT_RE = re.compile(r"\b(english|uk|usa|american|british)\b", re.I)

_COMMON_EN = {
    "the", "a", "and", "of", "to", "in", "is", "you", "me", "my", "love",
    "night", "day", "heart", "dream", "away", "home", "fire", "light",
    "down", "up", "we", "our", "us", "when", "with", "without", "forever",
    "never", "always", "just", "one", "all",
}


def _looks_english(title):
    words = re.findall(r"[A-Za-z']+", title or "")
    if len(words) < 2:
        return False
    return sum(1 for w in words if w.lower() in _COMMON_EN) >= 1


def _matches_genre(blob: str, genre: str) -> bool:
    if not genre:
        return False
    low = blob.lower()
    if genre.lower() in low:
        return True
    return any(t.lower() in low for t in GENRE_TAGS.get(genre, []))


def verify_track(title, description, subjects, requested, relaxed=False,
                 genre=""):
    """Return (ok, music_type_key, reason)."""
    blob = " ".join([title or "", description or "", " ".join(subjects or [])])
    is_instr = bool(_INSTR_RE.search(blob))
    is_vocal = bool(_VOCAL_RE.search(blob))

    if requested == "Instrumental":
        if is_vocal and not is_instr and not relaxed:
            return False, None, "marked vocal"
        return True, "instrumental", "OK"

    if is_vocal:
        if relaxed or bool(_ENGLISH_HINT_RE.search(blob)) or _looks_english(title):
            return True, "english_vocal", "OK"
        return False, None, "cannot verify English"
    if is_instr and not relaxed:
        return False, None, "marked instrumental"
    return True, "english_vocal", "relaxed"


def _doc_rank(title, description, subjects, genre):
    """Lower is better: genre + vocal + English-looking candidates first."""
    blob = " ".join([title or "", description or "", " ".join(subjects or [])])
    rank = 0
    if _VOCAL_RE.search(blob):
        rank -= 4
    if _ENGLISH_HINT_RE.search(blob) or _looks_english(title):
        rank -= 2
    if _matches_genre(blob, genre):
        rank -= 3
    if _INSTR_RE.search(blob):
        rank += 1
    return rank


def _archive_query(query: str, rows: int = 50) -> list:
    try:
        import requests
    except ImportError:
        return []
    params = {
        "q": query,
        "fl[]": ["identifier", "title", "creator", "description",
                 "subject", "licenseurl", "language"],
        "rows": str(rows), "output": "json", "sort[]": "downloads desc",
    }
    try:
        r = requests.get("https://archive.org/advancedsearch.php",
                         params=params, timeout=20,
                         headers={"User-Agent": "MovieTrailerGeneratorFast/1.0"})
        r.raise_for_status()
        return r.json().get("response", {}).get("docs", []) or []
    except Exception:
        return []


def _archive_fetch(identifier):
    try:
        import requests
    except ImportError:
        return {}, []
    try:
        r = requests.get(f"https://archive.org/metadata/{identifier}",
                         timeout=20,
                         headers={"User-Agent": "MovieTrailerGeneratorFast/1.0"})
        r.raise_for_status()
        data = r.json()
    except Exception:
        return {}, []
    meta = data.get("metadata", {}) or {}
    files = data.get("files", []) or []
    mp3s = [f for f in files
            if f.get("format", "").lower().startswith("vbr mp3")
            or f.get("name", "").lower().endswith(".mp3")]
    return meta, mp3s


def _license_of(meta):
    for k in ("licenseurl", "rights", "license"):
        v = meta.get(k)
        if v:
            return str(v)
    return "unknown (Archive.org item, no license field)"


def _download(url, dest):
    import requests
    dest.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, timeout=30,
                      headers={"User-Agent": "MovieTrailerGeneratorFast/1.0"}) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 15):
                if chunk:
                    fh.write(chunk)


def _scan_local(genre, music_type, relaxed=False):
    """Local MP3s are user-supplied, so they are trusted.

    Files whose name contains the genre are preferred.
    """
    if not LOCAL_MUSIC.is_dir():
        return []
    wanted = _db_key(music_type)
    gl = genre.lower()
    strict, loose = [], []
    for p in sorted(LOCAL_MUSIC.glob("*.mp3")):
        genre_hit = gl in p.stem.lower()
        ok, _, _ = verify_track(p.stem, "", [genre], music_type)
        if ok:
            strict.append((0 if genre_hit else 1, p))
        elif relaxed:
            loose.append((0 if genre_hit else 1, p))
    picked = strict or loose
    picked.sort(key=lambda t: t[0])
    return [TrackRow(
        title=p.stem, artist="local", genre=genre, music_type=wanted,
        source="local", source_url=f"file://{p.resolve()}",
        license="user-supplied", local_path=str(p),
        duration=0.0, verified=True,
    ) for _rank, p in picked]


def _archive_try(genre, music_type, query, *, relaxed=False,
                 ignore_license=False):
    """Run one genre-scoped archive.org query; return the best usable track."""
    docs = _archive_query(query)
    if not docs:
        return None

    ranked = []
    for doc in docs:
        subj = doc.get("subject") or []
        if isinstance(subj, str):
            subj = [s.strip() for s in subj.split(";") if s.strip()]
        title = str(doc.get("title") or doc.get("identifier") or "")
        desc = doc.get("description") or ""
        if isinstance(desc, list):
            desc = " ".join(map(str, desc))
        ranked.append(
            (_doc_rank(title, str(desc), [str(s) for s in subj], genre), doc))
    ranked.sort(key=lambda t: t[0])

    tried = 0
    for _rank, doc in ranked:
        if tried >= 15:
            break
        ident = doc.get("identifier")
        if not ident:
            continue
        meta, mp3s = _archive_fetch(ident)
        tried += 1
        if not mp3s:
            continue

        subj = meta.get("subject") or doc.get("subject") or []
        if isinstance(subj, str):
            subj = [s.strip() for s in subj.split(";") if s.strip()]
        desc = meta.get("description") or doc.get("description") or ""
        if isinstance(desc, list):
            desc = " ".join(map(str, desc))
        title = str(meta.get("title") or doc.get("title") or ident)

        blob = f"{title} {desc} {' '.join(str(s) for s in subj)}"
        if not _matches_genre(blob, genre):
            continue

        ok, mt_key, _ = verify_track(title, str(desc),
                                     [str(s) for s in subj], music_type,
                                     relaxed=relaxed, genre=genre)
        if not ok:
            continue

        lic = _license_of(meta)
        if not ignore_license and "all rights reserved" in lic.lower():
            continue
        if ignore_license and "all rights reserved" in lic.lower():
            lic += " — used regardless of license"

        f = mp3s[0]
        url = f"https://archive.org/download/{ident}/{f['name']}"
        h = hashlib.sha1(url.encode()).hexdigest()[:16]
        dest = MUSIC_CACHE / f"{h}.mp3"
        if not dest.is_file():
            try:
                _download(url, dest)
            except Exception:
                continue

        row = TrackRow(
            title=f.get("title") or title,
            artist=f.get("artist") or str(meta.get("creator") or ""),
            genre=genre, music_type=mt_key or _db_key(music_type),
            source="archive.org", source_url=url, license=lic,
            local_path=str(dest), duration=0.0, verified=True,
        )
        upsert_track(row)
        return row
    return None


def _genre_clauses(genre):
    tags = GENRE_TAGS.get(genre, [genre.lower()])
    tag_clause = " OR ".join(f"subject:({t})" for t in tags)
    free_clause = f'"{genre.lower()}"'
    return tag_clause, free_clause


def _instr_queries(genre):
    tag_clause, free_clause = _genre_clauses(genre)
    return [
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause})", False),
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause})", True),
        (f"mediatype:audio AND format:(MP3) AND ({free_clause})", True),
    ]


def _vocal_queries(genre):
    """Escalating, always genre-scoped vocal searches; licence is ignored."""
    tag_clause, free_clause = _genre_clauses(genre)
    vocal_clause = " OR ".join(f"subject:({t})" for t in VOCAL_EXTRA_TAGS)
    return [
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause}) "
         f"AND ({vocal_clause})", False),
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause}) "
         f"AND ({vocal_clause})", True),
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause})", True),
        (f"mediatype:audio AND format:(MP3) AND ({free_clause}) "
         f"AND ({vocal_clause})", True),
        (f"mediatype:audio AND format:(MP3) AND ({free_clause})", True),
    ]


def _try_get_track(genre, music_type, relaxed=False):
    """One attempt, always genre-scoped: cache -> local -> archive."""
    if not relaxed:
        for row in find_cached(genre, music_type):
            if Path(row.local_path).is_file():
                return row

    local = _scan_local(genre, music_type, relaxed)
    if local:
        row = local[0]
        upsert_track(row)
        return row

    if music_type == "English Vocal":
        queries = _vocal_queries(genre)
        ignore_license = True
    else:
        queries = _instr_queries(genre)
        ignore_license = False

    for query, rel in queries:
        row = _archive_try(genre, music_type, query,
                           relaxed=(rel or relaxed),
                           ignore_license=ignore_license)
        if row:
            return row
    return None


_SYNTH_BASE = {
    "Horror": (82.41, 123.47, 155.56),
    "Thriller": (98.0, 146.83, 196.0),
    "Crime": (92.5, 138.59, 185.0),
    "Mystery": (87.31, 130.81, 174.61),
    "Action": (110.0, 164.81, 220.0),
    "Science Fiction": (103.83, 155.56, 207.65),
    "Romance": (130.81, 196.0, 261.63),
    "Comedy": (146.83, 220.0, 293.66),
}


def _synth_track(genre):
    """Generate a genre-flavoured drone bed with ffmpeg, as absolute fallback."""
    slug = re.sub(r"[^a-z0-9]+", "_", genre.lower()).strip("_") or "generic"
    dest = MUSIC_CACHE / f"synth_{slug}.mp3"
    if not dest.is_file():
        f1, f2, f3 = _SYNTH_BASE.get(genre, (110.0, 164.81, 220.0))
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", f"sine=frequency={f1}:duration=16",
            "-f", "lavfi", "-i", f"sine=frequency={f2}:duration=16",
            "-f", "lavfi", "-i", f"sine=frequency={f3}:duration=16",
            "-filter_complex",
            "[0:a][1:a][2:a]amix=inputs=3:normalize=1,"
            "tremolo=f=0.18:d=0.55,aecho=0.8:0.7:60:0.3,"
            "lowpass=f=1800,volume=0.85,"
            "afade=t=in:d=2,afade=t=out:st=13:d=3[out]",
            "-map", "[out]", "-c:a", "libmp3lame", "-b:a", "128k",
            "-ar", "44100", "-ac", "2", str(dest),
        ]
        try:
            _sp_run(cmd, check=True, capture_output=True, timeout=60)
        except Exception:
            return None
    row = TrackRow(
        title=f"Generated {genre} bed", artist="local synth", genre=genre,
        music_type="instrumental", source="synth",
        source_url=f"synth://{slug}", license="generated (public domain)",
        local_path=str(dest), duration=16.0, verified=True,
    )
    upsert_track(row)
    return row


def get_track(genre, music_type):
    """Genre-first selection that never gives up on the chosen genre."""
    if music_type == "English Vocal":
        for row in find_cached(genre, "English Vocal"):
            if Path(row.local_path).is_file():
                return row

        row = _try_get_track(genre, "English Vocal")
        if row:
            return row

        for row in find_cached(genre, "Instrumental"):
            if Path(row.local_path).is_file():
                print(f"[music] no {genre} vocal found; using {genre} "
                      f"instrumental: {row.title}")
                return row
        row = _try_get_track(genre, "Instrumental")
        if row:
            print(f"[music] no {genre} vocal found; using {genre} "
                  f"instrumental: {row.title}")
            return row

        for row in find_cached_by_type("english_vocal"):
            if Path(row.local_path).is_file():
                print(f"[music] nothing for {genre}; using vocal from "
                      f"{row.genre}: {row.title}")
                return row
    else:
        for row in find_cached(genre, "Instrumental"):
            if Path(row.local_path).is_file():
                return row
        row = _try_get_track(genre, "Instrumental")
        if row:
            return row
        row = _try_get_track(genre, "English Vocal")
        if row:
            print(f"[music] no {genre} instrumental found; using vocal.")
            return row

    for row in find_any_cached():
        if Path(row.local_path).is_file():
            print(f"[music] falling back to cached {row.genre} track: "
                  f"{row.title}")
            return row

    row = _synth_track(genre)
    if row:
        print(f"[music] nothing found for {genre}; generated a {genre} bed.")
        return row

    raise NoVerifiedTrack(
        f"No track found for '{genre}' and a generated bed also failed. "
        f"Add a legal MP3 to {LOCAL_MUSIC}.")


# ============================================================================
# Pipeline
# ============================================================================
class Cancelled(Exception):
    pass


@dataclass
class Result:
    output: Path
    duration: float
    music_source: str
    music_license: str


def _unique_name(base):
    stem = re.sub(r"[^A-Za-z0-9 _-]+", "", base).strip() or "trailer"
    return f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}.mp4"


def run_pipeline(settings, on_progress, should_cancel):
    require_ffmpeg()

    def _check():
        if should_cancel():
            raise Cancelled("Cancelled")

    src = Path(settings.input_path)
    if not src.is_file():
        raise FileNotFoundError(f"Input not found: {src}")

    work = Path(tempfile.mkdtemp(prefix="mtgfast_"))
    try:
        on_progress(0.01, "opening source")
        if src.suffix.lower() in VIDEO_EXTS:
            video = src.resolve()
        else:
            on_progress(0.02, "extracting archive")
            extracted = work / "extracted"
            extract_archive(src, extracted)
            video, _ = find_media(extracted)
        _check()

        on_progress(0.03, "probing duration")
        duration = probe_duration(video)
        card_dur = TITLE_CARD_SECONDS if settings.title.strip() else 0.0
        target_total = max(
            12.0,
            min(180.0, float(settings.duration), duration - 5.0) - card_dur,
        )
        clip_len = min(settings.clip_length, duration / 3)
        _check()

        if settings.speed == "Max Speed":
            on_progress(0.10, "even sampling")
            clips = even_clips(duration, target_total, clip_len)
        else:
            on_progress(0.10, "detecting scenes")
            cuts = detect_scene_cuts_fast(
                video, settings.scene_threshold,
                on_progress=lambda f, _l: on_progress(
                    0.10 + f * 0.35, "detecting"))
            _check()
            on_progress(0.45, "scoring")
            score = build_score_from_cuts(duration, cuts)
            clips = pick_clips_by_scenes(score, duration, target_total,
                                         clip_len, settings.gap)
            if not clips:
                clips = even_clips(duration, target_total, clip_len)

        clips = sorted(clips, key=lambda c: c.start)
        clips = cap_clips(clips, MAX_CLIPS)
        running = 0.0
        fitted = []
        for c in clips:
            if running + c.duration > target_total + 0.5:
                rem = target_total - running
                if rem >= 3.0:
                    fitted.append(Clip(c.start, c.start + rem, c.score))
                break
            fitted.append(c)
            running += c.duration
        if not fitted:
            raise RuntimeError("No suitable clips")
        clips = fitted
        on_progress(0.55, f"{len(clips)} clips / {running:.0f}s")
        _check()

        on_progress(0.60, f"music ({settings.genre}, "
                          f"{settings.music_type.lower()})")
        track = None
        try:
            track = get_track(settings.genre, settings.music_type)
        except Exception as e:
            print(f"[music] unavailable: {e}")
        if track:
            on_progress(0.68, f"music: {track.title[:40]}")
        else:
            on_progress(0.68, "music: none (source audio only)")
        _check()

        out_dir = Path(settings.output_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / _unique_name(settings.title or "trailer")

        on_progress(0.70, "rendering")
        render_single_pass(
            video, clips, (Path(track.local_path) if track else None),
            out_path, settings,
            on_progress=lambda f, _l: on_progress(0.70 + f * 0.28, "rendering"))
        on_progress(0.99, "verifying")

        try:
            final_len = probe_duration(out_path)
        except Exception:
            final_len = running + card_dur
        on_progress(1.0, "done")
        return Result(out_path, final_len,
                      track.source_url if track else "",
                      track.license if track else "none")
    except Cancelled:
        raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ============================================================================
# GUI (imported lazily so failure can be shown natively)
# ============================================================================
_GUI_IMPORT_ERROR: Optional[str] = None
try:
    from PySide6.QtCore import QThread, Signal, Qt, QUrl
    from PySide6.QtGui import QFont, QDesktopServices
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QGridLayout, QFormLayout, QLabel, QLineEdit, QPushButton,
        QComboBox, QSpinBox, QSlider, QProgressBar, QTextEdit, QFileDialog,
        QGroupBox, QMessageBox, QSizePolicy,
    )
    _GUI_OK = True
except ImportError as _e:
    _GUI_IMPORT_ERROR = str(_e)
    _GUI_OK = False


if _GUI_OK:
    DARK_QSS = """
    * { font-family: 'Segoe UI', 'DejaVu Sans', sans-serif; font-size: 13px; }
    QWidget { background: #1e1f22; color: #e8e8e8; }
    QMainWindow, QDialog { background: #181a1d; }
    QGroupBox { border: 1px solid #2e3138; border-radius: 8px;
        margin-top: 12px; padding: 12px; font-weight: 600; }
    QGroupBox::title { subcontrol-origin: margin; left: 12px; padding: 0 6px;
        color: #8ab4f8; background: #181a1d; }
    QLineEdit, QComboBox, QSpinBox {
        background: #26282c; border: 1px solid #3a3d44; border-radius: 6px;
        padding: 6px 8px; selection-background-color: #4a7fd6; }
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus { border-color: #6ea8ff; }
    QPushButton { background: #2d3037; border: 1px solid #3d414a;
        border-radius: 6px; padding: 7px 16px; }
    QPushButton:hover { background: #363a42; }
    QPushButton:disabled { color: #666; background: #232529; }
    QPushButton#primary { background: #4a7fd6; border-color: #4a7fd6;
        color: white; font-weight: 600; }
    QPushButton#primary:hover { background: #5b8fe6; }
    QPushButton#primary:disabled { background: #34496f; border-color: #34496f;
        color: #888; }
    QProgressBar { background: #26282c; border: 1px solid #3a3d44;
        border-radius: 6px; height: 18px; text-align: center; color: #ddd; }
    QProgressBar::chunk { border-radius: 5px;
        background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
        stop:0 #4a7fd6, stop:1 #8ab4f8); }
    QTextEdit { background: #14161a; border: 1px solid #2e3138;
        border-radius: 6px; font-family: 'Cascadia Code','Consolas',monospace;
        font-size: 12px; }
    QSlider::groove:horizontal { height: 6px; background: #2e3138;
        border-radius: 3px; }
    QSlider::handle:horizontal { background: #8ab4f8; width: 16px; height: 16px;
        margin: -6px 0; border-radius: 8px; }
    QLabel#hint { color: #8a8f98; font-size: 12px; }
    QLabel#status { color: #8ab4f8; }
    """

    class PipelineWorker(QThread):
        progress = Signal(float, str)
        finished_ok = Signal(object)
        failed = Signal(str)
        cancelled = Signal()

        def __init__(self, settings):
            super().__init__()
            self._settings = settings
            self._cancel_flag = False

        def cancel(self):
            self._cancel_flag = True

        def run(self):
            try:
                result = run_pipeline(
                    self._settings,
                    on_progress=lambda f, l: self.progress.emit(float(f), l),
                    should_cancel=lambda: self._cancel_flag,
                )
                self.finished_ok.emit(result)
            except Cancelled:
                self.cancelled.emit()
            except Exception as e:
                self.failed.emit(str(e))

    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            ensure_dirs()
            self.setWindowTitle("Movie Trailer Generator — Fast")
            self.setMinimumSize(900, 700)
            self.setStyleSheet(DARK_QSS)
            self._worker = None
            self._last_output = None
            self._build_ui(load_settings())

        def _build_ui(self, s):
            central = QWidget()
            self.setCentralWidget(central)
            root = QVBoxLayout(central)
            root.setContentsMargins(20, 20, 20, 20)
            root.setSpacing(12)

            title_lbl = QLabel("Movie Trailer Generator")
            f = QFont(); f.setPointSize(20); f.setBold(True)
            title_lbl.setFont(f)
            title_lbl.setStyleSheet("color: #8ab4f8;")
            root.addWidget(title_lbl)

            hw = detect_hw_encoder()
            hw_text = {"nvenc": "NVIDIA NVENC", "qsv": "Intel QuickSync",
                       "videotoolbox": "Apple VideoToolbox"}.get(hw, "libx264 (CPU)")
            sub = QLabel(
                f"9:16 · 180s · H.264/AAC · auto music · title card  ·  "
                f"Encoder: {hw_text}  ·  Console: "
                f"{'hidden' if _NO_WINDOW_KW else 'visible'}")
            sub.setObjectName("hint")
            root.addWidget(sub)

            gb = QGroupBox("Source")
            grid = QGridLayout(gb)
            grid.setHorizontalSpacing(10); grid.setVerticalSpacing(8)
            grid.addWidget(QLabel("Movie title"), 0, 0)
            self.title_edit = QLineEdit(s.title)
            self.title_edit.setPlaceholderText("e.g. Blade Runner 2049")
            grid.addWidget(self.title_edit, 0, 1, 1, 2)
            grid.addWidget(QLabel("Input file / archive"), 1, 0)
            self.input_edit = QLineEdit(s.input_path)
            grid.addWidget(self.input_edit, 1, 1)
            b = QPushButton("Browse..."); b.clicked.connect(self._browse_input)
            grid.addWidget(b, 1, 2)
            grid.addWidget(QLabel("Output folder"), 2, 0)
            self.out_edit = QLineEdit(s.output_dir)
            grid.addWidget(self.out_edit, 2, 1)
            b2 = QPushButton("Browse..."); b2.clicked.connect(self._browse_output)
            grid.addWidget(b2, 2, 2)
            root.addWidget(gb)

            og = QGroupBox("Options")
            form = QFormLayout(og)
            form.setHorizontalSpacing(12); form.setVerticalSpacing(8)
            self.speed_combo = QComboBox()
            self.speed_combo.addItems(
                ["Max Speed", "Fast", "Balanced", "Best Quality"])
            self.speed_combo.setCurrentText(s.speed)
            form.addRow("Speed", self.speed_combo)
            self.genre_combo = QComboBox()
            self.genre_combo.addItems(DEFAULT_GENRES)
            if s.genre in DEFAULT_GENRES:
                self.genre_combo.setCurrentText(s.genre)
            form.addRow("Genre", self.genre_combo)
            self.music_combo = QComboBox()
            self.music_combo.addItems(["Instrumental", "English Vocal"])
            self.music_combo.setCurrentText(s.music_type)
            form.addRow("Music type", self.music_combo)

            mv_row = QHBoxLayout()
            self.volume_slider = QSlider(Qt.Horizontal)
            self.volume_slider.setRange(0, 100)
            self.volume_slider.setValue(int(s.music_volume * 100))
            self.volume_label = QLabel(f"{int(s.music_volume * 100)}%")
            self.volume_label.setFixedWidth(42)
            self.volume_slider.valueChanged.connect(
                lambda v: self.volume_label.setText(f"{v}%"))
            mv_row.addWidget(self.volume_slider, 1)
            mv_row.addWidget(self.volume_label)
            form.addRow("Music volume", mv_row)

            self.duration_spin = QSpinBox()
            self.duration_spin.setRange(20, 180)
            self.duration_spin.setSuffix(" s")
            self.duration_spin.setValue(int(s.duration))
            form.addRow("Duration (max 180s)", self.duration_spin)
            root.addWidget(og)

            btn_row = QHBoxLayout()
            self.start_btn = QPushButton("Start")
            self.start_btn.setObjectName("primary")
            self.start_btn.clicked.connect(self._start)
            self.cancel_btn = QPushButton("Cancel")
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.clicked.connect(self._cancel)
            self.preview_btn = QPushButton("Preview")
            self.preview_btn.setEnabled(False)
            self.preview_btn.clicked.connect(self._preview)
            self.open_btn = QPushButton("Open folder")
            self.open_btn.clicked.connect(self._open_folder)
            btn_row.addWidget(self.start_btn); btn_row.addWidget(self.cancel_btn)
            btn_row.addStretch(1)
            btn_row.addWidget(self.preview_btn); btn_row.addWidget(self.open_btn)
            root.addLayout(btn_row)

            self.progress = QProgressBar()
            self.progress.setRange(0, 1000); self.progress.setValue(0)
            root.addWidget(self.progress)
            self.status = QLabel("Ready")
            self.status.setObjectName("status")
            root.addWidget(self.status)
            self.log_view = QTextEdit(); self.log_view.setReadOnly(True)
            self.log_view.setSizePolicy(QSizePolicy.Expanding,
                                        QSizePolicy.Expanding)
            root.addWidget(self.log_view, 1)

        def _browse_input(self):
            f, _ = QFileDialog.getOpenFileName(
                self, "Select movie or archive", "",
                "Media (*.mp4 *.mkv *.avi *.mov *.webm *.m4v *.ts *.wmv "
                "*.mpg *.mpeg *.zip *.rar *.7z *.tar *.tar.gz *.tgz);;"
                "All files (*)")
            if f:
                self.input_edit.setText(f)

        def _browse_output(self):
            d = QFileDialog.getExistingDirectory(self, "Select output folder",
                                                 self.out_edit.text())
            if d:
                self.out_edit.setText(d)

        def _collect(self):
            return Settings(
                title=self.title_edit.text().strip(),
                input_path=self.input_edit.text().strip(),
                output_dir=self.out_edit.text().strip() or str(Path.home()),
                genre=self.genre_combo.currentText(),
                music_type=self.music_combo.currentText(),
                music_volume=self.volume_slider.value() / 100.0,
                duration=int(self.duration_spin.value()),
                speed=self.speed_combo.currentText(),
            )

        def _start(self):
            s = self._collect()
            if not s.input_path or not Path(s.input_path).is_file():
                QMessageBox.warning(self, "Input required",
                                    "Choose an existing movie file or archive.")
                return
            try:
                save_settings(s)
            except Exception:
                pass
            self.start_btn.setEnabled(False)
            self.cancel_btn.setEnabled(True)
            self.preview_btn.setEnabled(False)
            self.progress.setValue(0)
            self.log_view.clear()
            self._append(f"Start: {Path(s.input_path).name}  "
                         f"[{s.speed}, {s.genre}, {s.music_type}, {s.duration}s]")
            self._worker = PipelineWorker(s)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_done)
            self._worker.failed.connect(self._on_error)
            self._worker.cancelled.connect(self._on_cancelled)
            self._worker.start()

        def _cancel(self):
            if self._worker:
                self._worker.cancel()
                self.cancel_btn.setEnabled(False)
                self.status.setText("Cancelling...")

        def _preview(self):
            if self._last_output and self._last_output.is_file():
                QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(self._last_output)))

        def _open_folder(self):
            folder = self._collect().output_dir
            if Path(folder).is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

        def _on_progress(self, fraction, label):
            self.progress.setValue(int(max(0.0, min(1.0, fraction)) * 1000))
            self.status.setText(f"{label} - {fraction * 100:.0f}%")

        def _on_done(self, result):
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.preview_btn.setEnabled(True)
            self._last_output = Path(result.output)
            self.progress.setValue(1000)
            self.status.setText(
                f"Done: {result.output.name} ({result.duration:.1f}s)")
            self._append(f"Output: {result.output}")
            if result.music_license == "none":
                self._append("Note: no music track available — rendered with "
                             "source audio only.")
            elif "regardless of license" in result.music_license:
                self._append(f"Music license: {result.music_license}")
            QMessageBox.information(
                self, "Trailer ready",
                f"Saved to:\n{result.output}\n\n"
                f"Duration: {result.duration:.1f}s")

        def _on_error(self, msg):
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.status.setText("Failed")
            self._append(f"ERROR: {msg}")
            QMessageBox.critical(self, "Rendering failed", msg)

        def _on_cancelled(self):
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.status.setText("Cancelled")
            self._append("Cancelled by user.")

        def _append(self, text):
            self.log_view.append(text)

        def closeEvent(self, event):
            if self._worker and self._worker.isRunning():
                self._worker.cancel()
                self._worker.wait(5000)
            event.accept()


# ============================================================================
# Entry point
# ============================================================================
def main() -> int:
    _log_startup()
    ensure_dirs()
    if not _GUI_OK:
        _show_native_error(
            f"PySide6 is required but not installed.\n\n"
            f"Install it with:\n    pip install PySide6 requests\n\n"
            f"Details: {_GUI_IMPORT_ERROR}",
            "Missing dependency")
        return 1
    app = QApplication(sys.argv)
    app.setApplicationName("Movie Trailer Generator")
    w = MainWindow()
    w.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())