#!/usr/bin/env python3
"""Movie Trailer Generator — OPTIMIZED single-file edition.

Highlights vs. previous version:
  • NumPy-accelerated DSP (falls back to optimized pure Python if absent).
  • Parallel music fetch during scene detection.
  • Interruptible FFmpeg (cancel actually kills the encoder).
  • Faster scene detection (96×54 sampling, keyframe-skip).
  • Reworked GUI: runtime-drawn PNG icons, scrollable layout,
    two-column options grid, no overlapping controls.
"""
from __future__ import annotations

import array
import bisect
import concurrent.futures
import hashlib
import json
import math
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Optional

# ============================================================================
# Optional NumPy for fast DSP
# ============================================================================
try:
    import numpy as np  # type: ignore
    _NUMPY_OK = True
except ImportError:
    np = None  # type: ignore
    _NUMPY_OK = False

# ============================================================================
# Optional yt-dlp for online videos
# ============================================================================
try:
    import yt_dlp  # type: ignore
    _YTDLP_OK = True
except ImportError:
    yt_dlp = None  # type: ignore
    _YTDLP_OK = False


# ============================================================================
# Hide child console windows on Windows
# ============================================================================
_NO_WINDOW_KW: dict = {}
if sys.platform == "win32":
    try:
        _si = subprocess.STARTUPINFO()
        _si.dwFlags |= 0x00000001
        _si.wShowWindow = 0
        _NO_WINDOW_KW = {"creationflags": 0x08000000, "startupinfo": _si}
    except Exception:
        _NO_WINDOW_KW = {}


def _sp_run(*args, **kwargs):
    for k, v in _NO_WINDOW_KW.items():
        kwargs.setdefault(k, v)
    return subprocess.run(*args, **kwargs)


def _sp_popen(*args, **kwargs):
    for k, v in _NO_WINDOW_KW.items():
        kwargs.setdefault(k, v)
    return subprocess.Popen(*args, **kwargs)


# ============================================================================
# Paths & stdio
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
            f.write(f"  numpy: {_NUMPY_OK}\n")
            f.write(f"  yt-dlp: {_YTDLP_OK}\n")
            f.write(f"  ffmpeg: {shutil.which('ffmpeg')}\n")
    except Exception:
        pass


# ============================================================================
# Interruptible subprocess tracking
# ============================================================================
_proc_lock = threading.Lock()
_current_proc: Optional[subprocess.Popen] = None


def _track_proc(p):
    global _current_proc
    with _proc_lock:
        _current_proc = p


def _untrack_proc(p):
    global _current_proc
    with _proc_lock:
        if _current_proc is p:
            _current_proc = None


def terminate_current_proc() -> None:
    with _proc_lock:
        p = _current_proc
    if p is not None and p.poll() is None:
        try:
            p.terminate()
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

VOCAL_EXTRA_TAGS = ["vocals", "vocal", "song", "singer", "lyrics", "english"]

VIDEO_EXTS = {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v",
              ".ts", ".wmv", ".mpg", ".mpeg"}
SUB_EXTS = {".srt", ".vtt"}
OUT_W, OUT_H, OUT_FPS = 1080, 1920, 30
MAX_CLIPS = 12
TITLE_CARD_SECONDS = 3.6
MUSIC_POOL_TARGET = 5
CLIP_PICK_NOISE = 0.25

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


def find_any_cached(limit: int = 30) -> list:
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
    content_id_safe: bool = False
    keep_source_audio: bool = True
    source_volume: float = 0.45
    transform_strength: float = 1.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Settings":
        known = {f for f in cls.__dataclass_fields__}
        data = {k: v for k, v in d.items() if k in known}
        s = cls(**data)
        s.duration = max(20, min(180, int(s.duration)))
        s.music_volume = max(0.0, min(1.0, float(s.music_volume)))
        s.source_volume = max(0.0, min(1.0, float(s.source_volume)))
        s.transform_strength = max(0.0, min(1.0, float(s.transform_strength)))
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
# FFmpeg
# ============================================================================
class FFmpegMissing(RuntimeError):
    pass


class Cancelled(Exception):
    pass


def require_ffmpeg() -> None:
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise FFmpegMissing(f"'{tool}' not found on PATH. Install FFmpeg.")


def run_ffmpeg(cmd: list, *, total_seconds: float = 0.0, label: str = "run",
               on_progress=None, should_cancel=None, cwd=None) -> None:
    full = [cmd[0], "-progress", "pipe:1", "-nostats", *cmd[1:]]
    with tempfile.TemporaryFile(mode="w+b") as err:
        proc = _sp_popen(full, stdout=subprocess.PIPE, stderr=err,
                         text=True, cwd=cwd)
        _track_proc(proc)
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                if should_cancel and should_cancel():
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    break
                if (line.startswith("out_time_ms=")
                        and on_progress and total_seconds > 0):
                    try:
                        secs = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        continue
                    on_progress(min(1.0, secs / total_seconds), label)
            rc = proc.wait()
            if should_cancel and should_cancel():
                raise Cancelled()
            err.seek(0)
            text = err.read().decode("utf-8", errors="replace")
        finally:
            _untrack_proc(proc)
    if rc != 0:
        raise RuntimeError(f"ffmpeg failed ({label}):\n{text[-2000:]}")


_probe_cache: dict = {}


def probe_duration(path) -> float:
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
                    "-rc", "constqp", "-qp", "28", "-g", "48"]
        if hw == "qsv":
            return ["-c:v", "h264_qsv", "-preset", "veryfast",
                    "-global_quality", "28", "-g", "48"]
        if hw == "videotoolbox":
            return ["-c:v", "h264_videotoolbox", "-q:v", "55",
                    "-realtime", "1", "-g", "48"]
        return ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "26",
                "-tune", "fastdecode",
                "-x264-params", "keyint=48:min-keyint=48:ref=1:bframes=0"]
    if speed == "Balanced":
        if hw == "nvenc":
            return ["-c:v", "h264_nvenc", "-preset", "p4",
                    "-rc", "constqp", "-qp", "24", "-g", "60"]
        if hw == "qsv":
            return ["-c:v", "h264_qsv", "-preset", "medium",
                    "-global_quality", "24", "-g", "60"]
        if hw == "videotoolbox":
            return ["-c:v", "h264_videotoolbox", "-q:v", "65", "-g", "60"]
        return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                "-g", "60"]
    if hw == "nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p6",
                "-rc", "constqp", "-qp", "22", "-g", "60"]
    if hw == "qsv":
        return ["-c:v", "h264_qsv", "-preset", "slow",
                "-global_quality", "22", "-g", "60"]
    if hw == "videotoolbox":
        return ["-c:v", "h264_videotoolbox", "-q:v", "75", "-g", "60"]
    return ["-c:v", "libx264", "-preset", "medium", "-crf", "20", "-g", "60"]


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
# Online video extraction
# ============================================================================
@dataclass
class MediaSource:
    video_url: str
    audio_url: Optional[str] = None
    duration: float = 0.0
    title: str = ""
    is_url: bool = True


def extract_media_source(url: str, on_progress=None) -> MediaSource:
    if on_progress:
        on_progress(0.0, "resolving online video")

    if "noadframe.onrender.com" in url.lower():
        try:
            import requests
            headers = {"User-Agent": "Mozilla/5.0"}
            resp = requests.get(url, headers=headers, timeout=15)
            resp.raise_for_status()
            html = resp.text

            video_match = re.search(r'<video[^>]*src=["\']([^"\']+)["\']',
                                    html, re.IGNORECASE)
            if video_match:
                direct_url = video_match.group(1)
                if direct_url.startswith("//"):
                    direct_url = "https:" + direct_url
                elif direct_url.startswith("/"):
                    direct_url = (url.split("/")[0] + "//"
                                  + url.split("/")[2] + direct_url)
                print(f"[noadframe] Found direct video URL: {direct_url}")
                return MediaSource(video_url=direct_url, duration=0.0, title="")

            iframe_match = re.search(r'<iframe[^>]*src=["\']([^"\']+)["\']',
                                     html, re.IGNORECASE)
            if iframe_match:
                iframe_url = iframe_match.group(1)
                if iframe_url.startswith("//"):
                    iframe_url = "https:" + iframe_url
                elif iframe_url.startswith("/"):
                    iframe_url = (url.split("/")[0] + "//"
                                  + url.split("/")[2] + iframe_url)
                if "youtube.com" in iframe_url or "vimeo.com" in iframe_url:
                    with yt_dlp.YoutubeDL({"quiet": True,
                                           "skip_download": True}) as ydl:
                        info = ydl.extract_info(iframe_url, download=False)
                        if info and "url" in info:
                            return MediaSource(
                                video_url=info["url"],
                                duration=float(info.get("duration", 0)),
                                title=info.get("title", ""))
                return MediaSource(video_url=iframe_url, duration=0.0, title="")
        except Exception as e:
            print(f"[noadframe] Fallback failed: {e}")

    ydl_opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "skip_download": True,
        "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
    }
    with yt_dlp.YoutubeDL(ydl_opts) as ydl:
        info = ydl.extract_info(url, download=False)

    if info and "entries" in info:
        entries = list(info["entries"])
        if entries:
            info = entries[0]

    if not info:
        raise RuntimeError(f"Could not extract video info from URL: {url}")

    duration = float(info.get("duration") or 0.0)
    title = str(info.get("title") or "").strip()

    requested = info.get("requested_formats")
    if requested and len(requested) >= 2:
        video_fmt = None
        audio_fmt = None
        for f in requested:
            vc = f.get("vcodec", "none")
            ac = f.get("acodec", "none")
            if vc and vc != "none" and video_fmt is None:
                video_fmt = f
            elif ac and ac != "none" and audio_fmt is None:
                audio_fmt = f
        if video_fmt and audio_fmt:
            return MediaSource(
                video_url=video_fmt["url"],
                audio_url=audio_fmt["url"],
                duration=duration,
                title=title,
            )

    stream_url = info.get("url")
    if not stream_url:
        raise RuntimeError(f"No playable stream URL found for: {url}")

    return MediaSource(video_url=stream_url, audio_url=None,
                       duration=duration, title=title)


# ============================================================================
# Scene detection (fast, interruptible)
# ============================================================================
def detect_scene_cuts_fast(video, threshold: float, on_progress=None,
                           should_cancel=None) -> list:
    if on_progress:
        on_progress(0.0, "scene detect")
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-nostdin",
        "-skip_frame", "nokey",
        "-i", str(video),
        "-an", "-sn", "-dn",
        "-vf", (f"scale=96:54:force_original_aspect_ratio=decrease,"
                f"select='gt(scene,{threshold})',showinfo"),
        "-f", "null", "-",
    ]
    text = ""
    try:
        proc = _sp_popen(cmd, stderr=subprocess.PIPE,
                         stdout=subprocess.DEVNULL, text=True)
        _track_proc(proc)
        try:
            text = proc.stderr.read() if proc.stderr else ""
            proc.wait()
        finally:
            _untrack_proc(proc)
        if should_cancel and should_cancel():
            raise Cancelled()
    except Cancelled:
        raise
    except Exception:
        pass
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


def even_clips(duration: float, target: float, clip_len: float, rng=None) -> list:
    rng = rng or random
    n = max(2, int(round(target / clip_len)))
    usable_start = duration * 0.05
    usable_end = duration * 0.90
    span = usable_end - usable_start
    if span <= clip_len * n:
        clip_len = max(3.0, span / n)
    step = span / n
    clips = []
    for i in range(n):
        slot_center = usable_start + (i + 0.5) * step
        jitter = rng.uniform(-0.35, 0.35) * step
        center = slot_center + jitter
        start = max(usable_start, center - clip_len / 2)
        end = min(duration, start + clip_len)
        if end - start >= 2.0:
            clips.append(Clip(start, end, 0.5))
    return clips


def pick_clips_by_scenes(score, duration, target, clip_len, gap, rng=None):
    rng = rng or random
    prefix = [0.0]
    for v in score:
        prefix.append(prefix[-1] + v)
    length = max(1, int(round(clip_len)))
    lo = int(duration * 0.03)
    hi = int(duration * 0.92)

    n_cand = max(0, hi - length - lo)
    if n_cand <= 0:
        return []
    noisy_list = []
    for s in range(lo, lo + n_cand):
        mean = (prefix[s + length] - prefix[s]) / length
        noisy_list.append((mean + rng.uniform(-CLIP_PICK_NOISE,
                                              CLIP_PICK_NOISE), mean, s))
    noisy_list.sort(reverse=True)

    chosen = []
    total = 0.0
    for _noisy, mean, s in noisy_list:
        e = s + length
        if chosen:
            starts = [c.start for c in chosen]
            idx = bisect.bisect_left(starts, s - gap - length)
            ok = True
            j = idx
            while j < len(chosen) and chosen[j].start < e + gap:
                c = chosen[j]
                if s < c.end + gap and c.start < e + gap:
                    ok = False
                    break
                j += 1
            if not ok:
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
        i = int(c)
        if 0 <= i < n:
            cut_count[i] += 1
    out = [0.0] * n
    for t in range(n):
        lo = t - 3 if t >= 3 else 0
        hi = t + 4 if t + 4 <= n else n
        out[t] = min(1.0, sum(cut_count[lo:hi]) / 3.0)
    return out


def cap_clips(clips, max_n):
    if len(clips) <= max_n:
        return clips
    return sorted(sorted(clips, key=lambda c: c.score, reverse=True)[:max_n],
                  key=lambda c: c.start)


# ============================================================================
# Font detection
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
    allowed = (".ttf", ".otf", ".ttc")
    for d in _FONT_DIRS:
        base = Path(d)
        if not base.is_dir():
            continue
        try:
            for p in base.rglob("*"):
                if p.suffix.lower() not in allowed:
                    continue
                seen += 1
                if seen > limit:
                    return None
                if _font_covers(p, needed):
                    return str(p)
        except Exception:
            continue
    return None


def _find_font(text: str) -> Optional[str]:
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


def _split_title_lines(raw: str) -> list:
    raw = (raw or "").strip()
    if not raw:
        return [""]

    for sep in ("||", "|", "｜", "∣", "¦", "❘", "│", "┃", "║", "\\n", "/"):
        if sep in raw:
            parts = [p.strip() for p in raw.split(sep) if p.strip()]
            if len(parts) >= 2:
                return [parts[0], parts[1]]

    if "\n" in raw:
        parts = [p.strip() for p in raw.split("\n") if p.strip()]
        if len(parts) >= 2:
            return [parts[0], parts[1]]

    def _script(c: str) -> str:
        o = ord(c)
        if (0x10A0 <= o <= 0x10FF or 0x1C90 <= o <= 0x1CBF
                or 0x2D00 <= o <= 0x2D2F):
            return "G"
        if "A" <= c <= "Z" or "a" <= c <= "z":
            return "L"
        return ""

    first = None
    boundary = None
    for i, c in enumerate(raw):
        s = _script(c)
        if not s:
            continue
        if first is None:
            first = s
        elif s != first:
            boundary = i
            break

    if boundary is not None:
        l1 = raw[:boundary].strip()
        l2 = raw[boundary:].strip()
        if l1 and l2:
            return [l1, l2]

    return [raw]


def _write_utf8(path: Path, text: str) -> None:
    path.write_bytes(text.encode("utf-8"))


# ============================================================================
# Title card filters
# ============================================================================
def _title_card_filters(settings: Settings, card_dur: float, work: Path) -> list:
    lines = _split_title_lines(settings.title.strip())
    print(f"[title] split → {lines!r}")
    is_two = len(lines) >= 2

    kicker_text = _tracked(f"A {settings.genre} TRAILER")
    font = _find_font(" ".join(lines + [kicker_text]))
    font_arg = f"fontfile='{_filter_path(Path(font))}':" if font else ""
    if _is_georgian(settings.title) and not font:
        print("[title] no Georgian-capable font found; install one "
              "(e.g. Sylfaen, BPG Glaho, Noto Sans Georgian).")

    kicker_file = work / "kicker.txt"
    _write_utf8(kicker_file, kicker_text)
    kf = _filter_path(kicker_file)
    kicker_size = 30
    fade_out = max(0.3, card_dur - 0.9)

    def _fit(text: str, base: int) -> int:
        n = len(text)
        limit = 12 if _is_georgian(text) else 16
        if n <= limit:
            return base
        if n <= int(limit * 1.5):
            return int(base * 0.8)
        return int(base * 0.65)

    if is_two:
        line1, line2 = lines[0], lines[1]
        size1 = _fit(line1, 92)
        size2 = _fit(line2, 78)
        line_gap = 28

        block_centre = int(OUT_H * 0.44)
        block_h = size1 + line_gap + size2
        line1_y = max(int(OUT_H * 0.20), block_centre - block_h // 2)
        line2_y = line1_y + size1 + line_gap
        kicker_y = max(int(OUT_H * 0.12), line1_y - 78)

        tf1 = work / "title1.txt"
        tf2 = work / "title2.txt"
        _write_utf8(tf1, line1)
        _write_utf8(tf2, line2)
        f1, f2 = _filter_path(tf1), _filter_path(tf2)

        return [
            f"color=c=0x0A0C10:s={OUT_W}x{OUT_H}:d={card_dur:.3f}:r={OUT_FPS}"
            f"[titlebg]",
            "[titlebg]vignette=PI/5,eq=contrast=1.03:saturation=0.85,"
            "noise=alls=4:allf=t[tcard0]",
            f"[tcard0]drawtext={font_arg}textfile='{kf}':"
            f"fontsize={kicker_size}:"
            f"fontcolor=0xAAB6C6:x=(w-text_w)/2:y={kicker_y}:"
            "shadowcolor=black@0.5:shadowx=0:shadowy=2[kick]",
            f"[kick]drawtext={font_arg}textfile='{f1}':fontsize={size1}:"
            f"fontcolor=white:x=(w-text_w)/2:y={line1_y}:"
            "shadowcolor=black@0.65:shadowx=0:shadowy=5[l1]",
            f"[l1]drawtext={font_arg}textfile='{f2}':fontsize={size2}:"
            f"fontcolor=0xE8ECEF:x=(w-text_w)/2:y={line2_y}:"
            "shadowcolor=black@0.55:shadowx=0:shadowy=4[ttxt]",
            f"[ttxt]fade=t=in:st=0:d=0.8,fade=t=out:st={fade_out:.3f}:d=0.9,"
            f"setsar=1,fps={OUT_FPS},setpts=PTS-STARTPTS,format=yuv420p[vT]",
            f"anullsrc=r=44100:cl=stereo,atrim=0:{card_dur:.3f},"
            f"asetpts=N/SR/TB,"
            f"aformat=sample_fmts=fltp:sample_rates=44100:"
            f"channel_layouts=stereo[aT]",
        ]

    raw = lines[0]
    geo = _is_georgian(raw)
    max_chars = 12 if geo else 16
    wrapped = _wrap_title(raw, max_chars=max_chars)
    parts = wrapped.split("\n")
    longest = max(len(ln) for ln in parts)
    size = (88 if geo else 108) if longest <= (10 if geo else 14) else 72
    if len(parts) >= 3:
        size = min(size, 66)
    line_spacing = 28 if geo else 32
    block_centre = int(OUT_H * (0.41 if geo else 0.44))
    approx_line = size * 1.22 + line_spacing
    block_h = approx_line * len(parts) - line_spacing
    title_y = max(int(OUT_H * 0.20), block_centre - block_h // 2)
    kicker_y = max(int(OUT_H * 0.12), title_y - 78)

    tf = work / "title.txt"
    _write_utf8(tf, wrapped)
    tfs = _filter_path(tf)

    return [
        f"color=c=0x0A0C10:s={OUT_W}x{OUT_H}:d={card_dur:.3f}:r={OUT_FPS}"
        f"[titlebg]",
        "[titlebg]vignette=PI/5,eq=contrast=1.03:saturation=0.85,"
        "noise=alls=4:allf=t[tcard0]",
        f"[tcard0]drawtext={font_arg}textfile='{kf}':fontsize={kicker_size}:"
        f"fontcolor=0xAAB6C6:x=(w-text_w)/2:y={kicker_y}:"
        "shadowcolor=black@0.5:shadowx=0:shadowy=2[kick]",
        f"[kick]drawtext={font_arg}textfile='{tfs}':fontsize={size}:"
        f"fontcolor=white:x=(w-text_w)/2:y={title_y}:"
        f"line_spacing={line_spacing}:"
        "shadowcolor=black@0.65:shadowx=0:shadowy=5[ttxt]",
        f"[ttxt]fade=t=in:st=0:d=0.8,fade=t=out:st={fade_out:.3f}:d=0.9,"
        f"setsar=1,fps={OUT_FPS},setpts=PTS-STARTPTS,format=yuv420p[vT]",
        f"anullsrc=r=44100:cl=stereo,atrim=0:{card_dur:.3f},"
        f"asetpts=N/SR/TB,"
        f"aformat=sample_fmts=fltp:sample_rates=44100:"
        f"channel_layouts=stereo[aT]",
    ]


# ============================================================================
# Single-pass renderer
# ============================================================================
def render_single_pass(video_source, clips, music_path, out_path, settings,
                       on_progress, should_cancel=None):
    if isinstance(video_source, MediaSource):
        video_url = video_source.video_url
        audio_url = video_source.audio_url
    else:
        video_url = str(video_source)
        audio_url = None

    is_url = video_url.startswith(("http://", "https://"))

    if not clips:
        raise RuntimeError("No clips to render")

    title = (settings.title or "").strip()
    card_dur = TITLE_CARD_SECONDS if title else 0.0
    n = len(clips)
    split_streams = audio_url is not None

    strength = settings.transform_strength if settings.content_id_safe else 0.0
    f_speed = 1.0 + 0.045 * strength
    eff = [c.duration / f_speed for c in clips]
    total_dur = sum(eff) + card_dur

    volume = settings.music_volume
    if settings.content_id_safe and volume < 0.15:
        volume = 0.28
    src_vol = settings.source_volume if settings.keep_source_audio else 0.0
    has_music = music_path is not None and Path(music_path).is_file()

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"]

    seek_opts = ["-sn", "-dn"]
    if is_url:
        seek_opts = (["-reconnect", "1",
                      "-reconnect_streamed", "1",
                      "-reconnect_delay_max", "5"] + seek_opts)

    if split_streams:
        for clip in clips:
            cmd += ["-ss", f"{clip.start:.3f}", "-t", f"{clip.duration:.3f}"]
            cmd += seek_opts + ["-i", video_url]
            cmd += ["-ss", f"{clip.start:.3f}", "-t", f"{clip.duration:.3f}"]
            cmd += seek_opts + ["-vn"] + ["-i", audio_url]
    else:
        for clip in clips:
            cmd += ["-ss", f"{clip.start:.3f}", "-t", f"{clip.duration:.3f}"]
            cmd += seek_opts + ["-i", video_url]

    music_idx = n * (2 if split_streams else 1)
    if has_music:
        cmd += ["-stream_loop", "-1", "-i", str(Path(music_path).resolve())]

    work = Path(tempfile.mkdtemp(prefix="mtgtitle_")) if card_dur else None
    try:
        filters = []
        if card_dur:
            filters.extend(_title_card_filters(settings, card_dur, work))

        for i, clip in enumerate(clips):
            v_idx = (2 * i) if split_streams else i
            a_idx = (2 * i + 1) if split_streams else i
            d = eff[i]
            fade_out = max(0.1, d - 0.4)

            filters.append(f"[{v_idx}:v]split=2[bg_src{i}][fg_src{i}]")
            filters.append(
                f"[bg_src{i}]scale=270:480:force_original_aspect_ratio=increase,"
                f"crop=270:480,boxblur=8:1,"
                f"scale={OUT_W}:{OUT_H}:flags=bilinear[bg{i}]")
            filters.append(
                f"[fg_src{i}]scale={OUT_W}:{OUT_H}:"
                f"force_original_aspect_ratio=decrease:"
                f"force_divisible_by=2[fg{i}]")

            chain = f"[bg{i}][fg{i}]overlay=(W-w)/2:(H-h)/2"
            if strength > 0:
                z = 1.0 + 0.07 * strength
                chain += (f",scale=iw*{z:.4f}:ih*{z:.4f}:flags=bicubic,"
                          f"crop={OUT_W}:{OUT_H}")
                if strength >= 0.5:
                    chain += ",hflip"
                chain += (f",eq=contrast={1 + 0.07 * strength:.3f}:"
                          f"saturation={1 + 0.12 * strength:.3f}:"
                          f"brightness=0.012")
                chain += ",noise=alls=6:allf=t+u"
                chain += f",setpts=PTS/{f_speed:.4f}"
            chain += (f",fade=t=in:st=0:d=0.25,"
                      f"fade=t=out:st={fade_out:.3f}:d=0.35,"
                      f"setsar=1,fps={OUT_FPS},setpts=PTS-STARTPTS,"
                      f"format=yuv420p[v{i}]")
            filters.append(chain)

            af = (f"[{a_idx}:a]aformat=sample_fmts=fltp:sample_rates=44100:"
                  f"channel_layouts=stereo,")
            if f_speed != 1.0:
                af += f"atempo={f_speed:.4f},"
            af += f"volume={src_vol:.3f},"
            af += (f"afade=t=in:st=0:d=0.25,"
                   f"afade=t=out:st={fade_out:.3f}:d=0.35,"
                   f"asetpts=N/SR/TB[a{i}]")
            filters.append(af)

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
        cmd += ["-t", f"{total_dur:.3f}"]
        cmd += ["-map_metadata", "-1", "-map_chapters", "-1"]
        cmd += ["-fflags", "+genpts"]
        cmd += ["-avoid_negative_ts", "make_zero"]
        cmd += ["-movflags", "+faststart", "-threads", "0"]
        cmd += [str(out_path.resolve())]

        run_ffmpeg(cmd, total_seconds=total_dur, label="render",
                   on_progress=on_progress, should_cancel=should_cancel)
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
                         headers={"User-Agent": "MovieTrailerGeneratorOpt/2.0"})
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
                         headers={"User-Agent": "MovieTrailerGeneratorOpt/2.0"})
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


_LIC_RANK = (
    ("cc0", 0), ("publicdomain/zero", 0), ("public domain", 0),
    ("publicdomain", 1), ("creativecommons.org/licenses/by-sa", 1),
    ("creativecommons.org/licenses/by/", 1),
    ("creativecommons.org/licenses/by-nc", 2),
    ("unknown", 3), ("all rights reserved", 4),
)
_LIC_MAX_SAFE = 1


def _license_rank(lic: str) -> int:
    low = (lic or "").lower()
    for needle, rank in _LIC_RANK:
        if needle in low:
            return rank
    return 3


def _download(url, dest):
    import requests
    dest.parent.mkdir(parents=True, exist_ok=True)
    with requests.get(url, stream=True, timeout=30,
                      headers={"User-Agent": "MovieTrailerGeneratorOpt/2.0"}) as r:
        r.raise_for_status()
        with open(dest, "wb") as fh:
            for chunk in r.iter_content(1 << 15):
                if chunk:
                    fh.write(chunk)


def _scan_local(genre, music_type, relaxed=False):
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
                 ignore_license=False, exclude_urls=None, max_tries=15,
                 safe=False):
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
        if tried >= max_tries:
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
        if safe:
            if _license_rank(lic) > _LIC_MAX_SAFE:
                continue
        elif not ignore_license and "all rights reserved" in lic.lower():
            continue
        if ignore_license and "all rights reserved" in lic.lower():
            lic += " — used regardless of license"

        f = mp3s[0]
        url = f"https://archive.org/download/{ident}/{f['name']}"
        if exclude_urls and url in exclude_urls:
            continue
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


def _pd_queries(genre):
    tag_clause, _ = _genre_clauses(genre)
    return [
        ("mediatype:audio AND format:(MP3) AND collection:(musopen)", False),
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause})", True),
    ]


def _instr_queries(genre):
    tag_clause, free_clause = _genre_clauses(genre)
    return [
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause})", False),
        (f"mediatype:audio AND format:(MP3) AND ({tag_clause})", True),
        (f"mediatype:audio AND format:(MP3) AND ({free_clause})", True),
    ]


def _vocal_queries(genre):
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


def _try_get_track(genre, music_type, relaxed=False, safe=False):
    if not relaxed and not safe:
        for row in find_cached(genre, music_type):
            if Path(row.local_path).is_file():
                return row

    local = _scan_local(genre, music_type, relaxed)
    if local:
        row = local[0]
        upsert_track(row)
        return row

    if safe:
        queries = _pd_queries(genre)
        ignore_license = True
    elif music_type == "English Vocal":
        queries = _vocal_queries(genre)
        ignore_license = True
    else:
        queries = _instr_queries(genre)
        ignore_license = False

    for query, rel in queries:
        row = _archive_try(genre, music_type, query,
                           relaxed=(rel or relaxed),
                           ignore_license=ignore_license, safe=safe)
        if row:
            return row
    return None


def _pool_for(genre: str, music_type: str) -> list:
    return [r for r in find_cached(genre, music_type, limit=50)
            if Path(r.local_path).is_file()]


def _try_expand_pool(genre: str, music_type: str,
                     safe: bool = False) -> Optional[TrackRow]:
    try:
        exclude = {r.source_url for r in _pool_for(genre, music_type)}
        if safe:
            queries = _pd_queries(genre)
            ignore_license = True
        elif music_type == "English Vocal":
            queries = _vocal_queries(genre)
            ignore_license = True
        else:
            queries = _instr_queries(genre)
            ignore_license = False
        query, rel = queries[0]
        return _archive_try(genre, music_type, query,
                            relaxed=rel, ignore_license=ignore_license,
                            exclude_urls=exclude, max_tries=3, safe=safe)
    except Exception:
        return None


# ============================================================================
# Generative score (optimized)
# ============================================================================
_SR = 44100
_MINOR = (0, 2, 3, 5, 7, 8, 10)
_MAJOR = (0, 2, 4, 5, 7, 9, 11)

_SAFE_STYLE = {
    "Horror":          dict(bpm=70,  root=55.00, scale=_MINOR, prog=[0, 1, 0, 6], pad=1, bass=1, arp=0, drums=0),
    "Thriller":        dict(bpm=94,  root=58.27, scale=_MINOR, prog=[0, 5, 3, 4], pad=1, bass=1, arp=1, drums=1),
    "Crime":           dict(bpm=88,  root=61.74, scale=_MINOR, prog=[0, 3, 4, 3], pad=1, bass=1, arp=1, drums=1),
    "Mystery":         dict(bpm=80,  root=65.41, scale=_MINOR, prog=[0, 6, 1, 4], pad=1, bass=1, arp=1, drums=0),
    "Action":          dict(bpm=124, root=73.42, scale=_MINOR, prog=[0, 5, 6, 4], pad=1, bass=1, arp=1, drums=2),
    "Adventure":       dict(bpm=108, root=65.41, scale=_MAJOR, prog=[0, 4, 5, 3], pad=1, bass=1, arp=1, drums=2),
    "Science Fiction": dict(bpm=100, root=61.74, scale=_MINOR, prog=[0, 1, 5, 4], pad=1, bass=1, arp=1, drums=1),
    "Fantasy":         dict(bpm=96,  root=69.30, scale=_MAJOR, prog=[0, 5, 3, 4], pad=1, bass=1, arp=1, drums=1),
    "Romance":         dict(bpm=76,  root=87.31, scale=_MAJOR, prog=[0, 5, 3, 4], pad=1, bass=0, arp=1, drums=0),
    "Drama":           dict(bpm=72,  root=82.41, scale=_MINOR, prog=[0, 3, 5, 4], pad=1, bass=1, arp=0, drums=0),
    "Comedy":          dict(bpm=126, root=98.00, scale=_MAJOR, prog=[0, 3, 4, 5], pad=0, bass=1, arp=1, drums=2),
    "Documentary":     dict(bpm=84,  root=87.31, scale=_MAJOR, prog=[0, 4, 5, 3], pad=1, bass=0, arp=1, drums=0),
}
_SAFE_STYLE["default"] = _SAFE_STYLE["Drama"]


def _chord(root, scale, degree):
    out = []
    for k in (0, 2, 4):
        i = degree + k
        octave = 12 * (i // len(scale))
        out.append(root * 2 ** ((scale[i % len(scale)] + octave) / 12.0))
    return out


# ---- NumPy accelerated -----------------------------------------------------
def _np_tone(buf, start, freq, dur, amp, shape="sine",
             attack=0.01, release=0.2):
    n = max(1, int(_SR * dur))
    a = max(1, int(_SR * attack))
    r = max(1, int(_SR * release))
    s = max(0, start)
    e = min(len(buf), start + n)
    if e <= s:
        return
    k_orig = np.arange(s - start, e - start, dtype=np.float64)
    t = k_orig / _SR
    env = np.ones(len(k_orig), dtype=np.float64)
    att_mask = k_orig < a
    if att_mask.any():
        env[att_mask] = k_orig[att_mask] / a
    rel_mask = (n - k_orig) < r
    if rel_mask.any():
        env[rel_mask] *= (n - k_orig[rel_mask]) / r
    if shape == "saw":
        wave = 2.0 * ((freq * t) % 1.0) - 1.0
    elif shape == "pluck":
        wave = np.sin(2 * np.pi * freq * t) * np.exp(-5.5 * t)
    else:
        wave = np.sin(2 * np.pi * freq * t)
    buf[s:e] += wave * env * amp


def _np_kick(buf, start, amp):
    n = int(_SR * 0.30)
    s = max(0, start)
    e = min(len(buf), start + n)
    if e <= s:
        return
    k_orig = np.arange(s - start, e - start, dtype=np.float64)
    t = k_orig / _SR
    f = (45.0 + 100.0 * np.exp(-30 * t)) / _SR
    ph = np.cumsum(f)
    buf[s:e] += np.sin(2 * np.pi * ph) * np.exp(-9 * t) * amp


def _np_noise(buf, start, amp, dur):
    n = int(_SR * dur)
    s = max(0, start)
    e = min(len(buf), start + n)
    if e <= s:
        return
    k_orig = np.arange(s - start, e - start, dtype=np.float64)
    t = k_orig / _SR
    x = np.random.uniform(-1.0, 1.0, n)
    y = np.empty_like(x)
    y[0] = x[0]
    y[1:] = x[1:] - x[:-1]
    y_slice = y[s - start:e - start]
    buf[s:e] += y_slice * np.exp(-22 * t) * amp


def _np_comb_reverb(buf, d, fb):
    n = len(buf)
    for i in range(d, n, d):
        end = min(i + d, n)
        buf[i:end] += buf[i - d:end - d] * fb


# ---- Pure Python fallback --------------------------------------------------
def _mix_tone(buf, start, freq, dur, amp, shape="sine",
              attack=0.01, release=0.2):
    n = max(1, int(_SR * dur))
    a = max(1, int(_SR * attack))
    r = max(1, int(_SR * release))
    two_pi = 2 * math.pi
    ph = 0.0
    inc = freq / _SR
    for k in range(n):
        idx = start + k
        if idx >= len(buf):
            break
        if idx < 0:
            continue
        if k < a:
            env = k / a
        else:
            env = 1.0
        rem = n - k
        if rem < r:
            env *= rem / r
        if shape == "saw":
            ph += inc
            s = 2.0 * (ph % 1.0) - 1.0
        elif shape == "pluck":
            s = math.sin(two_pi * freq * k / _SR) * math.exp(-5.5 * k / _SR)
        else:
            s = math.sin(two_pi * freq * k / _SR)
        buf[idx] += s * env * amp


def _mix_kick(buf, start, amp):
    n = int(_SR * 0.30)
    ph = 0.0
    for k in range(n):
        idx = start + k
        if idx >= len(buf):
            break
        t = k / _SR
        ph += (45.0 + 100.0 * math.exp(-30 * t)) / _SR
        buf[idx] += math.sin(2 * math.pi * ph) * math.exp(-9 * t) * amp


def _mix_noise(buf, start, amp, dur):
    n = int(_SR * dur)
    prev = 0.0
    for k in range(n):
        idx = start + k
        if idx >= len(buf):
            break
        t = k / _SR
        x = random.uniform(-1.0, 1.0)
        s = x - prev
        prev = x
        buf[idx] += s * math.exp(-22 * t) * amp


def _py_comb_reverb(buf, d, fb):
    n = len(buf)
    i = d
    while i < n:
        end = min(i + d, n)
        for j in range(i, end):
            buf[j] += buf[j - d] * fb
        i = end


def _render_safe_music_pcm(genre: str) -> bytes:
    style = _SAFE_STYLE.get(genre, _SAFE_STYLE["default"])
    bpm = style["bpm"]
    beat = 60.0 / bpm
    bar = beat * 4
    bars = 12
    total = int(_SR * (bar * bars + 1.5))

    if _NUMPY_OK:
        dry = np.zeros(total, dtype=np.float64)
        pad = np.zeros(total, dtype=np.float64)
        tone = _np_tone
        kick = _np_kick
        noise = _np_noise
    else:
        dry = array.array("d", bytes(8 * total))
        pad = array.array("d", bytes(8 * total))
        tone = _mix_tone
        kick = _mix_kick
        noise = _mix_noise

    root, scale, prog = style["root"], style["scale"], style["prog"]

    for b in range(bars):
        t0 = int(b * bar * _SR)
        chord = _chord(root, scale, prog[b % len(prog)])
        if style["pad"]:
            for f in chord:
                tone(pad, t0, f, bar * 1.05, 0.13, "saw", 0.4, 0.6)
                tone(pad, t0, f * 1.005, bar * 1.05, 0.09, "saw", 0.4, 0.6)
        if style["bass"]:
            for k in range(4):
                tone(dry, t0 + int(k * beat * _SR), chord[0] / 2,
                     beat * 0.92, 0.42, "sine", 0.005, 0.18)
        if style["arp"]:
            seq = (0, 1, 2, 1, 0, 2, 1, 2)
            for k in range(8):
                tone(dry, t0 + int(k * beat * 0.5 * _SR),
                     chord[seq[k]] * 2, beat * 0.5, 0.14, "pluck", 0.002, 0.3)
        if style["drums"] >= 1:
            for k in range(4):
                kick(dry, t0 + int(k * beat * _SR), 0.5)
                if k in (1, 3):
                    noise(dry, t0 + int(k * beat * _SR), 0.26, 0.16)
                if style["drums"] >= 2:
                    noise(dry, t0 + int((k + 0.5) * beat * _SR), 0.10, 0.05)

    taps = ((67, 0.42), (113, 0.34), (191, 0.28))
    if _NUMPY_OK:
        for delay_ms, fb in taps:
            _np_comb_reverb(pad, int(_SR * delay_ms / 1000.0), fb)
        out = np.tanh((dry + pad * 0.30) * 1.3)
        peak = max(1e-9, float(np.max(np.abs(out))))
        out *= 0.89 / peak
        n_edge = int(_SR * 0.15)
        out[:n_edge] *= np.linspace(0.0, 1.0, n_edge)
        out[-n_edge:] *= np.linspace(1.0, 0.0, n_edge)
        clipped = np.clip(out, -1.0, 1.0)
        ints = (clipped * 32000).astype(np.int16)
        stereo = np.empty(len(ints) * 2, dtype=np.int16)
        stereo[0::2] = ints
        stereo[1::2] = ints
        return stereo.tobytes()
    else:
        for delay_ms, fb in taps:
            _py_comb_reverb(pad, int(_SR * delay_ms / 1000.0), fb)
        out = array.array("d", bytes(8 * total))
        peak = 0.0
        for i in range(total):
            v = math.tanh((dry[i] + pad[i] * 0.30) * 1.3)
            out[i] = v
            av = -v if v < 0 else v
            if av > peak:
                peak = av
        g = 0.89 / max(1e-9, peak)
        n_edge = int(_SR * 0.15)
        frames = array.array("h", bytes(4 * total))
        for i in range(total):
            env = 1.0
            if i < n_edge:
                env = i / n_edge
            elif total - i < n_edge:
                env = (total - i) / n_edge
            v = out[i] * g * env
            if v > 1.0:
                v = 1.0
            elif v < -1.0:
                v = -1.0
            iv = int(v * 32000)
            frames[2 * i] = iv
            frames[2 * i + 1] = iv
        return frames.tobytes()


def _synth_safe_track(genre):
    slug = re.sub(r"[^a-z0-9]+", "_", genre.lower()).strip("_") or "generic"
    dest = MUSIC_CACHE / f"safe_v2_{slug}.mp3"
    if not dest.is_file():
        try:
            pcm = _render_safe_music_pcm(genre)
        except Exception as e:
            print(f"[music] generator failed: {e}")
            return None
        tmp = MUSIC_CACHE / f"safe_v2_{slug}.wav"
        try:
            with wave.open(str(tmp), "wb") as w:
                w.setnchannels(2)
                w.setsampwidth(2)
                w.setframerate(_SR)
                w.writeframes(pcm)
            _sp_run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                     "-i", str(tmp), "-c:a", "libmp3lame", "-b:a", "160k",
                     "-ar", str(_SR), "-ac", "2", str(dest)],
                    check=True, capture_output=True, timeout=120)
        except Exception as e:
            print(f"[music] encode failed: {e}")
        finally:
            try:
                tmp.unlink()
            except Exception:
                pass
        if not dest.is_file():
            return None
    row = TrackRow(
        title=f"Generated {genre} score", artist="local synth", genre=genre,
        music_type="instrumental", source="synth",
        source_url=f"synth://safe/{slug}",
        license="generated locally — Content-ID free",
        local_path=str(dest), duration=0.0, verified=True)
    upsert_track(row)
    return row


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


def get_track(genre, music_type, safe=False):
    if music_type == "Generated":
        music_type = "Instrumental"
        safe = True

    if safe:
        row = _synth_safe_track(genre)
        if row:
            return row
        print("[music] generative score failed; falling back")

    pool = _pool_for(genre, music_type)
    if pool:
        if len(pool) < MUSIC_POOL_TARGET:
            _try_expand_pool(genre, music_type, safe=safe)
            pool = _pool_for(genre, music_type)
        return random.choice(pool)

    row = _try_get_track(genre, music_type, safe=safe)
    if row:
        return row

    other = ("Instrumental" if music_type == "English Vocal"
             else "English Vocal")
    pool = _pool_for(genre, other)
    if not pool:
        row = _try_get_track(genre, other, safe=safe)
        if row:
            pool = [row]
    if pool:
        chosen = random.choice(pool)
        print(f"[music] no {genre} {music_type.lower()}; "
              f"using {other.lower()}: {chosen.title}")
        return chosen

    pool = [r for r in find_any_cached(limit=50)
            if Path(r.local_path).is_file()]
    if pool:
        chosen = random.choice(pool)
        print(f"[music] falling back to cached {chosen.genre} "
              f"track: {chosen.title}")
        return chosen

    row = _synth_track(genre)
    if row:
        print(f"[music] nothing found for {genre}; "
              f"generated a {genre} bed.")
        return row

    raise NoVerifiedTrack(
        f"No track found for '{genre}' and a generated bed also failed. "
        f"Add a legal MP3 to {LOCAL_MUSIC}.")


# ============================================================================
# Pipeline
# ============================================================================
@dataclass
class Result:
    output: Path
    duration: float
    music_source: str
    music_license: str


def _unique_name(base):
    stem = re.sub(r"[^A-Za-z0-9 _-]+", "", base).strip() or "trailer"
    return f"{stem}_{time.strftime('%Y%m%d_%H%M%S')}.mp4"


def _is_http_url(s: str) -> bool:
    s = (s or "").strip().lower()
    return s.startswith(("http://", "https://"))


def _write_notes(out_path: Path, settings: Settings, input_val: str,
                 track: Optional[TrackRow]) -> None:
    notes = [
        f"Source: {input_val}",
        f"Music: {track.title if track else 'none'}",
        f"Music license: {track.license if track else 'none'}",
        f"Music URL: {track.source_url if track else ''}",
        f"Content-ID safe mode: {settings.content_id_safe}",
        f"Transform strength: {settings.transform_strength:.2f}",
        "",
        "If a claim still appears, appeal text:",
        "The audio in this video is a locally generated composition built "
        "from a synthesized chord progression; it is not a recording of any "
        "existing song. The visual is a re-edited trailer montage with "
        "mirrored, zoomed and speed-adjusted footage.",
    ]
    try:
        out_path.with_suffix(".txt").write_text("\n".join(notes),
                                                encoding="utf-8")
    except Exception:
        pass


def run_pipeline(settings, on_progress, should_cancel):
    require_ffmpeg()

    def _check():
        if should_cancel():
            raise Cancelled("Cancelled")

    input_val = (settings.input_path or "").strip()
    is_online = _is_http_url(input_val)

    if is_online and not _YTDLP_OK:
        raise RuntimeError(
            "Online video support requires yt-dlp.\n\n"
            "Install it with:\n    pip install yt-dlp"
        )

    rng = random.Random()
    work = Path(tempfile.mkdtemp(prefix="mtgfast_"))

    safe = bool(settings.content_id_safe)
    music_type = "Generated" if safe else settings.music_type
    music_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    music_future = music_executor.submit(
        _safe_get_track, settings.genre, music_type, safe)

    try:
        on_progress(0.01, "opening source")
        media_source = None
        video_source = None

        if is_online:
            on_progress(0.02, "resolving online video")
            try:
                media_source = extract_media_source(input_val)
            except Exception as e:
                low = input_val.split("?")[0].lower()
                if any(low.endswith(ext) for ext in VIDEO_EXTS):
                    print(f"[url] yt-dlp failed ({e}); using direct stream")
                    media_source = MediaSource(
                        video_url=input_val, duration=0.0, title="")
                else:
                    raise RuntimeError(
                        f"Could not resolve online video:\n{e}") from e
            _check()

            on_progress(0.03, "probing duration")
            duration = (media_source.duration if media_source.duration > 0
                        else probe_duration(media_source.video_url))
            video_source = media_source
        else:
            src = Path(input_val)
            if not src.is_file():
                raise FileNotFoundError(f"Input not found: {src}")

            if src.suffix.lower() in VIDEO_EXTS:
                video_source = src.resolve()
            else:
                on_progress(0.02, "extracting archive")
                extracted = work / "extracted"
                extract_archive(src, extracted)
                video_source, _ = find_media(extracted)

            on_progress(0.03, "probing duration")
            duration = probe_duration(video_source)
        _check()

        card_dur = TITLE_CARD_SECONDS if settings.title.strip() else 0.0
        target_total = max(
            12.0,
            min(180.0, float(settings.duration), duration - 5.0) - card_dur,
        )
        clip_len = min(settings.clip_length, duration / 3)
        _check()

        use_even = settings.speed == "Max Speed"
        if is_online and settings.speed == "Fast":
            use_even = True
            print("[info] URL input: using even sampling (fast).")

        if use_even:
            on_progress(0.10, "even sampling")
            clips = even_clips(duration, target_total, clip_len, rng=rng)
        else:
            on_progress(0.10, "detecting scenes")
            cuts = detect_scene_cuts_fast(
                video_source, settings.scene_threshold,
                on_progress=lambda f, _l: on_progress(
                    0.10 + f * 0.35, "detecting"),
                should_cancel=should_cancel)
            _check()
            on_progress(0.45, "scoring")
            score = build_score_from_cuts(duration, cuts)
            clips = pick_clips_by_scenes(score, duration, target_total,
                                         clip_len, settings.gap, rng=rng)
            if not clips:
                clips = even_clips(duration, target_total, clip_len, rng=rng)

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
                          f"{'generated' if safe else music_type.lower()})")
        try:
            track = music_future.result(timeout=90)
        except Exception as e:
            print(f"[music] unavailable: {e}")
            track = None
        if safe and track is None:
            raise RuntimeError(
                "Content-ID safe mode needs a music track and the local "
                "generator failed. Check that ffmpeg has libmp3lame.")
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
            video_source, clips,
            (Path(track.local_path) if track else None),
            out_path, settings,
            on_progress=lambda f, _l: on_progress(0.70 + f * 0.28, "rendering"),
            should_cancel=should_cancel)
        on_progress(0.99, "verifying")

        try:
            final_len = probe_duration(out_path)
        except Exception:
            final_len = running + card_dur

        _write_notes(out_path, settings, input_val, track)
        on_progress(1.0, "done")
        return Result(out_path, final_len,
                      track.source_url if track else "",
                      track.license if track else "none")
    except Cancelled:
        raise
    finally:
        music_executor.shutdown(wait=False, cancel_futures=True)
        shutil.rmtree(work, ignore_errors=True)


def _safe_get_track(genre, music_type, safe):
    try:
        return get_track(genre, music_type, safe=safe)
    except Exception:
        return None


# ============================================================================
# GUI
# ============================================================================
_GUI_IMPORT_ERROR: Optional[str] = None
try:
    from PySide6.QtCore import QThread, Signal, Qt, QUrl, QPointF
    from PySide6.QtGui import (QFont, QDesktopServices, QKeySequence,
                               QShortcut, QImage, QPainter, QPen, QColor,
                               QPolygonF)
    from PySide6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
        QGridLayout, QLabel, QLineEdit, QPushButton, QComboBox, QSpinBox,
        QSlider, QProgressBar, QTextEdit, QFileDialog, QGroupBox,
        QMessageBox, QSizePolicy, QCheckBox, QFrame, QScrollArea,
    )
    _GUI_OK = True
except ImportError as _e:
    _GUI_IMPORT_ERROR = str(_e)
    _GUI_OK = False


if _GUI_OK:
    UI_ICON_DIR = APP_DIR / "ui"

    # ------------------------------------------------------------------
    # Icons: drawn to PNG at runtime (QSS base64 data-URIs are unreliable)
    # ------------------------------------------------------------------
    def _make_icon(path: Path, kind: str, color: str) -> None:
        img = QImage(24, 24, QImage.Format_ARGB32)
        img.fill(QColor(0, 0, 0, 0))
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing, True)
        pen = QPen(QColor(color))
        pen.setWidthF(3.0)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        p.setPen(pen)
        if kind == "up":
            pts = [(6, 15), (12, 9), (18, 15)]
        elif kind == "down":
            pts = [(6, 9), (12, 15), (18, 9)]
        else:  # check
            pts = [(4, 12), (10, 18), (20, 6)]
        p.drawPolyline(QPolygonF([QPointF(x, y) for x, y in pts]))
        p.end()
        img.save(str(path), "PNG")

    def _ensure_icons() -> dict:
        out = {}
        try:
            UI_ICON_DIR.mkdir(parents=True, exist_ok=True)
        except Exception:
            return {"down": "", "up": "", "check": ""}
        specs = {
            "down": ("chev_down.png", "down", "#aab4c3"),
            "up": ("chev_up.png", "up", "#aab4c3"),
            "check": ("check.png", "check", "#ffffff"),
        }
        for key, (fname, kind, color) in specs.items():
            p = UI_ICON_DIR / fname
            try:
                _make_icon(p, kind, color)
                out[key] = p.as_posix()
            except Exception:
                out[key] = ""
        return out

    # ------------------------------------------------------------------
    # Stylesheet
    # ------------------------------------------------------------------
    _QSS_TEMPLATE = """
    * {
        font-family: 'Segoe UI', 'Inter', 'Noto Sans', 'DejaVu Sans', sans-serif;
        font-size: 13px;
    }
    QWidget { background: #0b0d10; color: #e6e9ef; }
    QMainWindow { background: #0b0d10; }
    QScrollArea { background: #0b0d10; border: none; }

    QLabel { background: transparent; }
    QLabel#appTitle { color: #ffffff; font-size: 24px; font-weight: 700; }
    QLabel#hint { color: #8a94a6; font-size: 12px; }
    QLabel#fieldLabel { color: #b7c0cf; font-weight: 500; }
    QLabel#sliderValue { color: #a8b3c4; font-weight: 600; }
    QLabel#status { color: #7db1ff; font-weight: 600; font-size: 13px; }
    QLabel#chip {
        color: #a8b3c4; background: #1a1e25;
        border: 1px solid #252a33; border-radius: 11px;
        padding: 5px 12px; font-size: 12px;
    }

    QGroupBox {
        border: 1px solid #252a33;
        border-radius: 12px;
        margin-top: 18px;
        padding: 22px 18px 18px 18px;
        font-weight: 600;
        background: #12151a;
    }
    QGroupBox::title {
        subcontrol-origin: margin;
        subcontrol-position: top left;
        left: 14px;
        padding: 0 8px;
        color: #7db1ff;
        background: #12151a;
    }

    QLineEdit, QComboBox, QSpinBox {
        background: #1a1e25;
        border: 1px solid #2d3440;
        border-radius: 8px;
        padding: 6px 10px;
        min-height: 22px;
        selection-background-color: #3b6ecc;
    }
    QLineEdit:hover, QComboBox:hover, QSpinBox:hover { border-color: #3a4150; }
    QLineEdit:focus, QComboBox:focus, QSpinBox:focus {
        border-color: #5b8fe6;
        background: #1e232b;
    }
    QLineEdit:disabled, QComboBox:disabled, QSpinBox:disabled {
        color: #5a6270; background: #161a20;
    }

    QComboBox { padding-right: 36px; }
    QComboBox::drop-down {
        subcontrol-origin: padding;
        subcontrol-position: top right;
        width: 34px;
        border-left: 1px solid #2d3440;
        border-top-right-radius: 7px;
        border-bottom-right-radius: 7px;
        background: #232830;
    }
    QComboBox::down-arrow {
        image: url("@DOWN@");
        width: 12px;
        height: 12px;
    }
    QComboBox QAbstractItemView {
        background: #1a1e25;
        border: 1px solid #2d3440;
        selection-background-color: #3b6ecc;
        selection-color: #ffffff;
        padding: 4px;
        outline: 0;
    }
    QComboBox QAbstractItemView::item { min-height: 26px; padding: 4px 8px; }

    QSpinBox { padding-right: 30px; }
    QSpinBox::up-button {
        subcontrol-origin: border;
        subcontrol-position: top right;
        width: 26px;
        border-left: 1px solid #2d3440;
        border-top-right-radius: 7px;
        background: #232830;
    }
    QSpinBox::down-button {
        subcontrol-origin: border;
        subcontrol-position: bottom right;
        width: 26px;
        border-left: 1px solid #2d3440;
        border-bottom-right-radius: 7px;
        background: #232830;
    }
    QSpinBox::up-button:hover, QSpinBox::down-button:hover { background: #2c323c; }
    QSpinBox::up-arrow {
        image: url("@UP@");
        width: 10px;
        height: 10px;
    }
    QSpinBox::down-arrow {
        image: url("@DOWN@");
        width: 10px;
        height: 10px;
    }

    QPushButton {
        background: #232830;
        border: 1px solid #343b47;
        border-radius: 9px;
        padding: 8px 18px;
        min-height: 20px;
        font-weight: 600;
        color: #d6dbe4;
    }
    QPushButton:hover { background: #2c323c; border-color: #424a58; }
    QPushButton:pressed { background: #1d222a; }
    QPushButton:disabled {
        color: #5a6270; background: #181c22; border-color: #232830;
    }
    QPushButton#primary {
        background: #4a7fd6;
        border-color: #4a7fd6;
        color: #ffffff;
        font-weight: 700;
        padding: 10px 32px;
    }
    QPushButton#primary:hover { background: #5b8fe6; border-color: #5b8fe6; }
    QPushButton#primary:pressed { background: #3b6ecc; }
    QPushButton#primary:disabled {
        background: #2d3a52; border-color: #2d3a52; color: #6b7a94;
    }

    QProgressBar {
        background: #1a1e25;
        border: 1px solid #2d3440;
        border-radius: 9px;
        min-height: 26px;
        max-height: 26px;
        text-align: center;
        color: #e6e9ef;
        font-weight: 600;
        font-size: 12px;
    }
    QProgressBar::chunk {
        border-radius: 8px;
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
            stop:0 #4a7fd6, stop:1 #7db1ff);
    }

    QTextEdit {
        background: #08090c;
        border: 1px solid #252a33;
        border-radius: 8px;
        font-family: 'Cascadia Code', 'Consolas', 'JetBrains Mono', monospace;
        font-size: 12px;
        padding: 8px;
        selection-background-color: #3b6ecc;
    }

    QSlider::groove:horizontal {
        height: 6px;
        background: #252a33;
        border-radius: 3px;
    }
    QSlider::sub-page:horizontal {
        background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
            stop:0 #4a7fd6, stop:1 #7db1ff);
        border-radius: 3px;
    }
    QSlider::handle:horizontal {
        background: #ffffff;
        border: 2px solid #4a7fd6;
        width: 14px;
        height: 14px;
        margin: -6px 0;
        border-radius: 9px;
    }
    QSlider::handle:horizontal:hover { background: #e6f0ff; }

    QCheckBox { color: #cfd4dc; spacing: 10px; background: transparent; }
    QCheckBox::indicator {
        width: 18px;
        height: 18px;
        border-radius: 5px;
        border: 1px solid #3a4250;
        background: #1a1e25;
    }
    QCheckBox::indicator:hover { border-color: #4a7fd6; }
    QCheckBox::indicator:checked {
        background: #4a7fd6;
        border-color: #4a7fd6;
        image: url("@CHECK@");
    }
    QCheckBox:disabled { color: #5a6270; }

    QMessageBox QPushButton { min-width: 80px; }

    QScrollBar:vertical {
        background: transparent;
        width: 10px;
        margin: 0;
    }
    QScrollBar::handle:vertical {
        background: #343b47;
        border-radius: 5px;
        min-height: 24px;
    }
    QScrollBar::handle:vertical:hover { background: #424a58; }
    QScrollBar::add-line, QScrollBar::sub-line { height: 0; }
    QScrollBar::add-page, QScrollBar::sub-page { background: none; }
    """

    def _build_qss(icons: dict) -> str:
        qss = _QSS_TEMPLATE
        for token, key in (("@DOWN@", "down"), ("@UP@", "up"),
                           ("@CHECK@", "check")):
            qss = qss.replace(token, icons.get(key, ""))
        return qss

    # ------------------------------------------------------------------
    # Worker
    # ------------------------------------------------------------------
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
            terminate_current_proc()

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

    # ------------------------------------------------------------------
    # Widget helpers
    # ------------------------------------------------------------------
    def _field_label(text: str) -> QLabel:
        lbl = QLabel(text)
        lbl.setObjectName("fieldLabel")
        return lbl

    def _slider_row(value: int):
        w = QWidget()
        h = QHBoxLayout(w)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(12)
        sl = QSlider(Qt.Horizontal)
        sl.setRange(0, 100)
        sl.setValue(value)
        lbl = QLabel(f"{value}%")
        lbl.setObjectName("sliderValue")
        lbl.setFixedWidth(52)
        lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        sl.valueChanged.connect(lambda v: lbl.setText(f"{v}%"))
        h.addWidget(sl, 1)
        h.addWidget(lbl)
        return w, sl

    def _small_button(text: str, slot) -> QPushButton:
        b = QPushButton(text)
        b.setMinimumHeight(38)
        b.setMinimumWidth(110)
        b.clicked.connect(slot)
        return b

    # ------------------------------------------------------------------
    # Main window
    # ------------------------------------------------------------------
    class MainWindow(QMainWindow):
        def __init__(self):
            super().__init__()
            ensure_dirs()
            self.setWindowTitle("Movie Trailer Generator")
            self.resize(980, 900)
            self.setMinimumSize(840, 640)
            self.setStyleSheet(_build_qss(_ensure_icons()))
            self._worker = None
            self._last_output = None
            self._started_at = 0.0
            self._build_ui(load_settings())
            self._install_shortcuts()

        def _install_shortcuts(self):
            QShortcut(QKeySequence("Ctrl+Return"), self, self._start)
            QShortcut(QKeySequence("Ctrl+Enter"), self, self._start)
            QShortcut(QKeySequence("Escape"), self, self._cancel)
            QShortcut(QKeySequence("Ctrl+O"), self, self._browse_input)
            QShortcut(QKeySequence("Ctrl+P"), self, self._preview)

        # ---------- layout ----------
        def _build_ui(self, s: Settings):
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.NoFrame)
            self.setCentralWidget(scroll)

            content = QWidget()
            scroll.setWidget(content)

            root = QVBoxLayout(content)
            root.setContentsMargins(28, 24, 28, 24)
            root.setSpacing(18)

            root.addLayout(self._build_header())
            root.addWidget(self._build_source_group(s))
            root.addWidget(self._build_options_group(s))
            root.addLayout(self._build_actions())
            root.addLayout(self._build_progress())
            root.addWidget(self._build_log_group(), 1)

            self._on_safe_toggled(self.safe_chk.isChecked())

        def _build_header(self):
            col = QVBoxLayout()
            col.setSpacing(6)

            top = QHBoxLayout()
            top.setSpacing(12)
            title = QLabel("Movie Trailer Generator")
            title.setObjectName("appTitle")
            top.addWidget(title)
            top.addStretch(1)

            hw = detect_hw_encoder()
            hw_text = {"nvenc": "NVENC", "qsv": "QSV",
                       "videotoolbox": "VideoToolbox"}.get(hw, "CPU x264")
            np_text = "NumPy ✓" if _NUMPY_OK else "NumPy ✗"
            ytdlp_text = "yt-dlp ✓" if _YTDLP_OK else "yt-dlp ✗"
            chip = QLabel(f"{hw_text}  ·  {np_text}  ·  {ytdlp_text}")
            chip.setObjectName("chip")
            top.addWidget(chip, 0, Qt.AlignVCenter)

            sub = QLabel(
                "Portrait 9:16 · 1080×1920 · auto music · title card   |   "
                "Ctrl+Enter — Start · Esc — Cancel")
            sub.setObjectName("hint")

            col.addLayout(top)
            col.addWidget(sub)
            return col

        def _build_source_group(self, s: Settings):
            gb = QGroupBox("Source")
            g = QGridLayout(gb)
            g.setHorizontalSpacing(12)
            g.setVerticalSpacing(12)
            g.setColumnMinimumWidth(0, 120)
            g.setColumnStretch(1, 1)

            g.addWidget(_field_label("Movie title"), 0, 0)
            self.title_edit = QLineEdit(s.title)
            self.title_edit.setPlaceholderText(
                "e.g. I'm Still Here || მე ისევ აქ ვარ")
            g.addWidget(self.title_edit, 0, 1, 1, 2)

            g.addWidget(_field_label("Input"), 1, 0)
            self.input_edit = QLineEdit(s.input_path)
            self.input_edit.setPlaceholderText(
                r"C:\Movies\film.mkv  ·  archive.zip  ·  https://…")
            g.addWidget(self.input_edit, 1, 1)
            g.addWidget(_small_button("Browse…", self._browse_input), 1, 2)

            g.addWidget(_field_label("Output folder"), 2, 0)
            self.out_edit = QLineEdit(s.output_dir)
            g.addWidget(self.out_edit, 2, 1)
            g.addWidget(_small_button("Browse…", self._browse_output), 2, 2)
            return gb

        def _build_options_group(self, s: Settings):
            gb = QGroupBox("Options")
            g = QGridLayout(gb)
            g.setHorizontalSpacing(14)
            g.setVerticalSpacing(14)
            g.setColumnMinimumWidth(0, 110)
            g.setColumnMinimumWidth(2, 110)
            g.setColumnStretch(1, 1)
            g.setColumnStretch(3, 1)

            # Row 0: Speed | Genre
            self.speed_combo = QComboBox()
            self.speed_combo.addItems(
                ["Max Speed", "Fast", "Balanced", "Best Quality"])
            self.speed_combo.setCurrentText(s.speed)
            g.addWidget(_field_label("Speed"), 0, 0)
            g.addWidget(self.speed_combo, 0, 1)

            self.genre_combo = QComboBox()
            self.genre_combo.addItems(DEFAULT_GENRES)
            if s.genre in DEFAULT_GENRES:
                self.genre_combo.setCurrentText(s.genre)
            g.addWidget(_field_label("Genre"), 0, 2)
            g.addWidget(self.genre_combo, 0, 3)

            # Row 1: Music type | Duration
            self.music_combo = QComboBox()
            self.music_combo.addItems(
                ["Instrumental", "English Vocal", "Generated"])
            self.music_combo.setCurrentText(s.music_type)
            g.addWidget(_field_label("Music type"), 1, 0)
            g.addWidget(self.music_combo, 1, 1)

            self.duration_spin = QSpinBox()
            self.duration_spin.setRange(20, 180)
            self.duration_spin.setSuffix(" s")
            self.duration_spin.setValue(int(s.duration))
            g.addWidget(_field_label("Duration"), 1, 2)
            g.addWidget(self.duration_spin, 1, 3)

            # Row 2: Music volume (full width)
            vol_row, self.volume_slider = _slider_row(
                int(s.music_volume * 100))
            g.addWidget(_field_label("Music volume"), 2, 0)
            g.addWidget(vol_row, 2, 1, 1, 3)

            # Row 3: Transform (full width)
            ts_row, self.ts_slider = _slider_row(
                int(s.transform_strength * 100))
            g.addWidget(_field_label("Transform"), 3, 0)
            g.addWidget(ts_row, 3, 1, 1, 3)

            # Row 4-5: checkboxes
            self.safe_chk = QCheckBox(
                "Content-ID safe mode — generated score + visual transform")
            self.safe_chk.setChecked(s.content_id_safe)
            self.safe_chk.toggled.connect(self._on_safe_toggled)
            g.addWidget(self.safe_chk, 4, 0, 1, 4)

            self.keep_audio_chk = QCheckBox("Keep original clip audio")
            self.keep_audio_chk.setChecked(s.keep_source_audio)
            g.addWidget(self.keep_audio_chk, 5, 0, 1, 4)
            return gb

        def _build_actions(self):
            row = QHBoxLayout()
            row.setSpacing(12)

            self.start_btn = QPushButton("Start")
            self.start_btn.setObjectName("primary")
            self.start_btn.setMinimumHeight(44)
            self.start_btn.setMinimumWidth(160)
            self.start_btn.clicked.connect(self._start)

            self.cancel_btn = QPushButton("Cancel")
            self.cancel_btn.setMinimumHeight(44)
            self.cancel_btn.setMinimumWidth(110)
            self.cancel_btn.setEnabled(False)
            self.cancel_btn.clicked.connect(self._cancel)

            self.preview_btn = QPushButton("Preview")
            self.preview_btn.setMinimumHeight(44)
            self.preview_btn.setMinimumWidth(110)
            self.preview_btn.setEnabled(False)
            self.preview_btn.clicked.connect(self._preview)

            self.open_btn = QPushButton("Open folder")
            self.open_btn.setMinimumHeight(44)
            self.open_btn.setMinimumWidth(130)
            self.open_btn.clicked.connect(self._open_folder)

            row.addWidget(self.start_btn)
            row.addWidget(self.cancel_btn)
            row.addStretch(1)
            row.addWidget(self.preview_btn)
            row.addWidget(self.open_btn)
            return row

        def _build_progress(self):
            col = QVBoxLayout()
            col.setSpacing(8)

            self.progress = QProgressBar()
            self.progress.setRange(0, 1000)
            self.progress.setValue(0)
            self.progress.setTextVisible(True)
            self.progress.setFormat("%p%")

            self.status = QLabel("Ready")
            self.status.setObjectName("status")

            col.addWidget(self.progress)
            col.addWidget(self.status)
            return col

        def _build_log_group(self):
            gb = QGroupBox("Log")
            v = QVBoxLayout(gb)
            v.setContentsMargins(12, 16, 12, 12)
            self.log_view = QTextEdit()
            self.log_view.setReadOnly(True)
            self.log_view.setPlaceholderText("Log output will appear here…")
            self.log_view.setMinimumHeight(200)
            self.log_view.setSizePolicy(QSizePolicy.Expanding,
                                        QSizePolicy.Expanding)
            v.addWidget(self.log_view)
            return gb

        # ---------- behaviour ----------
        def _on_safe_toggled(self, on: bool):
            self.music_combo.setEnabled(not on)
            if on:
                self.music_combo.setCurrentText("Generated")
            elif self.music_combo.currentText() == "Generated":
                self.music_combo.setCurrentText("Instrumental")

        def _browse_input(self):
            f, _ = QFileDialog.getOpenFileName(
                self, "Select movie or archive", "",
                "Media (*.mp4 *.mkv *.avi *.mov *.webm *.m4v *.ts *.wmv "
                "*.mpg *.mpeg *.zip *.rar *.7z *.tar *.tar.gz *.tgz);;"
                "All files (*)")
            if f:
                self.input_edit.setText(f)

        def _browse_output(self):
            d = QFileDialog.getExistingDirectory(
                self, "Select output folder", self.out_edit.text())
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
                content_id_safe=self.safe_chk.isChecked(),
                keep_source_audio=self.keep_audio_chk.isChecked(),
                source_volume=0.45,
                transform_strength=self.ts_slider.value() / 100.0,
            )

        def _start(self):
            if self._worker and self._worker.isRunning():
                return
            s = self._collect()
            input_val = s.input_path
            is_online = _is_http_url(input_val)

            if is_online:
                if not _YTDLP_OK:
                    QMessageBox.warning(
                        self, "yt-dlp required",
                        "Online video support requires yt-dlp.\n\n"
                        "Install it with:\n    pip install yt-dlp\n\n"
                        "Then restart the app.")
                    return
            elif not input_val or not Path(input_val).is_file():
                QMessageBox.warning(
                    self, "Input required",
                    "Choose an existing movie file / archive,\n"
                    "or paste a video URL (https://...).")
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
            self._started_at = time.time()
            kind = "URL" if is_online else "file"
            safe_tag = " SAFE" if s.content_id_safe else ""
            self._append(
                f"Start: {input_val}  [{kind}, {s.speed}, "
                f"{s.genre}, {s.music_type}, {s.duration}s{safe_tag}]")

            self._worker = PipelineWorker(s)
            self._worker.progress.connect(self._on_progress)
            self._worker.finished_ok.connect(self._on_done)
            self._worker.failed.connect(self._on_error)
            self._worker.cancelled.connect(self._on_cancelled)
            self._worker.start()

        def _cancel(self):
            if self._worker and self._worker.isRunning():
                self._worker.cancel()
                self.cancel_btn.setEnabled(False)
                self.status.setText("Cancelling…")

        def _preview(self):
            if self._last_output and self._last_output.is_file():
                QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(self._last_output)))

        def _open_folder(self):
            folder = self._collect().output_dir
            if Path(folder).is_dir():
                QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

        def _fmt_time(self, seconds: float) -> str:
            seconds = int(max(0, seconds))
            m, s = divmod(seconds, 60)
            if m >= 60:
                h, m = divmod(m, 60)
                return f"{h}h {m:02d}m"
            return f"{m}m {s:02d}s"

        def _on_progress(self, fraction, label):
            pct = int(max(0.0, min(1.0, fraction)) * 1000)
            self.progress.setValue(pct)
            pct_float = pct / 10.0

            extra = ""
            if self._started_at and 0.02 < fraction < 0.99:
                elapsed = time.time() - self._started_at
                if fraction > 0.05:
                    eta = elapsed * (1 - fraction) / max(fraction, 1e-6)
                    extra = f"  ·  ETA {self._fmt_time(eta)}"
            self.status.setText(f"{label}  ·  {pct_float:.0f}%{extra}")

        def _on_done(self, result):
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.preview_btn.setEnabled(True)
            self._last_output = Path(result.output)
            self.progress.setValue(1000)
            self.status.setText(
                f"Done: {result.output.name} ({result.duration:.1f}s)")
            self._append(f"✓ Output: {result.output}")
            self._append(f"  Notes: {Path(result.output).with_suffix('.txt')}")
            if result.music_license == "none":
                self._append("  Note: no music — rendered with source audio only.")
            elif "regardless of license" in result.music_license:
                self._append(f"  Music license: {result.music_license}")
            QMessageBox.information(
                self, "Trailer ready",
                f"Saved to:\n{result.output}\n\n"
                f"Duration: {result.duration:.1f}s")

        def _on_error(self, msg):
            self.start_btn.setEnabled(True)
            self.cancel_btn.setEnabled(False)
            self.status.setText("Failed")
            self._append(f"✗ ERROR: {msg}")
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
            f"Install it with:\n    pip install PySide6 requests yt-dlp numpy\n\n"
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