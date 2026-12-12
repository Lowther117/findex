#!/usr/bin/env python3
"""
findex - local filename + full-text index for Windows.

Commands:
    findex index [ROOT ...]     Build or update the index
    findex watch [ROOT ...]     Live updates: index changes as they happen
    findex find "QUERY"         Everything-style search (content:, C:\\, ext:,
                                before:/older:/size:, !)
    findex search "QUERY"       Full-text search of file contents
    findex name "PATTERN"       Filename search (substring or *wildcard*)
    findex dupes                Duplicate files (name+size, --exact, --near, --images)
    findex stats                Index statistics
    findex vacuum               Compact the database
    findex clear                Delete the index and start fresh
    findex gui                  Open the desktop app (findex_gui.py)

Tools built on the index (each lives in its own module beside this one):
    findex hash                 Hash files for exact duplicates
    findex schedule             Background index refresh (Task Scheduler / launchd)

EVERY file AND folder under the indexed roots is recorded by name, size and
date, so filename search covers the whole drive - like Everything does. Text
extraction on top of that is limited to the types in DOC_EXTS/TEXT_EXTS.

The database lives next to this script as findex.db unless --db is given.
"""

from __future__ import annotations

import argparse
import html
import os
import re
import sqlite3
import sys
import time
import zipfile
import collections
import multiprocessing as _mp
from multiprocessing.connection import wait as _mp_wait


def _hide_child_consoles():
    """Windows: start EVERY child program without a console window.

    The engine runs with no visible console (CREATE_NO_WINDOW from the
    desktop app, pythonw from the scheduler, or a windowed exe in the
    standalone build). A console program it starts - tesseract for OCR,
    or the `cmd /c ver` that Python's own platform module falls back to
    when PyMuPDF asks which OS it is on - then gets a brand-new console
    window of its own, which is what kept flashing up while indexing.
    Patching Popen once here covers our calls and any library's, in the
    engine, its worker processes and the desktop app alike. A caller that
    asks for a console on purpose (CREATE_NEW_CONSOLE, DETACHED_PROCESS)
    keeps it."""
    if os.name != "nt":
        return
    import subprocess
    popen = subprocess.Popen
    if getattr(popen, "_findex_no_window", False):
        return
    base_init = popen.__init__

    def __init__(self, *args, **kwargs):
        if len(args) < 14:             # creationflags not passed by position
            flags = kwargs.get("creationflags") or 0
            if not flags & (0x00000010 | 0x00000008):
                kwargs["creationflags"] = flags | 0x08000000
        base_init(self, *args, **kwargs)

    popen.__init__ = __init__
    popen._findex_no_window = True


_hide_child_consoles()

# ----------------------------------------------------------------------------
# Configuration
# ----------------------------------------------------------------------------

# realpath, not abspath: the folder must work when launched through a
# symlink, a shortcut, or from a drive mounted under a different letter.
def writable(folder):
    """True when a file can actually be created in folder.

    An actual write, not os.access: on Windows os.access reports the ACL and
    cheerfully says yes for folders that virtualisation, Controlled Folder
    Access or an anti-virus policy will then refuse.
    """
    try:
        os.makedirs(folder, exist_ok=True)
        probe = os.path.join(folder, ".findex-write-test")
        with open(probe, "w"):
            pass
    except OSError:
        return False
    try:
        os.remove(probe)     # tidiness, not the test: creating it is the test
    except OSError:
        pass
    return True


def _user_data_dir():
    """Per-user folder used when the app's own folder cannot be written to."""
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    elif sys.platform == "darwin":
        base = os.path.join(os.path.expanduser("~"), "Library",
                            "Application Support")
    else:
        base = (os.environ.get("XDG_DATA_HOME")
                or os.path.join(os.path.expanduser("~"), ".local", "share"))
    return os.path.join(base, "findex")


def _app_dir():
    """The folder findex treats as its own - where the index and settings live.

    Normally that is the folder holding the scripts. In a standalone build it
    is the folder holding the exe. On macOS the executable sits three levels
    down inside findex.app, and anything written inside a bundle invalidates
    its code signature (the next launch is then killed by Gatekeeper), so the
    folder *containing* findex.app is used instead.

    A standalone build can end up somewhere it may not write - Program Files,
    a network share, a folder an anti-virus policy protects. Rather than dying
    at the first write with a permission error, it falls back to the usual
    per-user data folder for the platform.
    """
    if not getattr(sys, "frozen", False):
        return os.path.dirname(os.path.realpath(__file__))
    exe_dir = os.path.dirname(os.path.realpath(sys.executable))
    parts = exe_dir.split(os.sep)
    if (sys.platform == "darwin" and len(parts) >= 3
            and parts[-1] == "MacOS" and parts[-2] == "Contents"
            and parts[-3].endswith(".app")):
        exe_dir = os.path.dirname(os.path.dirname(os.path.dirname(exe_dir)))
    if writable(exe_dir):
        return exe_dir
    fallback = _user_data_dir()
    return fallback if writable(fallback) else exe_dir


HERE = _app_dir()
DEFAULT_DB = os.path.join(HERE, "findex.db")

# Per-file cap on extracted text. 400k chars is roughly a 150-page book.
MAX_TEXT_CHARS = 400000

# Files larger than this are recorded by name but their contents not opened.
MAX_FILE_BYTES = 300 * 1024 * 1024

# Extraction tasks dispatched to the worker pool per batch. Keeps memory flat.
CHUNK = 4000

# Name-only records written per transaction.
NAME_CHUNK = 8000

# OCR of scanned PDFs and of image files (opt-in via --ocr): pages are
# rendered and read with the OS's own engine or tesseract. Capped in pages
# and in time (OCR_FILE_BUDGET) so one huge scan cannot stall the run.
OCR_MAX_PAGES = 20
OCR_MAX_SIDE = 2500      # an image is shrunk to this many px on its longest
                         # side before OCR - plenty for text, kind to the engine
OCR_MIN_SIDE = 64        # anything smaller is an icon or a button, not a page
OCR_ENABLED = os.environ.get("FINDEX_OCR") == "1"
# Stored in the error column of an ok/empty row read with OCR on (the column
# is only ever shown for status='error' rows).
OCR_MARK = "ocr"

DOC_EXTS = {".pdf", ".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm", ".rtf",
            ".epub", ".odt", ".ods", ".odp",     # ebooks + LibreOffice
            ".doc", ".xls", ".ppt",              # pre-2007 Office (best effort)
            ".eml",                              # saved emails
            ".zip", ".cbz"}                      # archives: member names
MSG_EXTS = {".msg"}                              # Outlook (needs extract-msg)
AUDIO_EXTS = {".mp3", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".opus",
              ".wma", ".wav", ".aiff", ".mp4", ".m4v", ".mov"}  # tags (mutagen)
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif",
              ".webp", ".heic", ".heif"}       # OCR (only with --ocr)
TEXT_EXTS = {
    ".txt", ".md", ".csv", ".tsv", ".log", ".json", ".xml", ".html", ".htm",
    ".ini", ".cfg", ".conf", ".yml", ".yaml", ".py", ".js", ".ts", ".css",
    ".c", ".h", ".cpp", ".cs", ".java", ".sql", ".ps1", ".bat", ".cmd", ".sh",
}
INDEXABLE = DOC_EXTS | TEXT_EXTS | MSG_EXTS | AUDIO_EXTS

# Type groups - "images" covers every extension in the family. Used by the
# app's Type dropdown.
TYPE_GROUPS = {
    "images": [".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif",
               ".tiff", ".heic", ".heif", ".svg", ".ico", ".raw", ".cr2",
               ".nef", ".arw", ".dng", ".psd"],
    "videos": [".mp4", ".mkv", ".avi", ".mov", ".wmv", ".m4v", ".webm",
               ".flv", ".mpg", ".mpeg", ".ts", ".3gp", ".vob"],
    "audio": [".mp3", ".m4a", ".m4b", ".aac", ".flac", ".ogg", ".opus",
              ".wma", ".wav", ".aiff", ".mid", ".midi"],
    "documents": [".pdf", ".doc", ".docx", ".docm", ".xls", ".xlsx", ".xlsm",
                  ".ppt", ".pptx", ".pptm", ".odt", ".ods", ".odp", ".rtf",
                  ".txt", ".md", ".epub", ".pages", ".numbers", ".key",
                  ".csv"],
    "compressed": [".zip", ".rar", ".7z", ".gz", ".bz2", ".xz", ".tar",
                   ".cbz", ".cbr", ".iso", ".dmg"],
    "code": [".py", ".js", ".ts", ".html", ".htm", ".css", ".c", ".h",
             ".cpp", ".cs", ".java", ".sql", ".sh", ".bat", ".cmd", ".ps1",
             ".json", ".xml", ".yml", ".yaml", ".ini", ".cfg", ".lua",
             ".gd"],
    "programs": [".exe", ".msi", ".app", ".dll", ".apk", ".deb", ".pkg"],
    "emails": [".eml", ".msg"],
}

SKIP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata",
    "$recycle.bin", "system volume information", "recovery", "perflogs",
    "node_modules", "__pycache__", ".git", ".svn", ".hg", ".venv", "venv",
    ".venv-win", ".venv-mac", ".venv-linux",
    "env", "site-packages", "appdata", ".cache", ".gradle", ".nuget",
    "windowsapps", "msocache",
}

# Windows file attributes for OneDrive / cloud placeholder files.
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
CLOUD_MASK = (FILE_ATTRIBUTE_OFFLINE
              | FILE_ATTRIBUTE_RECALL_ON_OPEN
              | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS)

# Libraries bundled inside the folder: pure-Python components ship with the
# app in vendor/, so a fresh clone needs no installs for tags or .msg files.
# In a frozen build these are compiled in by PyInstaller, and HERE is a
# user folder that may hold anything, so vendor/ is only consulted when
# running from source.
if not getattr(sys, "frozen", False):
    _VENDOR = os.path.join(os.path.dirname(os.path.realpath(__file__)), "vendor")
    if os.path.isdir(_VENDOR) and _VENDOR not in sys.path:
        sys.path.insert(0, _VENDOR)

try:
    import pymupdf as fitz             # modern import name - no warning
    HAVE_FITZ = True
except ImportError:
    try:
        import fitz                    # older PyMuPDF releases
        HAVE_FITZ = True
    except ImportError:
        HAVE_FITZ = False

if HAVE_FITZ:
    try:    # corrupt PDFs otherwise spam stderr with raw "MuPDF error" lines;
            # real failures are still raised and recorded per file
        fitz.TOOLS.mupdf_display_errors(False)
        fitz.TOOLS.mupdf_display_warnings(False)
    except Exception:
        pass

try:
    import mutagen                     # audio/video tags (optional)
    HAVE_MUTAGEN = True
except ImportError:
    HAVE_MUTAGEN = False

try:
    import extract_msg                 # Outlook .msg (optional)
    HAVE_MSG = True
except ImportError:
    HAVE_MSG = False

try:
    import findex_volumes              # drives whose letter / mount moved
except ImportError:
    findex_volumes = None


def can_extract(ext):
    """Is content extraction possible for this type on this machine?
    Types whose optional library is missing simply stay name-only."""
    if ext in MSG_EXTS:
        return HAVE_MSG
    if ext in AUDIO_EXTS:
        return HAVE_MUTAGEN
    if ext in IMAGE_EXTS:
        # Pictures have no text to extract - unless OCR is on, in which case
        # a photo of a letter or a screenshot is as searchable as a scan.
        # With it off they stay name-only, exactly as before.
        return HAVE_FITZ and OCR_ENABLED
    return ext in DOC_EXTS or ext in TEXT_EXTS


# ----------------------------------------------------------------------------
# Path helpers
# ----------------------------------------------------------------------------

def lp(path):
    """Prefix long Windows paths so they survive the 260-character limit.

    Every filesystem call findex makes goes through this - the walk, every
    extractor, the watcher's stats - because the limit is enforced per
    call, and a single unprefixed one deep in a tree silently loses the file.
    Python itself declares long-path support, but a frozen exe's bootloader
    does not, so the prefix is the only thing that works everywhere.
    """
    if os.name != "nt" or len(path) < 240 or path.startswith("\\\\?\\"):
        return path
    if path.startswith("\\\\"):
        return "\\\\?\\UNC\\" + path[2:]
    return "\\\\?\\" + path


def downloads_dir():
    """The user's Downloads folder - the place anything findex writes FOR
    the user goes unless told otherwise. On Windows the real one is asked
    of the shell (it can be moved); elsewhere ~/Downloads; the home folder
    if there is no such thing."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            FOLDERID_Downloads = ctypes.c_char_p(  # noqa: N806
                b"\x90\xe2\x4d\x37\x3f\x12\x65\x45"
                b"\x91\x64\x39\xc4\x92\x5e\x46\x7b")
            out = ctypes.c_wchar_p()
            shell32 = ctypes.windll.shell32
            shell32.SHGetKnownFolderPath.argtypes = [
                ctypes.c_char_p, wintypes.DWORD, wintypes.HANDLE,
                ctypes.POINTER(ctypes.c_wchar_p)]
            if shell32.SHGetKnownFolderPath(FOLDERID_Downloads, 0, None,
                                            ctypes.byref(out)) == 0:
                path = out.value
                ctypes.windll.ole32.CoTaskMemFree(out)
                if path and os.path.isdir(path):
                    return path
        except Exception:
            pass
    home = os.path.expanduser("~")
    cand = os.path.join(home, "Downloads")
    return cand if os.path.isdir(cand) else home


def default_save_dir(save_dir=None):
    """Where copies, moves and any other user output default to: the folder
    chosen under File > Default save folder... (settings key "save_dir",
    read from findex_gui.json when not passed in) if it still exists,
    otherwise the Downloads folder."""
    if save_dir is None:
        try:
            import json
            with open(os.path.join(HERE, "findex_gui.json"),
                      encoding="utf-8") as fh:
                save_dir = json.load(fh).get("save_dir")
        except (OSError, ValueError, AttributeError):
            save_dir = None
    if save_dir:
        if not os.path.isabs(save_dir):
            save_dir = os.path.normpath(os.path.join(HERE, save_dir))
        if os.path.isdir(save_dir):
            return save_dir
    return downloads_dir()


def like_escape(text):
    """Make a literal string safe inside a LIKE pattern (pair it with
    ESCAPE '!'). '_' and '%' are wildcards to LIKE, so an unescaped scope or
    delete for  D:\\my_docs  would also hit  D:\\myXdocs."""
    return text.replace("!", "!!").replace("%", "!%").replace("_", "!_")


# ----------------------------------------------------------------------------
# Text extraction (runs inside worker processes)
# ----------------------------------------------------------------------------

_TAG = re.compile(rb"<[^>]+>")
_WS = re.compile(r"[ \t\r\f\v\u00a0]+")
_NL = re.compile(r"\n{3,}")


# Word, PowerPoint and Excel cut a word into several "runs" whenever the
# formatting, the spell-check state or an edit boundary changes part-way
# through it: "Hello" is stored as <w:t>Hel</w:t>...<w:t>lo</w:t>. Turning
# every tag into a space then indexed "Hel lo" and a search for the word
# missed the file. So two text runs with nothing but tags between them are
# stitched together first - unless one of those tags is a real break (end of
# paragraph or table cell, tab, line break, the next Excel string).
_RUN_GAP = re.compile(rb"</((?:w:|a:)?)t>((?:<[^>]+>)*?)<\1t(?:\s[^>]*)?>")
_RUN_SEP = re.compile(
    rb"</(?:w:|a:)?p>|<(?:w:|a:)p[ >]|</(?:w:|a:)tc>"
    rb"|<(?:w:|a:)(?:tab|br|cr|noBreakHyphen|ptab)\b"
    rb"|</si>|</is>|<rPh\b")
# OpenDocument keeps the text between the tags instead, so there it is the
# inline tags themselves that must vanish rather than become a space.
_ODF_INLINE = re.compile(rb"</?text:(?:span|a)(?:\s[^>]*)?>")
_HTML_INLINE = re.compile(
    rb"</?(?:span|b|i|em|strong|u|sub|sup|small|font|mark)(?:\s[^>]*)?>", re.I)
_ODF_SPACE = re.compile(rb"<text:s(?:\s[^>]*)?/>")


def _join_runs(data):
    if b"</w:t>" in data or b"</a:t>" in data or b"</t>" in data:
        data = _RUN_GAP.sub(
            lambda m: m.group(0) if _RUN_SEP.search(m.group(2)) else b"", data)
    if b"<span" in data or b"</em>" in data or b"</i>" in data or b"</b>" in data:
        data = _HTML_INLINE.sub(b"", data)       # EPUB: <span class="dropcap">T</span>he
    if b"<text:" in data:
        data = _ODF_SPACE.sub(b" ", data)
        data = _ODF_INLINE.sub(b"", data)
    return data


def _xml_text(data):
    """Strip XML tags, keeping paragraph breaks where the format marks them."""
    data = _join_runs(data)
    data = data.replace(b"</w:p>", b"\n</w:p>")
    data = data.replace(b"</a:p>", b"\n</a:p>")
    data = data.replace(b"</text:p>", b"\n</text:p>")
    data = data.replace(b"</p>", b"\n</p>")
    data = data.replace(b"<w:br/>", b"\n")
    txt = _TAG.sub(b" ", data).decode("utf-8", "ignore")
    return html.unescape(txt)


# Bump when an extractor gets better at the SAME bytes, and list the types it
# affects: the next full index run re-reads those once, unchanged or not.
#   2 - Office/OpenDocument/EPUB words split across formatting runs are joined
EXTRACT_VERSION = 2
REEXTRACT_EXTS = frozenset((".docx", ".docm", ".xlsx", ".xlsm", ".pptx", ".pptm",
                            ".odt", ".ods", ".odp", ".epub"))


# Cap on the bytes inflated from any one member of a zip-based document. A
# few MB of zip can declare gigabytes of XML; reading it whole took a worker
# (and with a full pool, the machine) out of memory.
MAX_PART_BYTES = 32 * 1024 * 1024


def _zread(z, name):
    with z.open(name) as fh:
        return fh.read(MAX_PART_BYTES)


def _zip_parts(path, wanted):
    """Pull the named XML parts out of an OOXML package and flatten to text."""
    out = []
    total = 0
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if wanted(n)]
        names.sort(key=lambda n: (len(n), n))
        for n in names:
            chunk = _xml_text(_zread(z, n))
            out.append(chunk)
            total += len(chunk)
            if total > MAX_TEXT_CHARS:
                break
    return "\n".join(out)


def _tesseract_bin():
    """Locate tesseract. Apps launched from Finder get a bare PATH, so the
    usual install locations are checked as well."""
    import shutil
    found = shutil.which("tesseract")
    if found:
        return found
    for cand in ("/opt/homebrew/bin/tesseract", "/usr/local/bin/tesseract",
                 r"C:\Program Files\Tesseract-OCR\tesseract.exe",
                 r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"):
        if os.path.exists(cand):
            return cand
    return ""


def _ocr_vision(png):
    """macOS: Apple's Vision OCR, built into the operating system."""
    if sys.platform != "darwin":
        return None
    try:
        import Vision
        from Foundation import NSData
    except ImportError:
        return None
    data = NSData.dataWithBytes_length_(png, len(png))
    handler = Vision.VNImageRequestHandler.alloc().initWithData_options_(
        data, None)
    request = Vision.VNRecognizeTextRequest.alloc().init()
    try:
        request.setRecognitionLevel_(
            Vision.VNRequestTextRecognitionLevelAccurate)
        request.setUsesLanguageCorrection_(True)
    except Exception:
        pass
    ok = handler.performRequests_error_([request], None)
    if isinstance(ok, tuple):
        ok = ok[0]
    if not ok:
        return None                    # the engine failed, not the page
    out = []
    for obs in (request.results() or []):
        cands = obs.topCandidates_(1)
        if cands and len(cands):
            out.append(str(cands[0].string()))
    return "\n".join(out)             # "" = it looked and the page is blank


def _ocr_windows(png):
    """Windows 10/11: the OCR engine built into the operating system.
    Reached through the maintained winrt-* packages, or the older winsdk
    package when that happens to be installed."""
    if os.name != "nt":
        return None
    try:
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import (DataWriter,
                                                   InMemoryRandomAccessStream)
    except ImportError:
        try:
            from winsdk.windows.graphics.imaging import BitmapDecoder
            from winsdk.windows.media.ocr import OcrEngine
            from winsdk.windows.storage.streams import (
                DataWriter, InMemoryRandomAccessStream)
        except ImportError:
            return None
    import asyncio

    async def _run():
        stream = InMemoryRandomAccessStream()
        writer = DataWriter(stream.get_output_stream_at(0))
        writer.write_bytes(png)
        await writer.store_async()
        await writer.flush_async()
        stream.seek(0)
        decoder = await BitmapDecoder.create_async(stream)
        bitmap = await decoder.get_software_bitmap_async()
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            return None                # no OCR language pack installed
        result = await engine.recognize_async(bitmap)
        return "\n".join(line.text for line in result.lines)

    try:
        return asyncio.run(_run())     # "" = it looked and the page is blank
    except Exception:
        return None


_TESS_BROKEN = None     # once tesseract has failed to run, why - per worker


def _tess_give_up(reason):
    """Record that tesseract is unusable and say so - once per worker, on
    stderr, which the desktop app shows in its Output pane. Without this a
    broken install fails silently on every page, or surfaces as a bare
    Windows error code with the actual message thrown away."""
    global _TESS_BROKEN
    if _TESS_BROKEN is None:
        _TESS_BROKEN = reason
        try:
            sys.stderr.write("ocr: tesseract unusable, not retrying - {}\n"
                             .format(reason))
        except Exception:
            pass


def _ocr_tesseract(png):
    """Fallback: the tesseract program, when installed."""
    import subprocess
    if _TESS_BROKEN:
        return None
    tess = _tesseract_bin()
    if not tess:
        return None
    try:
        r = subprocess.run([tess, "stdin", "stdout", "--psm", "3"],
                           input=png, capture_output=True, timeout=120,
                           **({"creationflags": 0x08000000}    # no window
                              if os.name == "nt" else {}))
    except subprocess.TimeoutExpired:
        return None                    # one slow page; the engine is fine
    except OSError as exc:
        # A closed pipe (WinError 232, "the pipe is being closed") means
        # tesseract exited before it had read the image - it will do the
        # same on every page, so stop after the first.
        _tess_give_up("could not run it: {}".format(exc))
        return None
    except Exception as exc:                                   # noqa: BLE001
        _tess_give_up("{}: {}".format(type(exc).__name__, exc))
        return None
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", "ignore").strip().splitlines()
        _tess_give_up("exit {} - {}".format(
            r.returncode, err[-1] if err else "no message"))
        return None
    return r.stdout.decode("utf-8", "ignore")


def _ocr_png(png):
    """Read the text in one page image, using whichever engine works here:
    the OS's own OCR first, tesseract as a fallback.

    Each engine answers one of three ways: None - it cannot run here (not
    this platform, not installed, broken), so try the next; "" - it ran and
    the page is blank, so stop; or the text. The distinction matters: with
    None and "" treated alike, every blank page in a scan was pushed
    through all three engines in turn, and tesseract - last in line, and
    often not even wanted - got to complain about each one."""
    for backend in (_ocr_vision, _ocr_windows, _ocr_tesseract):
        try:
            text = backend(png)
        except Exception:                                      # noqa: BLE001
            text = None
        if text is None:
            continue
        return text
    return ""


def have_ocr_backend():
    """Is ANY OCR engine available on this machine?"""
    if sys.platform == "darwin":
        try:
            import Vision                      # noqa: F401
            return True
        except ImportError:
            pass
    if os.name == "nt":
        for mod in ("winrt.windows.media.ocr", "winsdk.windows.media.ocr"):
            try:
                __import__(mod)
                return True
            except Exception:
                pass
    return bool(_tesseract_bin())



def _fitz_open(path):
    """MuPDF opens files by name itself. Should it refuse a \\\\?\\-prefixed
    path, read the bytes here - Python has no trouble with the prefix - and
    hand them over instead."""
    try:
        return fitz.open(path)
    except Exception:                                          # noqa: BLE001
        if not path.startswith("\\\\?\\"):
            raise
    with open(path, "rb") as fh:
        data = fh.read()
    # MuPDF picks the parser from the name it is given; a stream has none,
    # so the extension says what the bytes are (PDF, or an image format).
    return fitz.open(stream=data,
                     filetype=os.path.splitext(path)[1].lstrip(".").lower()
                     or "pdf")


def _pdf_ocr(path):
    """Render the first OCR_MAX_PAGES pages and read them with the best
    available OCR engine."""
    out = []
    t0 = time.time()
    with _fitz_open(path) as doc:
        for i, page in enumerate(doc):
            if i >= OCR_MAX_PAGES or time.time() - t0 > OCR_FILE_BUDGET:
                break
            png = page.get_pixmap(dpi=150).tobytes("png")
            text = _ocr_png(png)
            if text:
                out.append(text)
    return "\n".join(out)


def _pdf(path):
    if not HAVE_FITZ:
        raise RuntimeError("PyMuPDF not installed - run: pip install pymupdf")
    out = []
    total = 0
    with _fitz_open(path) as doc:
        if doc.needs_pass:
            raise RuntimeError("password protected")
        for page in doc:
            t = page.get_text("text")
            out.append(t)
            total += len(t)
            if total > MAX_TEXT_CHARS:
                break
    text = "\n".join(out)
    # A "PDF" with almost no text layer is a scan: OCR it if enabled.
    # Whatever real text existed is kept and the OCR result added to it.
    if OCR_ENABLED and len(text.strip()) < 100:
        ocr = _pdf_ocr(path)
        if ocr.strip():
            text = (text + "\n" + ocr).strip()
    return text


# Formats MuPDF is not built for: a picture it cannot open is not a broken
# file, it just stays name-only (not recorded as "unreadable"). WebP and HEIC/HEIF are the usual ones; the phrases catch
# any other "no decoder for this" answer, in either PyMuPDF generation.
_IMAGE_UNSUPPORTED_EXTS = (".webp", ".heic", ".heif")
_IMAGE_UNSUPPORTED_MSGS = ("document handler", "unknown file type",
                           "unrecognized file type", "not supported",
                           "unsupported")


def _image_px(data):
    """(width, height) in PIXELS of an image's first frame, read from its
    header, or None when that cannot be told. Needed because MuPDF sizes
    an image's page in points - pixels * 72 / the dpi in its metadata (96
    when there is none) - so rendering at scale 1 returns a 300-dpi scan at
    a quarter of its pixels, which is not what OCR wants."""
    prof = getattr(fitz, "image_profile", None)
    if prof is None:
        return None
    try:
        info = prof(data) or {}
        w, h = int(info.get("width") or 0), int(info.get("height") or 0)
    except Exception:                                          # noqa: BLE001
        return None
    return (w, h) if w > 0 and h > 0 else None


def _image_unsupported(path, exc):
    """Did opening `path` fail because MuPDF has no decoder for the format
    (as opposed to the file being damaged)?"""
    if os.path.splitext(path)[1].lower() in _IMAGE_UNSUPPORTED_EXTS:
        return True
    msg = str(exc).lower()
    return any(m in msg for m in _IMAGE_UNSUPPORTED_MSGS)


def _image_pages(path, max_side=OCR_MAX_SIDE, max_pages=OCR_MAX_PAGES):
    """Render an image file to PNG bytes for OCR, one item per frame (a
    multi-page TIFF is several; a photo is one). MuPDF opens the common
    image formats as one-page documents, so this is the PDF path with a
    different file behind it. Each frame is rendered at its own pixel size
    (see _image_px), then the longest side is capped at max_side - OCR
    engines are no better on a 6000 px photo than on 2500, only slower.
    Frames under OCR_MIN_SIDE on either side (icons, buttons, tracking
    pixels) are left out: there is nothing to read on them."""
    out = []
    px = None
    try:
        with open(path, "rb") as fh:
            px = _image_px(fh.read())
    except OSError:
        pass
    native = None       # points -> the image's own pixels (dpi / 72)
    with _fitz_open(path) as doc:
        for i, page in enumerate(doc):
            if i >= max_pages:
                break
            w, h = page.rect.width, page.rect.height
            if w < 1 or h < 1:
                continue
            if native is None:
                # from the first frame's header; the frames of a TIFF share
                # a dpi. 1.0 when the header could not be read - MuPDF's
                # 96-dpi default, near enough
                native = (float(max(px)) / max(w, h)) if px else 1.0
            pw, ph = w * native, h * native
            if pw < OCR_MIN_SIDE or ph < OCR_MIN_SIDE:
                continue
            scale = native * min(1.0, float(max_side) / max(pw, ph))
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False)
            out.append(pix.tobytes("png"))
    return out


def _image(path):
    """OCR an image file. Only reached with --ocr on (see can_extract)."""
    if not HAVE_FITZ:
        raise RuntimeError("PyMuPDF not installed - run: pip install pymupdf")
    try:
        pages = _image_pages(path)
    except Exception as exc:                                   # noqa: BLE001
        # A format this MuPDF has no decoder for (WebP, HEIC/HEIF...) is
        # not a broken file: it simply stays name-only. Anything else that
        # fails to open really is damaged.
        if _image_unsupported(path, exc):
            return ""
        raise
    out = []
    t0 = time.time()
    for png in pages:
        if time.time() - t0 > OCR_FILE_BUDGET:
            break                      # the rest of a huge multi-page scan
        text = _ocr_png(png)
        if text:
            out.append(text)
    return "\n".join(out)


def _epub(path):
    def wanted(n):
        return n.lower().endswith((".xhtml", ".html", ".htm", ".opf"))
    return _zip_parts(path, wanted)


def _odf(path):
    def wanted(n):
        return n in ("content.xml", "meta.xml")
    return _zip_parts(path, wanted)


_ANSI_RUN = re.compile(rb"[\x20-\x7e]{4,}")
_WIDE_RUN = re.compile(rb"(?:[\x20-\x7e]\x00){4,}")
_WORDY = re.compile(r"[A-Za-z]{3,}")


def _legacy_office(path):
    """Best-effort text scrape of binary .doc/.xls/.ppt - readable words come
    out, formatting junk is filtered. Good enough for search."""
    with open(path, "rb") as fh:
        raw = fh.read(MAX_TEXT_CHARS * 8)
    out = []
    for m in _WIDE_RUN.finditer(raw):
        s = m.group().decode("utf-16-le", "ignore")
        if _WORDY.search(s):
            out.append(s)
    for m in _ANSI_RUN.finditer(raw):
        s = m.group().decode("cp1252", "ignore")
        if _WORDY.search(s):
            out.append(s)
    return "\n".join(out)


def _eml(path):
    import email
    from email import policy
    with open(path, "rb") as fh:
        msg = email.message_from_binary_file(fh, policy=policy.default)
    out = ["{}: {}".format(h, msg.get(h)) for h in
           ("From", "To", "Cc", "Subject", "Date") if msg.get(h)]
    body = msg.get_body(preferencelist=("plain", "html"))
    if body is not None:
        try:
            content = body.get_content()
        except Exception:
            content = ""
        if body.get_content_type() == "text/html":
            content = _TAG.sub(b" ", content.encode("utf-8", "ignore")
                               ).decode("utf-8", "ignore")
            content = html.unescape(content)
        out.append(content)
    return "\n".join(out)


def _msgfile(path):
    if not HAVE_MSG:
        raise RuntimeError("extract-msg not installed - pip install extract-msg")
    m = extract_msg.Message(path)
    try:
        parts = (m.sender, m.to, m.subject,
                 str(m.date) if m.date else None, m.body)
        return "\n".join(p for p in parts if p)
    finally:
        try:
            m.close()
        except Exception:
            pass


def _audio(path):
    if not HAVE_MUTAGEN:
        raise RuntimeError("mutagen not installed - pip install mutagen")
    m = mutagen.File(path, easy=True)
    if m is None or not getattr(m, "tags", None):
        return ""
    out = []
    for key in ("title", "artist", "albumartist", "album", "genre", "date",
                "composer", "comment", "tracknumber"):
        try:
            values = m.tags.get(key) or []
        except Exception:
            values = []
        for v in values:
            out.append("{}: {}".format(key, v))
    return "\n".join(out)


def _zipnames(path):
    """The file names inside an archive, so you can find which zip holds a
    file without opening anything."""
    with zipfile.ZipFile(path) as z:
        return "\n".join(z.namelist()[:20000])


def _docx(path):
    def wanted(n):
        return (n in ("word/document.xml", "word/footnotes.xml",
                      "word/endnotes.xml", "word/comments.xml")
                or n.startswith("word/header")
                or n.startswith("word/footer"))
    return _zip_parts(path, wanted)


_XL_INLINE = re.compile(rb"<is>(.*?)</is>", re.S)


def _xlsx(path):
    # The shared string table, not the sheet XML: sheets are mostly numeric
    # cell values and shared-string indices, which would poison the index
    # with noise digits. Inline-string cells (t="inlineStr" - what openpyxl,
    # pandas and Google Sheets exports write) never reach sharedStrings.xml,
    # so those are picked out of the sheets by their <is> wrapper.
    def wanted(n):
        return n == "xl/sharedStrings.xml" or n.startswith("xl/comments")
    out = [_zip_parts(path, wanted)]
    total = len(out[0])
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist()
                 if n.startswith("xl/worksheets/sheet") and n.endswith(".xml")]
        names.sort(key=lambda n: (len(n), n))
        for n in names:
            if total > MAX_TEXT_CHARS:
                break
            for m in _XL_INLINE.finditer(_zread(z, n)):
                chunk = _xml_text(m.group(1))
                out.append(chunk)
                total += len(chunk)
    return "\n".join(p for p in out if p)


def _pptx(path):
    def wanted(n):
        return ((n.startswith("ppt/slides/slide") and n.endswith(".xml"))
                or (n.startswith("ppt/notesSlides/") and n.endswith(".xml")))
    return _zip_parts(path, wanted)


_RTF_HEX = re.compile(r"\\'([0-9a-fA-F]{2})")
_RTF_CTRL = re.compile(r"\\[a-zA-Z]+-?\d* ?")
_RTF_BRACE = re.compile(r"[{}]")
_RTF_CPG = re.compile(r"\\ansicpg(\d+)")
# \uN is a UTF-16 unit as a signed decimal, followed by one fallback
# character for readers without Unicode (\uc1, the default) - dropped here.
_RTF_UNI = re.compile(r"\\u(-?\d+) ?(?:\\'[0-9a-fA-F]{2}|[^\\{}])?")
_RTF_UNI0 = re.compile(r"\\u(-?\d+) ?")


def _rtf(path):
    with open(path, "rb") as fh:
        raw = fh.read(MAX_TEXT_CHARS * 4).decode("latin-1", "ignore")
    # \'e9 is a byte in the document's code page (\ansicpg, else 1252)
    m = _RTF_CPG.search(raw[:2000])
    codepage = "cp" + m.group(1) if m else "cp1252"
    try:
        b"a".decode(codepage)
    except LookupError:
        codepage = "cp1252"
    raw = _RTF_HEX.sub(
        lambda h: bytes([int(h.group(1), 16)]).decode(codepage, "ignore"), raw)
    uni = _RTF_UNI0 if "\\uc0" in raw else _RTF_UNI
    raw = uni.sub(lambda u: chr(int(u.group(1)) % 65536), raw)
    raw = _RTF_CTRL.sub(" ", raw)
    raw = _RTF_BRACE.sub(" ", raw)
    # characters beyond U+FFFF arrive as two \uN halves: join them
    return raw.encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def _plain(path):
    with open(path, "rb") as fh:
        raw = fh.read(MAX_TEXT_CHARS * 4)
    if raw.startswith(b"\xff\xfe") or raw.startswith(b"\xfe\xff"):
        return raw.decode("utf-16", "ignore")
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw[3:].decode("utf-8", "ignore")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        if exc.reason == "unexpected end of data" \
                and len(raw) == MAX_TEXT_CHARS * 4:
            # valid UTF-8, a character cut in two by the read cap
            return raw.decode("utf-8", "ignore")
    # not UTF-8: the usual Windows legacy encoding (cafe with an acute
    # accent saved by Notepad, older Office exports)
    return raw.decode("cp1252", "ignore")


_SCRIPT_STYLE = re.compile(rb"<(script|style)\b.*?</\1\s*>", re.S | re.I)


def _html(path):
    """A web page as its words: tags, scripts and styles dropped, entities
    decoded - the same flattening EPUB chapters get."""
    data = _plain(path).encode("utf-8")
    return _xml_text(_SCRIPT_STYLE.sub(b" ", data))


def _clean(text):
    text = _WS.sub(" ", text)
    text = _NL.sub("\n\n", text)
    return text.strip()


def extract_one(path):
    """Worker entry point. Returns (path, status, error, text)."""
    ext = os.path.splitext(path)[1].lower()
    p = lp(path)
    try:
        if ext == ".pdf":
            text = _pdf(p)
        elif ext in (".docx", ".docm"):
            text = _docx(p)
        elif ext in (".xlsx", ".xlsm"):
            text = _xlsx(p)
        elif ext in (".pptx", ".pptm"):
            text = _pptx(p)
        elif ext == ".rtf":
            text = _rtf(p)
        elif ext == ".epub":
            text = _epub(p)
        elif ext in (".odt", ".ods", ".odp"):
            text = _odf(p)
        elif ext in (".doc", ".xls", ".ppt"):
            text = _legacy_office(p)
        elif ext == ".eml":
            text = _eml(p)
        elif ext == ".msg":
            text = _msgfile(p)
        elif ext in (".zip", ".cbz"):
            text = _zipnames(p)
        elif ext in AUDIO_EXTS:
            text = _audio(p)
        elif ext in IMAGE_EXTS:
            text = _image(p)
        elif ext in (".html", ".htm"):
            text = _html(p)
        else:
            text = _plain(p)
    except Exception as exc:
        return path, "error", (type(exc).__name__ + ": " + str(exc))[:200], ""
    text = _clean(text)[:MAX_TEXT_CHARS]
    # A PDF or picture read with OCR on is noted, so turning OCR on later
    # re-reads the ones read without it - and only those.
    note = OCR_MARK if OCR_ENABLED and (ext == ".pdf" or ext in IMAGE_EXTS) \
        else ""
    return path, ("ok" if text else "empty"), note, text


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    id      INTEGER PRIMARY KEY,
    path    TEXT UNIQUE NOT NULL,
    name    TEXT NOT NULL,
    ext     TEXT,
    size    INTEGER,
    mtime   REAL,
    indexed REAL,
    chars   INTEGER DEFAULT 0,
    status  TEXT,
    error   TEXT,
    is_dir  INTEGER NOT NULL DEFAULT 0,
    phash   TEXT,
    fhash   TEXT,
    kind    TEXT,
    simhash INTEGER,
    dhash   INTEGER
);
CREATE INDEX IF NOT EXISTS idx_files_name ON files(name);
CREATE INDEX IF NOT EXISTS idx_files_ext  ON files(ext);
CREATE INDEX IF NOT EXISTS idx_files_stat ON files(status);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS roots (
    path         TEXT PRIMARY KEY,
    added        REAL,
    last_index   REAL,
    volume_id    TEXT,     -- the drive it sits on (findex_volumes): the
    volume_label TEXT,     -- index follows the drive when its letter or
    mount        TEXT      -- mount point changes
);

CREATE VIRTUAL TABLE IF NOT EXISTS docs USING fts5(
    body,
    tokenize = "unicode61 remove_diacritics 2",
    prefix = '3'
);
"""

# Instant filename search: a trigram index over names (SQLite 3.34+), kept in
# sync by triggers so every write path - extraction, name-only batches,
# pruning, the GUI's deletes - maintains it automatically.
NAMES_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS names USING fts5(
    name,
    content='files', content_rowid='id',
    tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS files_names_ai AFTER INSERT ON files BEGIN
    INSERT INTO names(rowid, name) VALUES (new.id, new.name);
END;
CREATE TRIGGER IF NOT EXISTS files_names_ad AFTER DELETE ON files BEGIN
    INSERT INTO names(names, rowid, name) VALUES('delete', old.id, old.name);
END;
CREATE TRIGGER IF NOT EXISTS files_names_au AFTER UPDATE OF name ON files
BEGIN
    INSERT INTO names(names, rowid, name) VALUES('delete', old.id, old.name);
    INSERT INTO names(rowid, name) VALUES (new.id, new.name);
END;
"""


def get_meta(conn, key, default=None):
    try:
        row = conn.execute("SELECT value FROM meta WHERE key=?",
                           (key,)).fetchone()
    except sqlite3.OperationalError:
        return default
    return row[0] if row else default


def set_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key, value) VALUES (?, ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, str(value)))
    conn.commit()


# The folders, drives and other locations chosen for indexing live in the
# database itself, so they travel with the index: point findex at an existing
# findex.db and the list comes back with it, rather than living in a settings
# file beside whichever copy of the app happened to write it.

def saved_roots(conn):
    """The remembered roots, oldest first."""
    try:
        return [r[0] for r in conn.execute(
            "SELECT path FROM roots ORDER BY added, path")]
    except sqlite3.OperationalError:       # database predates the table
        return []


def remember_roots(conn, roots, indexed=False):
    """Add these roots to the remembered set (existing ones are kept).
    indexed=True also stamps them as just indexed."""
    now = time.time()
    for r in roots:
        r = os.path.abspath(r)
        conn.execute("INSERT INTO roots(path, added, last_index) VALUES (?, ?, ?) "
                     "ON CONFLICT(path) DO UPDATE SET last_index = "
                     "CASE WHEN ? THEN excluded.last_index ELSE last_index END",
                     (r, now, now if indexed else None, 1 if indexed else 0))
    if findex_volumes is not None:
        try:    # which drive each one is on, so the index can follow it
            findex_volumes.stamp(conn, roots, commit=False)
        except Exception:                                      # noqa: BLE001
            pass
    conn.commit()


def set_roots(conn, roots):
    """Make the remembered set exactly these roots - what the desktop app
    calls after its list is edited. Existing entries keep their dates."""
    keep = {os.path.abspath(r) for r in roots}
    conn.execute("DELETE FROM roots WHERE path NOT IN ({})".format(
        ",".join("?" * len(keep)) or "''"), tuple(keep))
    remember_roots(conn, keep)


def forget_roots(conn, roots):
    for r in roots:
        conn.execute("DELETE FROM roots WHERE path=?", (os.path.abspath(r),))
    conn.commit()


def forget_paths(conn, paths):
    """Drop these paths from the index - and, for any that was a folder,
    everything the index holds underneath it - as ONE transaction. The
    desktop app calls this after it has sent files to the Recycle Bin so
    the list is right at once; a few thousand paths take well under a
    second. Returns the number of rows removed."""
    paths = [p for p in paths if p]
    if not paths:
        return 0
    ids = set()
    cur = conn.cursor()
    cur.execute("BEGIN")
    try:
        for s in range(0, len(paths), 400):
            chunk = paths[s:s + 400]
            for fid, path, is_dir in cur.execute(
                    "SELECT id, path, is_dir FROM files WHERE path IN ({})"
                    .format(",".join("?" * len(chunk))), chunk).fetchall():
                ids.add(fid)
                if is_dir:
                    sep = "\\" if "\\" in path or (len(path) > 1 and
                                                   path[1] == ":") else "/"
                    ids.update(r[0] for r in cur.execute(
                        "SELECT id FROM files WHERE path LIKE ? ESCAPE '!'",
                        (like_escape(path.rstrip("\\/")) + sep + "%",)))
        todo = list(ids)
        for s in range(0, len(todo), 400):
            chunk = todo[s:s + 400]
            marks = ",".join("?" * len(chunk))
            cur.execute("DELETE FROM docs WHERE rowid IN ({})".format(marks),
                        chunk)
            cur.execute("DELETE FROM files WHERE id IN ({})".format(marks),
                        chunk)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(ids)


def open_db_ro(path):
    """Read-only connection for searching. Never creates or writes - and in
    WAL mode a pure reader is never made to wait behind an indexing run,
    which is what made searches stall in bursts while indexing."""
    import urllib.request
    uri = "file:{}?mode=ro".format(
        urllib.request.pathname2url(os.path.abspath(path)))
    conn = sqlite3.connect(uri, uri=True, timeout=2)
    conn.execute("PRAGMA query_only=1")
    return conn


# What lets a search show its first screenful at once however much it matches
# (see query_stream): newest-first without sorting, and a starts-with lookup
# in any case. On an index from an older findex, building them is a one-off
# second or two per million files.
SEARCH_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_files_mtime ON files(mtime);"
    "CREATE INDEX IF NOT EXISTS idx_files_nocase "
    "ON files(name COLLATE NOCASE);")


def open_db(path, timeout=60, search_indexes=True):
    """Open the index for writing, bringing one from an older findex up to
    date. search_indexes=False leaves SEARCH_INDEXES unbuilt - for the
    desktop app's start-up, which builds them behind the window when the
    index is a big one instead of in front of it."""
    conn = sqlite3.connect(path, timeout=timeout)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-262144")   # 256 MB page cache
    conn.executescript(SCHEMA)
    # An index built by an older findex predates some columns: add them in
    # place, keeping every row. New databases have them from SCHEMA.
    have = {row[1] for row in conn.execute("PRAGMA table_info(files)")}
    for col, decl in (("is_dir", "INTEGER NOT NULL DEFAULT 0"),
                      ("phash", "TEXT"), ("fhash", "TEXT"),
                      ("kind", "TEXT"), ("simhash", "INTEGER"),
                      ("dhash", "INTEGER")):
        if col not in have:
            conn.execute("ALTER TABLE files ADD COLUMN {} {}".format(col, decl))
    have = {row[1] for row in conn.execute("PRAGMA table_info(roots)")}
    for col in ("volume_id", "volume_label", "mount"):
        if col not in have:
            conn.execute("ALTER TABLE roots ADD COLUMN {} TEXT".format(col))
    # Indexes over columns the migration may only just have added.
    conn.executescript(
        "CREATE INDEX IF NOT EXISTS idx_files_size ON files(size);"
        "CREATE INDEX IF NOT EXISTS idx_files_fhash ON files(fhash);")
    if search_indexes:
        conn.executescript(SEARCH_INDEXES)
    conn.commit()
    try:
        conn.executescript(NAMES_SCHEMA)
    except sqlite3.OperationalError:
        pass    # SQLite too old for trigram - the plain scan still works
    return conn


# ----------------------------------------------------------------------------
# Filesystem walk
# ----------------------------------------------------------------------------

def walk(roots, unlistable=None):
    """Yield (path, name, ext, size, mtime, is_cloud_placeholder, is_dir) for
    EVERY file AND folder under the roots. Folders are yielded too - ext ''
    and size 0 - so folder names are searchable, the way Everything mixes
    files and folders. What to do with each entry is the caller's decision.
    A folder that cannot be listed (permissions, a share dropping out) is
    appended to `unlistable` when a list is given: what is under it is
    unknown, not gone."""
    stack = [os.path.abspath(r) for r in roots]
    while stack:
        d = stack.pop()
        try:
            # Scan through the long-path prefix, but record paths WITHOUT
            # it: entry.path would carry \\?\ into the index and the GUI.
            it = os.scandir(lp(d))
        except OSError:
            if unlistable is not None:
                unlistable.append(d)
            continue
        with it:
            for entry in it:
                try:
                    path = os.path.join(d, entry.name)
                    try:    # a name that is not valid Unicode cannot be
                            # stored in SQLite - it used to end the whole run
                        entry.name.encode("utf-8")
                    except UnicodeEncodeError:
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        low = entry.name.lower()
                        if low in SKIP_DIRS or low.startswith("$"):
                            continue
                        stack.append(path)
                        try:
                            st = entry.stat()
                            yield (path, entry.name, "", 0,
                                   st.st_mtime, False, True)
                        except OSError:
                            pass
                        continue
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    ext = os.path.splitext(entry.name)[1].lower()
                    st = entry.stat()
                    attrs = getattr(st, "st_file_attributes", 0)
                    yield (path, entry.name, ext, st.st_size,
                           st.st_mtime, bool(attrs & CLOUD_MASK), False)
                except OSError:
                    continue


# ----------------------------------------------------------------------------
# Index command
# ----------------------------------------------------------------------------

# SQLite 3.35+ can hand back the row id from the upsert itself, halving the
# statements on the extraction write path.
USE_RETURNING = sqlite3.sqlite_version_info >= (3, 35, 0)

UPSERT = """
INSERT INTO files (path, name, ext, size, mtime, indexed, chars, status, error,
                   is_dir)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(path) DO UPDATE SET
    size=excluded.size, mtime=excluded.mtime, indexed=excluded.indexed,
    chars=excluded.chars, status=excluded.status, error=excluded.error,
    is_dir=excluded.is_dir,
    phash=CASE WHEN files.size=excluded.size AND files.mtime=excluded.mtime
               THEN files.phash END,
    fhash=CASE WHEN files.size=excluded.size AND files.mtime=excluded.mtime
               THEN files.fhash END,
    kind=CASE WHEN files.size=excluded.size AND files.mtime=excluded.mtime
              THEN files.kind END,
    simhash=CASE WHEN files.size=excluded.size AND files.mtime=excluded.mtime
                 AND files.chars=excluded.chars THEN files.simhash END,
    dhash=CASE WHEN files.size=excluded.size AND files.mtime=excluded.mtime
               THEN files.dhash END
"""
# The hashes, detected type and image fingerprint (findex_hash.py) describe
# the file's BYTES, so they are dropped the moment a rewrite changes its size
# or timestamp and recomputed on the next hashing pass. The CASE has no ELSE:
# it yields NULL.


# Errors worth another try on the next run even though the file has not
# changed (LIKE patterns over the stored "Type: message"). Anything else - a
# damaged file, a password, a crash or hang of the reader ("extractor ...")
# - is left alone until the file changes.
RETRY_ERRORS = ("PermissionError:%", "OSError:%", "FileNotFoundError:%",
                "BlockingIOError:%", "TimeoutError:%", "InterruptedError:%",
                "MemoryError:%", "ImportError:%", "ModuleNotFoundError:%",
                "%not installed%", "%being used by another process%",
                "%Permission denied%")


DROP_TEXT = ("DELETE FROM docs WHERE rowid IN "
             "(SELECT id FROM files WHERE path=? AND chars>0)")


# Per-file time limits. A file that takes longer than this has hung its
# worker (a native library stuck in a loop, an OCR call that never comes
# back): that one worker is killed and replaced, the file is recorded as an
# error, and everything else carries on meanwhile. Before, a hang was only
# noticed once EVERY worker had gone quiet - typically on the very last
# files of a run, which is what sat at 99% for up to an hour and a half
# with OCR on - and then the whole pool was torn down.
FILE_LIMIT = 120            # seconds for one file's text
OCR_FILE_BUDGET = 240       # OCR stops starting new pages after this long
                            # on one file; the pages read so far are kept

# Read one at a time: the slow types. Everything else goes to a worker in
# small groups, which saves round trips on folders of small text files.
_SOLO_EXTS = frozenset({".pdf", ".msg", ".doc", ".xls", ".ppt", ".epub"}
                       | IMAGE_EXTS)
_GROUP = 16                 # light files per job
_GROUP_CHARS = 600          # ...and at most this much path text per job


def _file_limit(path):
    ext = os.path.splitext(path)[1].lower()
    if OCR_ENABLED and (ext == ".pdf" or ext in IMAGE_EXTS):
        return OCR_FILE_BUDGET + 180    # + one slow page + slack
    return FILE_LIMIT


def _extract_worker(conn):
    """Worker process: extract every file it is sent, answering file by
    file so the parent always knows which file a worker is on."""
    try:
        conn.send("ready")
        while True:
            job = conn.recv()
            if job is None:
                return
            for path in job:
                conn.send(extract_one(path))
    except (EOFError, OSError, KeyboardInterrupt):
        return


class _Worker:
    __slots__ = ("proc", "conn", "pending", "jobs", "since", "ready")

    def __init__(self, proc, conn):
        self.proc = proc
        self.conn = conn
        self.pending = collections.deque()   # sent, not answered, in order
        self.jobs = collections.deque()      # sizes of the jobs in `pending`
        self.since = time.time()             # last sign of life
        self.ready = False


class WorkersFailed(RuntimeError):
    """The worker processes cannot start at all on this machine."""


class ExtractPool:
    """Text extraction across worker processes, fed while the walk is still
    going, so reading overlaps finding.

    Each worker gets at most two jobs at a time (one running, one waiting in
    its pipe) and answers per file. That gives a per-file time limit: a
    worker silent for longer than its current file allows is killed and
    replaced, the file recorded as an error and the rest of its queue handed
    back. A worker that crashes is treated the same way. Workers are only
    started when there is something to read, so a run where nothing changed
    starts none."""

    def __init__(self, workers):
        self.size = max(1, int(workers))
        self.todo = collections.deque()
        self.workers = []
        self.ctx = _mp.get_context()
        self.start_failures = 0

    def add(self, path):
        self.todo.append(path)

    def outstanding(self):
        return len(self.todo) + sum(len(w.pending) for w in self.workers)

    def _spawn(self):
        here, there = self.ctx.Pipe()
        proc = self.ctx.Process(target=_extract_worker, args=(there,),
                                daemon=True)
        proc.start()
        there.close()
        self.workers.append(_Worker(proc, here))

    def _next_job(self):
        first = self.todo.popleft()
        job = [first]
        if os.path.splitext(first)[1].lower() in _SOLO_EXTS:
            return job
        chars = len(first)
        while (self.todo and len(job) < _GROUP
               and os.path.splitext(self.todo[0])[1].lower() not in _SOLO_EXTS
               and chars + len(self.todo[0]) <= _GROUP_CHARS):
            chars += len(self.todo[0])
            job.append(self.todo.popleft())
        return job

    def _give(self, w):
        """Top a worker up to two jobs. The second waits in its pipe, which
        on Windows holds only a few KB and blocks the sender when full - so
        it is only sent when small, never while a worker could be stuck."""
        while self.todo and len(w.jobs) < 2:
            job = self._next_job()
            if w.jobs and sum(len(p.encode("utf-8", "surrogatepass"))
                              for p in job) > 2000:
                self.todo.extendleft(reversed(job))
                return
            if not w.pending:
                w.since = time.time()
            try:
                w.conn.send(job)
            except (OSError, ValueError):
                self.todo.extendleft(reversed(job))
                return
            w.pending.extend(job)
            w.jobs.append(len(job))

    def _feed(self):
        for w in self.workers:
            if not self.todo:
                return
            self._give(w)
        # more workers while there is still work no running one can take
        while self.todo and len(self.workers) < self.size:
            self._spawn()
            self._give(self.workers[-1])

    def _received(self, w, res):
        w.since = time.time()
        if res == "ready":
            w.ready = True
            self.start_failures = 0
            return None
        w.pending.popleft()
        w.jobs[0] -= 1
        if not w.jobs[0]:
            w.jobs.popleft()
        return res

    def _drop(self, w, why):
        """Kill a worker. With `why`, the file it was on is blamed and
        returned as an error result; the rest of its queue goes back."""
        self.workers.remove(w)
        try:
            w.proc.kill()
        except Exception:                                      # noqa: BLE001
            pass
        try:
            w.conn.close()
        except Exception:                                      # noqa: BLE001
            pass
        try:
            w.proc.join(2)
        except Exception:                                      # noqa: BLE001
            pass
        if not w.ready:
            # It died before it could read anything: the machine cannot
            # start workers, which is no fault of the file. Nobody is
            # blamed; after a few in a row the run stops and says so,
            # instead of marking every file as one that crashed.
            self.todo.extendleft(reversed(w.pending))
            self.start_failures += 1
            if self.start_failures >= 3:
                raise WorkersFailed(
                    "the text-reading worker processes could not start "
                    "(exit code {})".format(w.proc.exitcode))
            return None
        path = w.pending.popleft()
        self.todo.extendleft(reversed(w.pending))
        sys.stderr.write("{}: {}\n".format(why, path))
        sys.stderr.flush()
        return path, "error", why, ""

    def pump(self, timeout=0.0):
        """Hand out work, then collect whatever results are ready, waiting
        up to `timeout` seconds for the first. Returns a list of
        (path, status, error, text)."""
        self._feed()
        out = []
        busy = [w for w in self.workers if w.pending or not w.ready]
        if not busy:
            return out
        now = time.time()
        due = min(w.since + (_file_limit(w.pending[0]) if w.pending
                             else FILE_LIMIT) for w in busy)
        ready = _mp_wait([w.conn for w in busy],
                         max(0.0, min(timeout, due - now)))
        for w in busy:
            if w.conn not in ready:
                continue
            try:
                while True:
                    res = self._received(w, w.conn.recv())
                    if res is not None:
                        out.append(res)
                    if not w.conn.poll():
                        break
            except (EOFError, OSError):
                res = self._drop(w, "extractor crashed on this file")
                if res is not None:
                    out.append(res)
        now = time.time()
        for w in list(self.workers):
            limit = _file_limit(w.pending[0]) if w.pending else FILE_LIMIT
            if (w.pending or not w.ready) and now - w.since > limit:
                res = self._drop(w, "extractor timed out on this file (no "
                                    "result in {} s)".format(limit))
                if res is not None:
                    out.append(res)
        self._feed()
        return out

    def close(self):
        for w in self.workers:
            try:
                w.conn.send(None)
            except Exception:                                  # noqa: BLE001
                pass
        end = time.time() + 2
        for w in self.workers:
            try:
                w.proc.join(max(0.0, end - time.time()))
            except Exception:                                  # noqa: BLE001
                pass
            if w.proc.is_alive():
                try:
                    w.proc.kill()
                    w.proc.join(1)
                except Exception:                              # noqa: BLE001
                    pass
            try:
                w.conn.close()
            except Exception:                                  # noqa: BLE001
                pass
        self.workers = []


def write_result(cur, res, info, now, stats):
    """Store one extraction result: the file's row and its text."""
    path, status, error, text = res
    name, ext, size, mtime = info
    values = (path, name, ext, size, mtime, now,
              len(text), status, error or None, 0)
    if USE_RETURNING:
        fid = cur.execute(UPSERT + " RETURNING id", values).fetchone()[0]
    else:
        cur.execute(UPSERT, values)
        fid = cur.execute("SELECT id FROM files WHERE path=?",
                          (path,)).fetchone()[0]
    cur.execute("DELETE FROM docs WHERE rowid=?", (fid,))
    if text:
        cur.execute("INSERT INTO docs(rowid, body) VALUES (?, ?)", (fid, text))
    stats[status] = stats.get(status, 0) + 1
    stats["done"] += 1


class IndexWriter:
    """The index run's database writes, on a thread of their own with their
    own connection, so finding files (the walk) and storing them overlap
    instead of taking turns - SQLite lets other Python threads run while it
    works. Commits every 250 rows or every second, and whenever the queue
    runs dry: the write lock is never held for long, so live updates and
    the app's deletes are not kept waiting."""

    def __init__(self, db, stats):
        import queue
        import threading
        self.db = db
        self.stats = stats
        self.q = queue.Queue(maxsize=64)
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def results(self, results, infos):
        self._put(("res", results, infos))

    def names(self, batch):
        self._put(("names", batch, None))

    def _put(self, item):
        if self.error is not None:
            raise self.error
        self.q.put(item)

    def finish(self):
        """Wait for every queued write to be stored; re-raise its error."""
        self.q.put(None)
        self.thread.join()
        if self.error is not None:
            raise self.error

    def _run(self):
        import queue
        conn = None
        try:
            conn = open_db(self.db)
            cur = conn.cursor()
            n, since = 0, time.time()
            while True:
                try:
                    item = self.q.get(timeout=0.5)
                except queue.Empty:
                    item = "idle"
                if item is None or item == "idle" or item[0] == "names":
                    if conn.in_transaction:
                        conn.commit()
                    n = 0
                    if item is None:
                        break
                    if item == "idle":
                        continue
                    flush_names(conn, item[1], self.stats)
                    continue
                _, results, infos = item
                if not conn.in_transaction:
                    cur.execute("BEGIN")
                    since = time.time()
                now = time.time()
                for res, info in zip(results, infos):
                    write_result(cur, res, info, now, self.stats)
                n += len(results)
                if n >= 250 or now - since >= 1.0:
                    conn.commit()
                    n = 0
        except BaseException as exc:                           # noqa: BLE001
            self.error = exc
            try:                    # unblock a producer waiting on a full queue
                while True:
                    self.q.get_nowait()
            except Exception:                                  # noqa: BLE001
                pass
        finally:
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.commit()
                    conn.close()
                except Exception:                              # noqa: BLE001
                    pass


def flush_names(conn, batch, stats):
    """Record name/size/date for folders and for files whose contents are not
    extracted, so filename search covers everything on the drive - like
    Everything does."""
    now = time.time()
    cur = conn.cursor()
    cur.execute("BEGIN")
    # a file that HAD text and is now name-only (grew past the size cap,
    # became a cloud placeholder): its old text must not stay searchable
    cur.executemany(DROP_TEXT, [(rec[0],) for rec in batch])
    cur.executemany(
        UPSERT,
        [(path, name, ext, size, mtime, now, 0,
          "folder" if is_dir else "listed", None, 1 if is_dir else 0)
         for path, name, ext, size, mtime, is_dir in batch])
    conn.commit()
    stats["listed"] += len(batch)


def emit_progress(stats, start, phase=1, todo=0):
    """Machine-readable progress line consumed by findex_gui. Harmless noise
    for a human reading the console. `done` folds in name-only records so the
    GUI's "updated" counter reflects all rows written this run; `text` is
    the files read for their contents and `todo` those still to read.
    phase: 1 finding files, 2 reading the last ones, 3 tidying up."""
    print("@P seen={} done={} unchanged={} ok={} empty={} error={} "
          "skipped={} text={} todo={} phase={} elapsed={:.1f}"
          .format(stats["seen"], stats["done"] + stats["listed"],
                  stats["unchanged"], stats.get("ok", 0),
                  stats.get("empty", 0), stats.get("error", 0),
                  stats["skipped"], stats["done"], todo, phase,
                  time.time() - start), flush=True)


# Only one index run per database at a time. Two runs over the same roots
# would each see the other's writes as changes and fight
# over the write lock; with a background refresh (findex schedule) it is
# easy to have one start while a manual run is still going. The lock is a
# small file beside the database holding the owner's pid: a run that
# crashed or was killed leaves it behind, so a lock whose pid is no longer
# alive - or that is older than any run could plausibly be - is stale and
# simply taken over. Nothing here can wedge.

LOCK_MAX_AGE = 3 * 86400          # a lock this old is a leftover, not a run


def index_lock_path(db):
    return db + ".lock"


def _pid_alive(pid):
    """Is a process with this id running right now? Best effort."""
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED
            if not handle:
                # 5 = access denied: it exists, it is just not ours
                return ctypes.GetLastError() == 5
            code = ctypes.c_ulong()
            alive = (k32.GetExitCodeProcess(handle, ctypes.byref(code))
                     and code.value == 259)                # STILL_ACTIVE
            k32.CloseHandle(handle)
            return bool(alive)
        except Exception:                                  # noqa: BLE001
            return True         # cannot tell - assume the run is real
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True             # someone else's process, but it exists
    except OSError:
        return True


def acquire_index_lock(db):
    """Take the lock for this database. Returns the lock path, or None when
    another run holds it (and that run is alive)."""
    path = index_lock_path(db)
    for _attempt in range(2):
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        except FileExistsError:
            pid, age = 0, 0.0
            try:
                with open(path, encoding="utf-8") as fh:
                    pid = int((fh.read().split() or ["0"])[0])
                age = time.time() - os.path.getmtime(path)
            except (OSError, ValueError):
                pass
            if _pid_alive(pid) and age < LOCK_MAX_AGE:
                return None
            try:                # stale: a crashed run, or a recycled machine
                os.remove(path)
            except OSError:
                return None
            continue
        except OSError:
            return path         # cannot create it (read-only place): carry on
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write("{} {}\n".format(os.getpid(), int(time.time())))
        return path
    return None


def release_index_lock(path):
    try:
        if path and os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def cmd_index(args):
    lock = acquire_index_lock(args.db)
    if lock is None:
        sys.stderr.write("Another index run is already working on this "
                         "database - nothing done.\n"
                         "(Lock file: {})\n".format(index_lock_path(args.db)))
        return 3
    try:
        return _cmd_index(args)
    finally:
        release_index_lock(lock)


def _cmd_index(args):
    if not HAVE_FITZ:
        sys.stderr.write("WARNING: PyMuPDF is not installed - PDFs will error.\n"
                         "         pip install pymupdf\n\n")

    global OCR_ENABLED
    if getattr(args, "ocr", False):
        if have_ocr_backend():
            OCR_ENABLED = True
            os.environ["FINDEX_OCR"] = "1"   # inherited by worker processes
        else:
            sys.stderr.write(
                "WARNING: --ocr requested but no OCR engine is available - "
                "OCR skipped this run.\n"
                "         The desktop app installs one automatically; or "
                "install tesseract yourself.\n\n")

    conn = open_db(args.db)
    # A drive whose letter (or mount point) has changed since it was
    # indexed: its rows are rewritten to the new location first, so the
    # walk finds them unchanged instead of pruning the lot and reading
    # the whole drive again. A location whose path exists but is some
    # OTHER drive now is left out of the run - indexing it would replace
    # the real drive's entries with the stranger's.
    away = []
    if findex_volumes is not None:
        moved, away = findex_volumes.remap(conn, sys.stdout)
        args.roots = findex_volumes.translate(moved, args.roots or [])
    roots = args.roots or saved_roots(conn)
    if away:
        skip = {os.path.normcase(a) for a in away}
        roots = [r for r in roots
                 if os.path.normcase(os.path.abspath(r)) not in skip]
        if not roots:
            conn.close()
            return 1
    # Files read by an older, worse extractor are read once more even though
    # they have not changed - only the cheap zip-based formats, never PDFs/OCR.
    # Recorded per location walked (extract_version:<root>) as well as for
    # the whole index, so one location being away does not make the others
    # re-read theirs on every run.
    def meta_version(key):
        try:
            return int(get_meta(conn, key) or 0)
        except (TypeError, ValueError):
            return 0
    index_version = meta_version("extract_version") or 1
    roots_before = [os.path.normcase(os.path.abspath(r)) for r in saved_roots(conn)]
    if not roots:
        sys.stderr.write("No folders given and none remembered - indexing "
                         "your home folder.\n")
        roots = [os.path.expanduser("~")]

    # A location that is not there right now - an unplugged drive, a share
    # that is offline - must be left out, not walked: the walk would find
    # nothing, and every row under it would then be pruned as "deleted".
    absent = [r for r in roots if not os.path.isdir(lp(os.path.abspath(r)))]
    if absent:
        sys.stderr.write("Not found, left alone: {}\n".format(
            ", ".join(absent)))
        roots = [r for r in roots if r not in absent]
        if not roots:
            conn.close()
            return 1

    # A root inside another root would be walked twice: the second pass saw
    # every file as new, so each run re-read them all.
    all_roots, roots, seen_pfx = roots, [], []
    for r in sorted(all_roots, key=lambda r: len(os.path.abspath(r))):
        pfx = os.path.normcase(os.path.abspath(r)).rstrip(os.sep) + os.sep
        if not any(pfx.startswith(k) for k in seen_pfx):
            roots.append(r)
            seen_pfx.append(pfx)

    if get_meta(conn, "names_ready") != "1":
        try:
            print("Building the instant filename index (one-off)...",
                  flush=True)
            conn.execute("INSERT INTO names(names) VALUES('rebuild')")
            conn.commit()
            set_meta(conn, "names_ready", "1")
        except sqlite3.OperationalError:
            pass    # no trigram support - plain filename search continues

    print("Loading existing index...", flush=True)
    known = {}
    # `retry`: an unchanged file worth reading again - one that failed last
    # time (a lock, a missing library), except one that crashed or hung a
    # worker; and, with OCR on, a PDF or picture with next to no text that
    # was read without OCR.
    ocr_exts = sorted(IMAGE_EXTS | {".pdf"})
    # Only failures that can come right by themselves are retried: a file
    # locked or unreadable at the time, a component not yet installed. A
    # damaged or password-protected file fails the same way every time, so
    # it waits until it changes - re-reading every one of them on every run
    # made each refresh slower than it needed to be, all of it at the end.
    transient = " OR ".join(["error LIKE ?"] * len(RETRY_ERRORS))
    retry_sql = ("(status='error' AND (" + transient + "))"
                 " OR (? AND status IN ('ok','empty') AND chars<100"
                 " AND COALESCE(error,'')<>? AND ext IN ({}))"
                 .format(",".join("?" * len(ocr_exts))))
    for fid, path, size, mtime, status, retry in conn.execute(
            "SELECT id, path, size, mtime, status, " + retry_sql + " FROM files",
            list(RETRY_ERRORS) + [int(OCR_ENABLED), OCR_MARK] + ocr_exts):
        known[path] = (fid, size, mtime, status, retry)
    print("  {:,} files already indexed".format(len(known)))

    prefixes = [os.path.normcase(os.path.abspath(r)).rstrip(os.sep) + os.sep
                for r in roots]

    def root_of(path):
        n = os.path.normcase(path)
        for pfx in prefixes:
            if n.startswith(pfx):
                return pfx
        return None

    stale_pfx = {pfx for pfx in prefixes
                 if max(index_version, meta_version("extract_version:" + pfx))
                 < EXTRACT_VERSION}
    stale_exts = REEXTRACT_EXTS if stale_pfx else frozenset()

    workers = args.workers or max(1, (os.cpu_count() or 4))
    print("Scanning {} with {} workers...\n".format(", ".join(roots), workers),
          flush=True)

    stats = {"done": 0, "seen": 0, "skipped": 0, "unchanged": 0, "listed": 0}
    start = time.time()
    name_batch = []
    progress = getattr(args, "progress", False)
    last_emit = 0.0
    last_line = start

    unlistable = []       # folders scandir refused: their rows are kept
    pool = ExtractPool(workers)
    waiting = {}          # path -> (name, ext, size, mtime) while being read
    writer = IndexWriter(args.db, stats)

    def store(results):
        if results:
            writer.results(results, [waiting.pop(r[0]) for r in results])

    def tick(phase):
        nonlocal last_emit, last_line
        now = time.time()
        if progress and now - last_emit > 0.4:
            last_emit = now
            emit_progress(stats, start, phase, pool.outstanding())
        if now - last_line > 15 and stats["done"]:
            last_line = now
            elapsed = now - start
            print("  {:,} read | {:,} seen | {:,} waiting | {:,.0f} files/s"
                  .format(stats["done"], stats["seen"], pool.outstanding(),
                          stats["done"] / elapsed if elapsed else 0),
                  flush=True)

    try:
        for path, name, ext, size, mtime, cloud, is_dir in walk(roots,
                                                                unlistable):
            stats["seen"] += 1
            if not stats["seen"] & 63:
                store(pool.pump(0))
                tick(1)

            wants_text = (not is_dir and can_extract(ext)
                          and (size <= MAX_FILE_BYTES or ext in AUDIO_EXTS)
                          and (args.include_cloud or not cloud))

            prev = known.pop(path, None)
            if (prev and not args.rebuild
                    and prev[1] == size and abs(prev[2] - mtime) < 1e-6
                    and not (wants_text and prev[3] == "listed")
                    and not (wants_text and prev[4])
                    and not (wants_text and ext in stale_exts
                             and root_of(path) in stale_pfx)):
                # Unchanged - and not a name-only row that newly qualifies for
                # extraction (e.g. --include-cloud turned on), nor one worth
                # another try (see `retry` above).
                stats["unchanged"] += 1
                continue

            if not wants_text:
                if not is_dir and ext in INDEXABLE and size > MAX_FILE_BYTES:
                    stats["skipped"] += 1
                name_batch.append((path, name, ext, size, mtime, is_dir))
                if len(name_batch) >= NAME_CHUNK:
                    writer.names(name_batch)
                    name_batch = []
                continue

            waiting[path] = (name, ext, size, mtime)
            pool.add(path)
            # The walk runs ahead of the readers by at most CHUNK files,
            # which keeps memory flat however much there is to read.
            while pool.outstanding() >= CHUNK:
                store(pool.pump(0.4))
                tick(1)
        if name_batch:
            writer.names(name_batch)
            name_batch = []
        # The walk is over: what is left is reading the files it queued.
        # Progress keeps coming (with how many are left), so the app never
        # looks frozen at the end of a run.
        if pool.outstanding():
            print("Reading the last {:,} file(s)...".format(
                pool.outstanding()), flush=True)
        while pool.outstanding():
            store(pool.pump(0.4))
            tick(2)
        pool.close()
        writer.finish()
        if progress:
            emit_progress(stats, start, 3, 0)
    except WorkersFailed as exc:
        writer.finish()
        sys.stderr.write("ERROR: {} - nothing more can be read this run. "
                         "Everything indexed so far is kept.\n".format(exc))
        conn.close()
        return 2
    finally:
        pool.close()
        if writer.thread.is_alive():
            writer.q.put(None)          # an error above: store what we have
            writer.thread.join()

    # Anything left in `known` was not seen during this run. Only prune rows
    # that live UNDER the roots actually walked - otherwise indexing one drive
    # would wipe the rows for every other drive, and a portable copy would lose
    # its index every time it ran with fewer drives attached.
    # Nor rows under a folder that could not be listed this time: unseen is
    # not the same as deleted.
    blind = tuple(os.path.normcase(d).rstrip(os.sep) + os.sep
                  for d in unlistable)
    if unlistable:
        print("\nCould not list {:,} folder(s) - what is indexed under them "
              "is kept as it was:".format(len(unlistable)))
        for d in unlistable[:10]:
            print("  " + d)
        if len(unlistable) > 10:
            print("  ...and {:,} more".format(len(unlistable) - 10))
    if known:
        stale = [(path, meta) for path, meta in known.items()
                 if root_of(path) is not None
                 and not os.path.normcase(path).startswith(blind)]
        if stale:
            cur = conn.cursor()
            cur.execute("BEGIN")
            gone_ids = [(meta[0],) for _path, meta in stale]
            cur.executemany("DELETE FROM docs WHERE rowid=?", gone_ids)
            cur.executemany("DELETE FROM files WHERE id=?", gone_ids)
            conn.commit()
        print("\nPruned {:,} files that no longer exist".format(len(stale)))
        kept = len(known) - len(stale)
        if kept:
            print("Kept   {:,} indexed files outside the folders scanned{}"
                  .format(kept, " or listed" if unlistable else ""))

    elapsed = time.time() - start
    set_meta(conn, "last_index", int(time.time()))
    set_meta(conn, "last_roots", "\n".join(os.path.abspath(r) for r in roots))
    walked = [os.path.normcase(os.path.abspath(r)).rstrip(os.sep) + os.sep for r in roots]
    if all(any((r.rstrip(os.sep) + os.sep).startswith(w) for w in walked)
           for r in roots_before):
        # every remembered location was covered, so nothing old is left behind
        set_meta(conn, "extract_version", EXTRACT_VERSION)
    for pfx in prefixes:
        set_meta(conn, "extract_version:" + pfx, EXTRACT_VERSION)
    remember_roots(conn, all_roots, indexed=True)
    set_meta(conn, "last_summary",
             "{:,} seen, {:,} updated, {:,} unchanged".format(
                 stats["seen"], stats["done"] + stats["listed"],
                 stats["unchanged"]))
    print("\nDone in {:.1f} min".format(elapsed / 60))
    print("  seen       {:,}".format(stats["seen"]))
    print("  unchanged  {:,}  (already indexed, not re-read)"
          .format(stats["unchanged"]))
    print("  text read  {:,}".format(stats["done"]))
    print("  names only {:,}  (type not extracted - still findable by name)"
          .format(stats["listed"]))
    print("  with text  {:,}".format(stats.get("ok", 0)))
    print("  no text    {:,}".format(stats.get("empty", 0)))
    print("  errors     {:,}".format(stats.get("error", 0)))
    print("  too big    {:,}".format(stats["skipped"]))
    conn.close()
    return 0


# ----------------------------------------------------------------------------
# Watch command - live index updates
# ----------------------------------------------------------------------------

def _watch_skip(path):
    """Is this path inside a folder that indexing skips (SKIP_DIRS)?"""
    try:
        path.encode("utf-8")
    except UnicodeEncodeError:
        return True                # walk() leaves these out too
    parts = path.replace("\\", "/").lower().split("/")
    return any(p in SKIP_DIRS or p.startswith("$") for p in parts[:-1])


def cmd_watch(args):
    """Live updates: watch the roots and fold filesystem changes into the
    index within seconds - new and modified files are (re)extracted,
    deletions pruned, renames and new folders handled. Runs until stopped
    (Ctrl+C, or the app's Live updates tick box)."""
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
        from watchdog.observers.polling import PollingObserver
    except ImportError:
        sys.stderr.write(
            "Live updates need the 'watchdog' package:\n"
            "    pip install watchdog\n"
            "(the desktop app installs it automatically on launch)\n")
        return 1

    global OCR_ENABLED
    if getattr(args, "ocr", False) and have_ocr_backend():
        OCR_ENABLED = True
        os.environ["FINDEX_OCR"] = "1"
    include_cloud = getattr(args, "include_cloud", False)

    wanted = list(args.roots or [])
    try:    # a drive that changed letter since: follow it (see cmd_index)
        conn = open_db(args.db, timeout=5)
        if findex_volumes is not None:
            moved, _away = findex_volumes.remap(conn, sys.stdout)
            wanted = findex_volumes.translate(moved, wanted)
        if not wanted:                    # none given: watch the remembered ones
            wanted = saved_roots(conn)
        conn.close()
    except Exception:                                          # noqa: BLE001
        pass
    roots = [os.path.abspath(r) for r in wanted if os.path.isdir(r)]
    if not roots:
        sys.stderr.write("watch: no folders given or remembered that exist "
                         "here\n")
        return 1

    import stat as statmod
    import threading
    lock = threading.Lock()
    pending = {}          # path -> arrived-as-directory (walk it if so)
    gone = set()

    class Handler(FileSystemEventHandler):
        def on_created(self, e):
            with lock:
                pending[e.src_path] = e.is_directory

        def on_modified(self, e):
            if not e.is_directory:      # folders "modify" constantly - noise
                with lock:
                    pending[e.src_path] = False

        def on_moved(self, e):
            with lock:
                gone.add(e.src_path)
                pending[e.dest_path] = e.is_directory

        def on_deleted(self, e):
            with lock:
                gone.add(e.src_path)


    handler = Handler()
    observer = None
    for maker in (Observer, lambda: PollingObserver(timeout=30)):
        candidate = maker()
        ok = 0
        for r in roots:
            try:
                candidate.schedule(handler, r, recursive=True)
                ok += 1
            except OSError as exc:
                sys.stderr.write("watch: cannot watch {}: {}\n".format(r, exc))
        if ok:
            observer = candidate
            break
    if observer is None:
        return 1
    observer.daemon = True
    observer.start()

    conn = open_db(args.db)
    print("Watching {} - changes land in the index within seconds."
          .format(", ".join(roots)), flush=True)

    def upsert_one(cur, path):
        """Stat + record one path; extract text when the type qualifies.
        Returns 1 when a row was written."""
        try:
            st = os.lstat(lp(path))     # like walk(): links are not followed
        except OSError:
            return 0
        name = os.path.basename(path)
        now = time.time()
        if statmod.S_ISDIR(st.st_mode):
            cur.execute(UPSERT, (path, name, "", 0, st.st_mtime, now, 0,
                                 "folder", None, 1))
            return 1
        if not statmod.S_ISREG(st.st_mode):
            return 0
        ext = os.path.splitext(name)[1].lower()
        attrs = getattr(st, "st_file_attributes", 0)
        cloud = bool(attrs & CLOUD_MASK)
        wants = (can_extract(ext)
                 and (st.st_size <= MAX_FILE_BYTES or ext in AUDIO_EXTS)
                 and (include_cloud or not cloud))
        if not wants:
            cur.execute(DROP_TEXT, (path,))
            cur.execute(UPSERT, (path, name, ext, st.st_size, st.st_mtime,
                                 now, 0, "listed", None, 0))
            return 1
        _, status, error, text = extract_one(path)
        values = (path, name, ext, st.st_size, st.st_mtime, now,
                  len(text), status, error or None, 0)
        if USE_RETURNING:
            fid = cur.execute(UPSERT + " RETURNING id", values).fetchone()[0]
        else:
            cur.execute(UPSERT, values)
            fid = cur.execute("SELECT id FROM files WHERE path=?",
                              (path,)).fetchone()[0]
        cur.execute("DELETE FROM docs WHERE rowid=?", (fid,))
        if text:
            cur.execute("INSERT INTO docs(rowid, body) VALUES (?, ?)",
                        (fid, text))
        return 1

    def drop_gone(cur, path):
        """Remove a vanished path - and, if it was a folder, everything the
        index holds underneath it. Returns rows removed."""
        sep = "\\" if "\\" in path or (len(path) > 1 and path[1] == ":") \
            else "/"
        rows = cur.execute(
            "SELECT id FROM files WHERE path = ? OR path LIKE ? ESCAPE '!'",
            (path, like_escape(path.rstrip("\\/")) + sep + "%")).fetchall()
        cur.executemany("DELETE FROM docs WHERE rowid=?", rows)
        cur.executemany("DELETE FROM files WHERE id=?", rows)
        return len(rows)

    try:
        while True:
            time.sleep(2)
            with lock:
                todo = dict(pending)
                pending.clear()
                dead = set(gone)
                gone.clear()
            if not todo and not dead:
                continue
            updated = removed = 0
            try:
                cur = conn.cursor()
                cur.execute("BEGIN")
                for path in dead:
                    if not _watch_skip(path) and not os.path.exists(lp(path)):
                        removed += drop_gone(cur, path)
                for path, was_dir in todo.items():
                    if _watch_skip(path):
                        continue
                    if (was_dir and os.path.isdir(lp(path))
                            and not os.path.islink(lp(path))):
                        # a whole folder appeared (created or moved in): its
                        # contents may never get events of their own - walk it
                        updated += upsert_one(cur, path)
                        for tup in walk([path]):
                            updated += upsert_one(cur, tup[0])
                    else:
                        updated += upsert_one(cur, path)
                conn.commit()
            except sqlite3.OperationalError:
                # database busy (an index run is writing): put everything
                # back and try again on the next tick
                try:
                    conn.rollback()
                except sqlite3.Error:
                    pass
                with lock:
                    for k, v in todo.items():
                        pending.setdefault(k, v)
                    gone.update(dead)
                continue
            if updated or removed:
                try:
                    set_meta(conn, "last_index", int(time.time()))
                except sqlite3.OperationalError:
                    pass
                print("  live: {:,} updated, {:,} removed".format(
                    updated, removed), flush=True)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            observer.stop()
        except Exception:
            pass
        conn.close()
    return 0


# ----------------------------------------------------------------------------
# Search commands
# ----------------------------------------------------------------------------

def human(n):
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "{:.0f}{}".format(n, unit)
        n /= 1024
    return "{:.1f}TB".format(n)


# Results as a file or a machine-readable stream - the app's "Export this
# list..." and the CLI's --json / --csv. One record shape for every list a
# search can produce, so a script reading `findex find --json` and one
# reading `findex name --json` see the same fields.

RESULT_FIELDS = ("path", "name", "ext", "size", "modified", "kind")


def result_record(path, size, mtime, is_dir=False, snippet=None):
    """One result as a plain dict. `snippet` is included only when given -
    a content search has one, a name search does not."""
    rec = {"path": path, "name": os.path.basename(path.rstrip("\\/")) or path,
           "ext": os.path.splitext(path)[1].lower() if not is_dir else "",
           "size": None if is_dir else (size or 0),
           "modified": (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
                        if mtime else ""),
           "kind": "folder" if is_dir else "file"}
    if snippet is not None:
        rec["snippet"] = snippet.replace(">>", "").replace("<<", "")
    return rec


def write_results(records, out, fmt, group_key=None):
    """Write result records (from result_record) as csv, json or txt.

    txt is one full path per line; csv has a header and the record fields
    (plus snippet when the records carry one); json is an array of objects.
    group_key names a field that groups the records (duplicate sets): csv
    gets it as the first column, txt puts a blank line between groups, json
    nests each group as its own array.
    """
    records = list(records)
    fmt = (fmt or "txt").lower().lstrip(".")
    if fmt == "json":
        import json
        if group_key:
            groups, order = {}, []
            for r in records:
                key = r.get(group_key)
                if key not in groups:
                    groups[key] = []
                    order.append(key)
                groups[key].append({k: v for k, v in r.items()
                                    if k != group_key})
            json.dump([groups[k] for k in order], out, indent=1,
                      ensure_ascii=False)
        else:
            json.dump(records, out, indent=1, ensure_ascii=False)
        out.write("\n")
        return
    if fmt == "csv":
        import csv
        fields = list(RESULT_FIELDS)
        if any("snippet" in r for r in records):
            fields.append("snippet")
        if group_key:
            fields.insert(0, group_key)
        w = csv.writer(out)
        w.writerow(fields)
        for r in records:
            w.writerow(["" if r.get(f) is None else r.get(f) for f in fields])
        return
    if fmt != "txt":
        raise ValueError("format must be txt, csv or json, not " + fmt)
    first, last = True, None
    for r in records:
        if group_key and r.get(group_key) != last:
            if not first:
                out.write("\n")             # a blank line between sets
            last = r.get(group_key)
        first = False
        out.write(r["path"] + "\n")


def _machine_out(args):
    """The --json / --csv choice on a CLI command, or None for the usual
    console listing. stdout is switched to UTF-8 with no newline
    translation, so the CSV is byte-exact on Windows too."""
    fmt = ("json" if getattr(args, "json", False)
           else "csv" if getattr(args, "csv", False) else None)
    if fmt:
        try:
            sys.stdout.reconfigure(encoding="utf-8", newline="")
        except (AttributeError, ValueError):
            pass
    return fmt


def search_rows(conn, query, limit=25, exts=None, snippet_len=14):
    """Full-text search. Returns [(path, size, mtime, snippet, rank)] rows."""
    sql = ("SELECT f.path, f.size, f.mtime, "
           "snippet(docs, 0, '>>', '<<', ' ... ', {}) AS snip, "
           "bm25(docs) AS r "
           "FROM docs JOIN files f ON f.id = docs.rowid "
           "WHERE docs MATCH ?".format(int(snippet_len)))
    params = [query]
    if exts:
        norm = ["." + e.lstrip(".").lower() for e in exts]
        sql += " AND f.ext IN (" + ",".join("?" * len(norm)) + ")"
        params += norm
    sql += " ORDER BY r"
    if int(limit) > 0:
        sql += " LIMIT ?"
        params.append(int(limit))
    return conn.execute(sql, params).fetchall()


def name_rows(conn, pattern, limit=50, exts=None):
    """Filename search over every recorded file: [(path, size, mtime)].
    Uses the trigram filename index when the database has one - instant even
    at hundreds of thousands of files - and falls back to a plain scan."""
    like = _name_like(pattern)           # trigram prefilter (unescaped)
    exact = _name_like_exact(pattern)    # ...and the literal test
    where_ext, ext_params = "", []
    if exts:
        norm = ["." + e.lstrip(".").lower() for e in exts]
        where_ext = " AND f.ext IN (" + ",".join("?" * len(norm)) + ")"
        ext_params = norm
    tail, tail_params = " ORDER BY f.mtime DESC", []
    if int(limit) > 0:
        tail += " LIMIT ?"
        tail_params = [int(limit)]
    # a match-everything pattern gains nothing from the index
    if like.strip("%_") and get_meta(conn, "names_ready") == "1":
        try:
            return conn.execute(
                "SELECT f.path, f.size, f.mtime FROM names "
                "JOIN files f ON f.id = names.rowid "
                "WHERE names.name LIKE ? AND f.name LIKE ? ESCAPE '!'"
                + where_ext + tail,
                [like, exact] + ext_params + tail_params).fetchall()
        except sqlite3.OperationalError:
            pass
    return conn.execute(
        "SELECT f.path, f.size, f.mtime FROM files f "
        "WHERE f.name LIKE ? ESCAPE '!'" + where_ext + tail,
        [exact] + ext_params + tail_params).fetchall()


# ----------------------------------------------------------------------------
# Everything-style unified search
# ----------------------------------------------------------------------------

# A token is either plain, or carries one double-quoted section (so
# content:"exact phrase" and "two words" survive as single tokens).
_TOKEN = re.compile(r'[^\s"]*"[^"]*"|[^\s"]+')


def _is_pathish(tok):
    """Does this token look like a path scope? C:  C:\\Users  /home  \\\\nas"""
    if len(tok) >= 2 and tok[1] == ":" and tok[0].isalpha():
        return len(tok) == 2 or tok[2] in "\\/"
    return tok.startswith(("/", "\\\\", "~"))


def parse_query(text):
    """Everything-style query -> filter dict. One box does it all:

        bare word         must appear in the file/folder NAME (* ? wildcards)
        "two words"       one name term with the space kept
        content:word      must appear in the file's extracted text
        content:"a b"     exact phrase in the text
        C:   C:\\Users     only results under that drive/folder
        ext:pdf;docx      only those types
        file:  folder:    only files / only folders
        before:2020       modified before then (2020-03, 2020-03-15 and
                          15/03/2020 work too); after:2019-06 = later than
                          the whole of June 2019; since:2019-06 = from the
                          start of it; modified:2019, modified:2018..2020
        older:3y          untouched for 3 years (y w d h m); newer:30d
        size:>10mb        also size:<1kb, size:>=5mb, size:1mb..100mb
                          (kb mb gb tb; a bare size:10mb means at least)
        !anything         the same, negated: !draft  !ext:tmp  !C:\\Windows
                          !before:2020

    A date, age or size filter that is not finished yet ("before:20",
    "size:>") is ignored rather than treated as a name, so the list does
    not jump about while it is being typed.
    """
    q = {"name": [], "name_not": [], "content": [], "content_not": [],
         "paths": [], "paths_not": [], "exts": [], "exts_not": [],
         "kind": None, "when": [], "sizes": []}
    for tok in _TOKEN.findall(text or ""):
        neg = tok.startswith("!")
        if neg:
            tok = tok[1:]
        if not tok:
            continue
        low = tok.lower()
        if low.startswith("content:"):
            term = tok[8:].strip()
            if term:
                q["content_not" if neg else "content"].append(term)
            continue
        if low.startswith(_WHEN_KEYS) or low.startswith(_SIZE_KEYS):
            key, _, val = tok.partition(":")
            rng = (_size_range if low.startswith(_SIZE_KEYS)
                   else _when_range)(key.lower(), val.strip('"').strip())
            if rng:
                q["sizes" if low.startswith(_SIZE_KEYS)
                  else "when"].append(rng + (neg,))
            continue        # a half-typed one is ignored, not a name
        if low.startswith("ext:"):
            for e in re.split(r"[;,]", tok[4:]):
                e = e.strip().lstrip(".").lower()
                if e:
                    q["exts_not" if neg else "exts"].append("." + e)
            continue
        if low.startswith("path:"):
            rest = tok[5:].strip('"')
            if rest:
                q["paths_not" if neg else "paths"].append(rest)
            continue
        if low.startswith(("file:", "folder:", "folders:", "dir:")):
            q["kind"] = "file" if low.startswith("file:") else "folder"
            tok = tok.split(":", 1)[1]
            if not tok:
                continue
        if _is_pathish(tok.strip('"')):     # "C:\My Docs" is a scope too
            q["paths_not" if neg else "paths"].append(tok.strip('"'))
            continue
        q["name_not" if neg else "name"].append(tok.strip('"'))
    return q


# --- dates, ages and sizes in a query ---------------------------------------

_WHEN_KEYS = ("before:", "after:", "since:", "modified:", "date:", "dm:",
              "older:", "newer:")
_SIZE_KEYS = ("size:",)
_AGE = re.compile(r"^(\d+(?:\.\d+)?)\s*([a-z]+)$")
_AGE_UNITS = {"y": 365.25 * 86400, "year": 365.25 * 86400,
              "years": 365.25 * 86400, "yr": 365.25 * 86400,
              "mo": 30.44 * 86400, "month": 30.44 * 86400,
              "months": 30.44 * 86400, "w": 7 * 86400, "week": 7 * 86400,
              "weeks": 7 * 86400, "d": 86400, "day": 86400, "days": 86400,
              "h": 3600, "hour": 3600, "hours": 3600, "hr": 3600,
              "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60}
_SIZE = re.compile(r"^(\d+(?:\.\d+)?)\s*([kmgt]?)b?$")
_SIZE_UNITS = {"": 1, "k": 1 << 10, "m": 1 << 20, "g": 1 << 30, "t": 1 << 40}


def _period(text):
    """A date as typed -> (start, end) epoch seconds, end exclusive, for
    the whole period it names: 2020 is the year, 2020-03 the month,
    2020-03-15 (or 15/03/2020, 15.03.2020, 15-03-2020) the day; today,
    yesterday. None when it is not (yet) a date."""
    import calendar
    import datetime as _dt
    t = text.strip().lower()
    today = _dt.date.today()
    if t in ("today", "yesterday"):
        d = today - _dt.timedelta(days=1 if t == "yesterday" else 0)
        y, m, day = d.year, d.month, d.day
    else:
        m = day = None
        mt = re.match(r"^(\d{4})(?:-(\d{1,2})(?:-(\d{1,2}))?)?$", t)
        if mt:
            y, m, day = (int(mt.group(1)), mt.group(2) and int(mt.group(2)),
                         mt.group(3) and int(mt.group(3)))
        else:
            mt = re.match(r"^(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})$", t)
            if mt:                              # British: day first
                day, m, y = int(mt.group(1)), int(mt.group(2)), \
                    int(mt.group(3))
            else:
                mt = re.match(r"^(\d{1,2})[/.-](\d{4})$", t)
                if not mt:
                    return None
                m, y = int(mt.group(1)), int(mt.group(2))
    try:
        if day:
            start = _dt.datetime(y, m, day)
            end = start + _dt.timedelta(days=1)
        elif m:
            start = _dt.datetime(y, m, 1)
            end = _dt.datetime(y + (m == 12), m % 12 + 1, 1)
        else:
            start = _dt.datetime(y, 1, 1)
            end = _dt.datetime(y + 1, 1, 1)
    except ValueError:
        return None
    return time.mktime(start.timetuple()), time.mktime(end.timetuple())


def _age(text):
    """'3y', '30d', '2 weeks', '6h', '15m' -> seconds, or None."""
    mt = _AGE.match(text.strip().lower())
    if not mt or mt.group(2) not in _AGE_UNITS:
        return None
    return float(mt.group(1)) * _AGE_UNITS[mt.group(2)]


def _when_range(key, val):
    """One date filter -> (lo, hi) on mtime (either side None = open), or
    None when the value is not (yet) usable."""
    key = key.rstrip(":")
    if not val:
        return None
    if key in ("older", "newer"):
        secs = _age(val)
        if secs is None:
            return None
        cut = time.time() - secs
        return (None, cut) if key == "older" else (cut, None)
    if ".." in val:
        a, _, b = val.partition("..")
        pa, pb = _period(a), _period(b)
        if not pa or not pb:
            return None
        return (pa[0], pb[1]) if key in ("modified", "date", "dm") else None
    p = _period(val)
    if not p:
        return None
    if key == "before":
        return (None, p[0])
    if key == "after":
        return (p[1], None)
    if key == "since":
        return (p[0], None)
    return p                        # modified: / date: / dm: - within it


def _bytes(text):
    mt = _SIZE.match(text.strip().lower())
    if not mt:
        return None
    return int(float(mt.group(1)) * _SIZE_UNITS[mt.group(2)])


def _size_range(key, val):
    """size:>10mb  size:<1kb  size:>=5mb  size:1mb..100mb  size:10mb (at
    least) -> (lo, hi) in bytes, or None while half-typed."""
    v = val.strip().lower()
    if not v:
        return None
    if ".." in v:
        a, _, b = v.partition("..")
        lo, hi = _bytes(a), _bytes(b)
        return (lo, hi) if lo is not None and hi is not None else None
    op = ""
    for cand in (">=", "<=", ">", "<", "="):
        if v.startswith(cand):
            op, v = cand, v[len(cand):]
            break
    n = _bytes(v)
    if n is None:
        return None
    if op == "<":
        return (None, n)
    if op == "<=":
        return (None, n + 1)
    if op == "=":
        return (n, n + 1)
    return (n, None)                # >, >= and bare: at least


def _range_conds(col, ranges, conds, params):
    """Add 'col within range' (or NOT, when negated) for each range."""
    for lo, hi, neg in ranges:
        parts = []
        if lo is not None:
            parts.append("{} >= ?".format(col))
            params.append(lo)
        if hi is not None:
            parts.append("{} < ?".format(col))
            params.append(hi)
        if not parts:
            continue
        c = "(" + " AND ".join(parts) + ")"
        conds.append("NOT " + c if neg else c)


def _name_like(term):
    """The LIKE pattern for a name term, unescaped: what the trigram index
    can use. '_' and '%' in the term act as wildcards here, so it finds a
    superset - pair it with _name_like_exact for the real test."""
    if "*" in term or "?" in term:
        return term.replace("*", "%").replace("?", "_")
    return "%" + term + "%"


def _name_like_exact(term):
    """The same pattern with the term's own '_', '%' and '!' taken literally
    (pair it with ESCAPE '!'): my_file must not find myXfile."""
    term = like_escape(term)
    if "*" in term or "?" in term:
        return term.replace("*", "%").replace("?", "_")
    return "%" + term + "%"


def _path_prefix(p):
    """'C:' -> 'C:\\%', '/Users/x/' -> '/Users/x/%' - everything under it."""
    if p.startswith("~"):
        p = os.path.expanduser(p)
    sep = "\\" if (len(p) >= 2 and p[1] == ":") or p.startswith("\\\\") \
        else "/"
    return like_escape(p.rstrip("\\/")) + sep + "%"


def _safe_content(terms):
    """Mid-typing fallback for broken FTS syntax: the real words, each as a
    quoted prefix, operators dropped."""
    words = []
    for t in terms:
        words += [w for w in re.findall(r"\w+", t)
                  if w.upper() not in ("AND", "OR", "NOT", "NEAR")]
    return " ".join('"{}"*'.format(w) for w in words)


# --- streamed search ---------------------------------------------------------
#
# With a million rows in the index, what makes a search feel slow is not
# finding the matches - it is handing ALL of them over before showing any.
# An empty box, a one-letter search or a broad filter matches most of the
# index, and sorting and fetching a million rows takes seconds. So a search
# is handed over in pieces: the first screenful as soon as it exists, the
# rest behind it, and the caller can stop it the moment it is superseded.
#
# The order is the same as it always was (see query_rows). Getting the first
# rows of that order quickly needs one of two routes, and which is quicker
# depends on how much the query matches:
#   few matches   let SQLite find them (trigram index, type/size indexes)
#                 and sort them - milliseconds;
#   very many     walk the date index newest-first and keep what matches -
#                 the first screenful turns up at once, with no sort at all.
# Nothing says in advance which it is, so the first route gets a few
# hundredths of a second; if it has not answered by then the query is a
# broad one and the second route takes over.

PAGE = 400              # rows in the first piece: a screenful and some
STREAM_CHUNK = 20000    # rows in each later piece
FIRST_BUDGET = 0.03     # seconds a route gets to produce the first piece
_PREFIX_SMALL = 20000   # a starts-with group this small is simply sorted
_PREFIX_BIG = 100000    # ...and one this big never is

_COLS = "f.path, f.size, f.mtime, '', f.is_dir, f.id"


def _index_names(conn):
    """The indexes this database has. An index built by an older findex has
    none of the newer ones until something opens it for writing."""
    try:
        return {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
    except sqlite3.Error:
        return set()


def _first_rows(conn, sql, params, budget=None, n=PAGE):
    """Run a statement and fetch its first n rows: (cursor, rows). With a
    budget (seconds), give up and return None if they take longer."""
    cur = conn.cursor()
    if not budget:
        cur.execute(sql, params)
        return cur, cur.fetchmany(n)
    deadline = time.perf_counter() + budget
    spent = []

    def over():
        if time.perf_counter() > deadline:
            spent.append(1)
            return 1
        return 0

    conn.set_progress_handler(over, 2000)
    try:
        cur.execute(sql, params)
        return cur, cur.fetchmany(n)
    except sqlite3.OperationalError:
        if spent:
            return None
        raise
    finally:
        conn.set_progress_handler(None, 0)


def _name_bounds(prefix):
    """(lo, hi) such that every name starting with `prefix`, in any case,
    sorts in [lo, hi) under NOCASE - what lets the name index find a
    starts-with group. None when there is no usable upper end."""
    if not prefix:
        return None
    last = ord(prefix[-1]) + 1
    if last > 0x10FFFF or 0xD800 <= last <= 0xDFFF:
        return None
    return prefix, prefix[:-1] + chr(last)


def _query_parts(conn, text, exts, kind, live):
    """A query as typed -> (q, conds, params): the parsed query and the
    WHERE terms on `files f` for everything in it but content: terms."""
    q = parse_query(text)
    if exts:
        q["exts"] += ["." + e.lstrip(".").lower() for e in exts]
    if kind and not q["kind"]:
        q["kind"] = kind
    if live and q["content"]:
        last = q["content"][-1]
        if last and (last[-1].isalnum() or last[-1] == "_"):
            q["content"][-1] = last + "*"   # the word being typed matches
                                            # as a prefix while you type

    conds, params = [], []
    for t in q["name"]:
        conds.append("f.name LIKE ? ESCAPE '!'")
        params.append(_name_like_exact(t))
    for t in q["name_not"]:
        conds.append("f.name NOT LIKE ? ESCAPE '!'")
        params.append(_name_like_exact(t))
    if q["paths"]:
        conds.append("(" + " OR ".join(["f.path LIKE ? ESCAPE '!'"]
                                        * len(q["paths"])) + ")")
        params += [_path_prefix(p) for p in q["paths"]]
    for p in q["paths_not"]:
        conds.append("f.path NOT LIKE ? ESCAPE '!'")
        params.append(_path_prefix(p))
    if q["exts"]:
        conds.append("f.ext IN (" + ",".join("?" * len(q["exts"])) + ")")
        params += q["exts"]
    if q["exts_not"]:
        conds.append("f.ext NOT IN (" + ",".join("?" * len(q["exts_not"]))
                     + ")")
        params += q["exts_not"]
    if q["kind"] == "file":
        conds.append("f.is_dir=0")
    elif q["kind"] == "folder":
        conds.append("f.is_dir=1")
    _range_conds("f.mtime", q["when"], conds, params)
    _range_conds("f.size", q["sizes"], conds, params)

    if q["content_not"]:
        conds.append("f.id NOT IN (SELECT rowid FROM docs WHERE docs MATCH ?)")
        match = " ".join(q["content_not"])
        try:    # !content:don't - broken FTS syntax gets the same fallback
                # as content: does, instead of a bare "Query error"
            conn.execute("SELECT rowid FROM docs WHERE docs MATCH ? LIMIT 1",
                         [match]).fetchone()
        except sqlite3.OperationalError:
            match = _safe_content(q["content_not"]) or '"findex0nomatch0"'
        params.append(match)
    return q, conds, params


def query_stream(conn, text, limit=0, exts=None, kind=None, live=False,
                 snippet_len=18, snippets=True, stop=None):
    """One Everything-style query over the whole index, handed over in
    pieces: yields lists of (path, size, mtime, snippet, is_dir, id), the
    first as soon as there is a screenful, in the order query_rows
    documents. Stop reading whenever the rest is not wanted.

    snippets=False leaves the snippet of a content: match empty - working
    one out for every match is most of the cost of a broad content search;
    snippets_for() gets the one for a row when it is wanted.
    stop: a callable; once it returns true no further route is tried (pair
    it with conn.interrupt() from another thread to cancel a search)."""
    limit = int(limit)
    stopped = stop or (lambda: False)
    sent = [0]

    def pieces(got, skip=None):
        """Everything a (cursor, first rows) pair has, up to the limit -
        less the rows whose ids are in `skip`, which have been handed
        over already."""
        cur, rows = got
        while rows:
            if skip:
                seen = [r[5] for r in rows if r[5] in skip]
                if seen:
                    rows = [r for r in rows if r[5] not in skip]
                    skip.difference_update(seen)
                    if not rows:
                        rows = cur.fetchmany(STREAM_CHUNK)
                        continue
            if limit > 0 and sent[0] + len(rows) >= limit:
                rows = rows[:limit - sent[0]]
                sent[0] = limit
                if rows:
                    yield rows
                return
            sent[0] += len(rows)
            yield rows
            rows = cur.fetchmany(STREAM_CHUNK)

    def full():
        return limit > 0 and sent[0] >= limit

    q, conds, params = _query_parts(conn, text, exts, kind, live)

    if q["content"]:
        # content search: through the FTS table, best match first
        snip = ("snippet(docs, 0, '>>', '<<', ' ... ', {})".format(
            int(snippet_len)) if snippets else "''")
        sql = ("SELECT f.path, f.size, f.mtime, " + snip + ", f.is_dir, f.id "
               "FROM docs JOIN files f ON f.id = docs.rowid WHERE "
               + " AND ".join(["docs MATCH ?"] + conds)
               + " ORDER BY bm25(docs)")
        if limit > 0:
            sql += " LIMIT {}".format(limit)
        try:
            got = _first_rows(conn, sql, [" ".join(q["content"])] + params)
        except sqlite3.OperationalError:
            # broken FTS syntax, mid-typing: the real words, each as a prefix
            safe = _safe_content(q["content"])
            if not safe or stopped():
                raise
            got = _first_rows(conn, sql, [safe] + params)
        for piece in pieces(got):
            yield piece
        return

    # name / filter search - weighted: exact name, then starts-with, then
    # newest first. A browse with no terms at all is just newest first.
    first = q["name"][0].strip("*?").lower() if q["name"] else ""
    order, order_params = " ORDER BY +f.mtime DESC", []
    exact = "(lower(f.name) = ? OR lower(f.name) LIKE ? ESCAPE '!')"
    starts = "(f.name LIKE ? ESCAPE '!')"
    exact_params = [first, like_escape(first) + ".%"]
    starts_params = [like_escape(first) + "%"]
    if first:
        order = (" ORDER BY " + exact + " DESC, " + starts + " DESC, "
                 "+f.mtime DESC")
        order_params = exact_params + starts_params
    lim = " LIMIT {}".format(limit) if limit > 0 else ""

    # The trigram index cannot take an ESCAPE clause, so it narrows with
    # the unescaped pattern and the exact test in `conds` decides. It needs
    # three letters in a row to narrow anything.
    tri = (q["name"] and get_meta(conn, "names_ready") == "1"
           and re.search(r"[^%_]{3}", _name_like(q["name"][0])))

    def sorted_route(budget=None):
        """Let SQLite pick its way to the matches, then sort them."""
        args = params + order_params
        if tri:
            try:
                return _first_rows(
                    conn, "SELECT " + _COLS + " FROM names "
                    "JOIN files f ON f.id = names.rowid WHERE "
                    + " AND ".join(["names.name LIKE ?"] + conds) + order
                    + lim, [_name_like(q["name"][0])] + args, budget)
            except sqlite3.OperationalError:
                if stopped():
                    raise
                # no trigram support - the plain scan below still works
        sql = "SELECT " + _COLS + " FROM files f"
        if conds:
            sql += " WHERE " + " AND ".join(conds)
        return _first_rows(conn, sql + order + lim, args, budget)

    def newest_route(extra="", extra_params=(), budget=None, n=0):
        """Walk the date index newest-first, keeping what matches: all of
        it, or (n) only the first n rows."""
        where = conds + ([extra] if extra else [])
        sql = "SELECT " + _COLS + " FROM files f INDEXED BY idx_files_mtime"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY f.mtime DESC"
        if n:
            return _first_rows(conn, sql + " LIMIT {}".format(int(n)),
                               params + list(extra_params), budget, n)
        return _first_rows(conn, sql + lim, params + list(extra_params),
                           budget)

    have = _index_names(conn)
    quick = "idx_files_mtime" in have and (
        not first or "idx_files_nocase" in have)
    if not quick:
        # an index from an older findex, not yet opened for writing
        for piece in pieces(sorted_route()):
            yield piece
        return

    if not conds:
        # the whole index, newest first: straight off the date index
        for piece in pieces(newest_route()):
            yield piece
        return

    got = sorted_route(budget=FIRST_BUDGET)
    if got is not None:                 # a narrow query: all of it, sorted
        for piece in pieces(got):
            yield piece
        return
    if stopped():
        return

    # A broad one. Its first screenful, read off the indexes in the same
    # order the sort will produce; then the sort itself, for the rest.
    head = []
    for rows in _head_rows(conn, first, conds, params, exact, exact_params,
                           starts, starts_params, newest_route, stopped,
                           limit if 0 < limit < PAGE else PAGE):
        head += rows
    if stopped():
        return
    if head:
        sent[0] += len(head)
        yield head
        if full():
            return
    # ...which starts with the rows already handed over
    for piece in pieces(sorted_route(), {r[5] for r in head}):
        yield piece


def _head_rows(conn, first, conds, params, exact, exact_params, starts,
               starts_params, newest_route, stopped, want):
    """The first `want` rows of a broad name/filter search, in order, read
    off the indexes without sorting the lot: yields lists. Stops early -
    with fewer rows, or none - as soon as the next part of the order
    cannot be had quickly; the caller's full sort covers whatever is
    missing."""
    def take(got):
        return got[1][:want] if got else None

    if not first:                       # filters only: newest first
        rows = take(newest_route(budget=FIRST_BUDGET, n=want))
        if rows:
            yield rows
        return

    bounds = _name_bounds(first)
    if not bounds:
        return
    # 1. the name itself (report, report.docx): two exact spots in the
    #    name index
    spot = ("SELECT " + _COLS + " FROM files f "
            "INDEXED BY idx_files_nocase WHERE "
            + " AND ".join(["{}", exact] + conds))
    rows = take(_first_rows(
        conn, "SELECT * FROM (" + spot.format(
            "f.name = ? COLLATE NOCASE") + " UNION ALL " + spot.format(
            "f.name >= ? COLLATE NOCASE AND f.name < ? COLLATE NOCASE")
        + ") ORDER BY 3 DESC",
        [first] + exact_params + params
        + [first + ".", first + "/"] + exact_params + params, n=want))
    if rows:
        yield rows
        want -= len(rows)
        if want <= 0:
            return

    # 2. names that start with it, newest first. Few of them: read them
    #    off the name index and sort. Many: the date index finds a
    #    screenful of them sooner - unless something else in the query
    #    thins them out, when a middling number is still worth sorting.
    in_range = "f.name >= ? COLLATE NOCASE AND f.name < ? COLLATE NOCASE"
    rest_of_starts = starts + " AND NOT " + exact
    count = conn.execute(
        "SELECT COUNT(*) FROM (SELECT 1 FROM files f "
        "INDEXED BY idx_files_nocase WHERE " + in_range + " LIMIT ?)",
        list(bounds) + [_PREFIX_BIG]).fetchone()[0]
    got = None
    if count >= _PREFIX_SMALL:
        got = newest_route(rest_of_starts, starts_params + exact_params,
                           FIRST_BUDGET, want)
    if got is None and count < _PREFIX_BIG and not stopped():
        got = _first_rows(
            conn, "SELECT " + _COLS + " FROM files f "
            "INDEXED BY idx_files_nocase WHERE "
            + " AND ".join([in_range, rest_of_starts] + conds)
            + " ORDER BY +f.mtime DESC",
            list(bounds) + starts_params + exact_params + params, n=want)
    rows = take(got)
    if rows is None or stopped():
        return
    if rows:
        yield rows
        want -= len(rows)
        if want <= 0:
            return

    # 3. everything else that matches, newest first
    rows = take(newest_route("NOT " + starts, starts_params, FIRST_BUDGET,
                             want))
    if rows:
        yield rows


def query_rows(conn, text, limit=0, exts=None, kind=None, live=False,
               snippet_len=18):
    """One Everything-style query over the whole index.

    Returns [(path, size, mtime, snippet, is_dir)]. snippet is '' unless the
    query has content: terms. Results are weighted: content matches come back
    best-first (bm25), name matches exact-name first, then names starting
    with the term, then newest; a browse (no terms) is newest-first.
    """
    return [r[:5] for piece in query_stream(conn, text, limit, exts=exts,
                                            kind=kind, live=live,
                                            snippet_len=snippet_len)
            for r in piece]


def snippets_for(conn, text, ids, live=False, snippet_len=18):
    """{file id: snippet} for these rows of a content: search - what
    query_stream(snippets=False) left out. {} when the query has no
    content: terms."""
    q = _query_parts(conn, text, None, None, live)[0]
    out = {}
    ids = list(ids)
    if not q["content"] or not ids:
        return out
    sql = ("SELECT rowid, snippet(docs, 0, '>>', '<<', ' ... ', {}) "
           "FROM docs WHERE docs MATCH ?".format(int(snippet_len)))
    want = set(ids)

    def fetch(match):
        if len(ids) <= 20:          # the row being looked at: go to it
            for fid in ids:
                out.update(conn.execute(sql + " AND rowid = ?",
                                        [match, fid]).fetchall())
        else:                       # an export: one pass over the matches
            out.update(r for r in conn.execute(sql, [match])
                       if r[0] in want)

    try:
        fetch(" ".join(q["content"]))
    except sqlite3.OperationalError:
        # broken FTS syntax, mid-typing: the same fallback the search used
        safe = _safe_content(q["content"])
        if not safe:
            raise
        out.clear()
        fetch(safe)
    return out


def dupe_rows(conn, limit=0, exts=None):
    """Duplicate candidates: files sharing NAME and SIZE with at least one
    other file. Grouped in the output (biggest first) so the copies sit next
    to each other: [(path, size, mtime, copies_in_group)]."""
    inner_w, outer_w, params_in, params_out = "", "", [], []
    if exts:
        norm = ["." + e.lstrip(".").lower() for e in exts]
        marks = ",".join("?" * len(norm))
        inner_w = " AND ext IN ({})".format(marks)
        outer_w = " AND f.ext IN ({})".format(marks)
        params_in, params_out = norm, norm
    sql = ("SELECT f.path, f.size, f.mtime, d.n FROM files f JOIN "
           "(SELECT name, size, COUNT(*) AS n FROM files "
           "WHERE is_dir=0 AND size>0{} GROUP BY name, size "
           "HAVING COUNT(*) > 1) d "
           "ON f.name = d.name AND f.size = d.size "
           "WHERE f.is_dir=0{} "
           "ORDER BY f.size DESC, f.name, f.path".format(inner_w, outer_w))
    params = params_in + params_out
    if int(limit) > 0:
        sql += " LIMIT ?"
        params = params + [int(limit)]
    return conn.execute(sql, params).fetchall()


def dupe_summary(conn, exts=None):
    """(groups, files, wasted_bytes) for the same-name-same-size duplicates.
    wasted = what deleting all but one copy of each group would free."""
    where, params = "", []
    if exts:
        norm = ["." + e.lstrip(".").lower() for e in exts]
        where = " AND ext IN ({})".format(",".join("?" * len(norm)))
        params = norm
    return conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(n),0), COALESCE(SUM((n-1)*size),0) "
        "FROM (SELECT size, COUNT(*) AS n FROM files "
        "WHERE is_dir=0 AND size>0{} GROUP BY name, size "
        "HAVING COUNT(*) > 1)".format(where), params).fetchone()


def cmd_search(args):
    conn = open_db(args.db)
    try:
        rows = search_rows(conn, args.query, args.limit, args.ext)
    except sqlite3.OperationalError as exc:
        sys.stderr.write("Query error: {}\n".format(exc))
        sys.stderr.write('FTS5 syntax: word, "exact phrase", a AND b, a OR b, '
                         "a NOT b, prefix*, NEAR(a b, 5)\n")
        return 1

    fmt = _machine_out(args)
    if fmt:
        write_results((result_record(p, s, m, False, snip)
                       for p, s, m, snip, _r in rows), sys.stdout, fmt)
        return 0
    if not rows:
        print("No matches.")
        return 0

    for i, row in enumerate(rows, 1):
        path, size, mtime, snip = row[0], row[1], row[2], row[3]
        when = time.strftime("%Y-%m-%d", time.localtime(mtime))
        print("\n{:>3}. {}".format(i, path))
        print("     {}  {}".format(human(size), when))
        print("     {}".format(snip))
    print("\n{} result(s)".format(len(rows)))
    return 0


def cmd_name(args):
    conn = open_db(args.db)
    rows = name_rows(conn, args.pattern, args.limit, getattr(args, "ext", None))
    fmt = _machine_out(args)
    if fmt:
        write_results((result_record(p, s, m) for p, s, m in rows),
                      sys.stdout, fmt)
        return 0
    for i, (path, size, mtime) in enumerate(rows, 1):
        when = time.strftime("%Y-%m-%d", time.localtime(mtime))
        print("{:>4}. {:>7}  {}  {}".format(i, human(size), when, path))
    print("\n{} result(s)".format(len(rows)))
    return 0


def cmd_find(args):
    """Everything-style search - one query does names, content, paths,
    types and exclusions. See parse_query for the syntax."""
    conn = open_db(args.db)
    try:
        rows = query_rows(conn, args.query, args.limit)
    except sqlite3.OperationalError as exc:
        sys.stderr.write("Query error: {}\n".format(exc))
        return 1
    q = parse_query(args.query)
    fmt = _machine_out(args)
    if fmt:
        with_snip = bool(q["content"])
        write_results((result_record(r[0], r[1], r[2], bool(r[4]),
                                     r[3] if with_snip else None)
                       for r in rows), sys.stdout, fmt)
        return 0
    for i, r in enumerate(rows, 1):
        path, size, mtime, snip, is_dir = r[:5]
        when = time.strftime("%Y-%m-%d", time.localtime(mtime))
        print("{:>4}. {:>7}  {}  {}{}".format(
            i, "folder" if is_dir else human(size), when, path,
            "   [{:.0f}%]".format(r[5] * 100) if len(r) > 5 else ""))
        if snip:
            print("      {}".format(snip))
    print("\n{} result(s)".format(len(rows)))
    return 0


def cmd_dupes(args):
    if (getattr(args, "exact", False) or getattr(args, "near", False)
            or getattr(args, "images", False)):
        import findex_hash
        return findex_hash.cmd_dupes(args)
    conn = open_db(args.db)
    groups, files, wasted = dupe_summary(conn, getattr(args, "ext", None))
    rows = dupe_rows(conn, args.limit, getattr(args, "ext", None))
    fmt = _machine_out(args)
    if fmt:
        recs, keys = [], {}
        for path, size, mtime, n in rows:
            key = (os.path.basename(path), size)
            rec = result_record(path, size, mtime)
            rec["set"] = keys.setdefault(key, len(keys) + 1)
            recs.append(rec)
        write_results(recs, sys.stdout, fmt, group_key="set")
        return 0
    last = None
    for path, size, mtime, n in rows:
        key = (os.path.basename(path), size)
        if key != last:
            last = key
            print("\n{} - {} - {:,} copies:".format(key[0], human(size), n))
        print("    {}".format(path))
    if groups:
        print("\n{:,} duplicate set(s), {:,} files - {} reclaimable if each "
              "set kept one copy".format(groups, files, human(wasted)))
    else:
        print("No duplicates found (matched by name + size).")
    return 0


def cmd_stats(args):
    conn = open_db(args.db)
    total, chars = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(chars),0) FROM files").fetchone()
    dirs = conn.execute(
        "SELECT COUNT(*) FROM files WHERE is_dir=1").fetchone()[0]
    print("Files indexed : {:,}".format(total - dirs))
    print("Folders       : {:,}".format(dirs))
    print("Text captured : {}".format(human(chars)))
    db_size = os.path.getsize(args.db) if os.path.exists(args.db) else 0
    print("Database size : {}".format(human(db_size)))

    print("\nBy status:")
    for status, n in conn.execute(
            "SELECT status, COUNT(*) FROM files GROUP BY status "
            "ORDER BY COUNT(*) DESC"):
        print("  {:<10} {:>10,}".format(status or "unknown", n))

    print("\nTop extensions:")
    for ext, n, c in conn.execute(
            "SELECT ext, COUNT(*), COALESCE(SUM(chars),0) FROM files "
            "GROUP BY ext ORDER BY COUNT(*) DESC LIMIT 15"):
        print("  {:<8} {:>10,}  {:>9}".format(ext, n, human(c)))

    errs = conn.execute(
        "SELECT COUNT(*) FROM files WHERE status='error'").fetchone()[0]
    if errs:
        print("\nSample errors ({:,} total):".format(errs))
        for path, err in conn.execute(
                "SELECT path, error FROM files WHERE status='error' LIMIT 10"):
            print("  {}: {}".format(os.path.basename(path), err))
    return 0


def cmd_gui(args):
    """Launch the Tkinter desktop app that lives next to this script."""
    if not getattr(sys, "frozen", False):
        script_dir = os.path.dirname(os.path.realpath(__file__))
        gui_path = os.path.join(script_dir, "findex_gui.py")
        if not os.path.exists(gui_path):
            sys.stderr.write("findex_gui.py was not found next to findex.py\n")
            return 1
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
    import findex_gui
    return findex_gui.main(["--db", args.db])


def clear_index(path):
    """Start fresh: delete the index - every recorded file, all extracted
    text, and the run history. The remembered folder list is kept. The
    files on your disk are untouched."""
    roots = []
    if os.path.exists(path):
        try:
            conn = sqlite3.connect(path, timeout=5)
            try:
                try:
                    roots = conn.execute(
                        "SELECT path, added, volume_id, volume_label, mount "
                        "FROM roots").fetchall()
                except sqlite3.OperationalError:    # older table
                    roots = [r + (None, None, None) for r in conn.execute(
                        "SELECT path, added FROM roots").fetchall()]
            finally:
                conn.close()
        except sqlite3.Error:
            pass                    # no roots table, or not a database
    try:
        if os.path.exists(path):
            os.remove(path)
        for suffix in ("-wal", "-shm"):
            try:
                os.remove(path + suffix)
            except OSError:
                pass
        if roots:                   # a fresh index, but the same folders
            conn = open_db(path)
            conn.executemany("INSERT OR IGNORE INTO roots(path, added, "
                             "volume_id, volume_label, mount) "
                             "VALUES (?, ?, ?, ?, ?)", roots)
            conn.commit()
            conn.close()
        return "index deleted - the next run starts from scratch"
    except OSError:
        pass
    # something still has the file open: empty it in place instead
    conn = open_db(path)
    cur = conn.cursor()
    cur.execute("DELETE FROM docs")
    cur.execute("DELETE FROM files")
    cur.execute("DELETE FROM meta")
    conn.commit()
    conn.execute("VACUUM")
    conn.close()
    return "index emptied - the next run starts from scratch"


def cmd_clear(args):
    if not getattr(args, "yes", False):
        answer = input("Delete the ENTIRE index at {}?\nYour files on disk "
                       "are untouched. [y/N] ".format(args.db)).strip().lower()
        if answer not in ("y", "yes"):
            print("Nothing done.")
            return 0
    print(clear_index(args.db))
    return 0


def cmd_roots(args):
    """Show, add to, or trim the remembered set of locations to index.
    Also where a drive that changed letter is followed by hand: listing
    runs the same check an index run does."""
    conn = open_db(args.db)
    if args.add:
        remember_roots(conn, args.add)
    if args.forget:
        forget_roots(conn, args.forget)
    rows = []
    if findex_volumes is not None:
        if getattr(args, "restamp", False):
            n = findex_volumes.stamp(conn, force=True)
            print("Re-recorded the drive behind {} location(s).".format(n))
        findex_volumes.remap(conn, sys.stdout)
        try:
            rows = findex_volumes.describe_roots(conn)
        except Exception:                                      # noqa: BLE001
            rows = []
    if not rows:
        rows = [(p, last, "", "") for p, last in conn.execute(
            "SELECT path, last_index FROM roots ORDER BY added, path")]
    conn.close()
    if not rows:
        print("No locations remembered yet. Add some with\n"
              "    findex roots --add <folder or drive> ...\n"
              "or just run  findex index <folder> ...  once.")
        return 0
    print("Remembered for indexing ({}):".format(len(rows)))
    for path, last, label, state in rows:
        when = (time.strftime("%Y-%m-%d %H:%M", time.localtime(last))
                if last else "not indexed yet")
        note = ""
        if label:
            note += "  drive: " + label
        if state and state != "ok":
            note += "  (" + state + ")"
        print("  {}   [{}]{}".format(path, when, note))
    return 0


# ----------------------------------------------------------------------------
# File tree export - the whole index as a tree, straight from the database
# ----------------------------------------------------------------------------

_PATH_ROOT = re.compile(r"^([A-Za-z]:[\\/]?|[\\/]{1,2})")
_PATH_SPLIT = re.compile(r"[\\/]+")


def _split_path(path):
    """'D:\\a\\b' -> ('D:\\', ['a', 'b']); '/a/b' -> ('/', ['a', 'b'])."""
    m = _PATH_ROOT.match(path)
    root = m.group(1) if m else ""
    parts = [x for x in _PATH_SPLIT.split(path[len(root):]) if x]
    if root in ("\\\\", "//"):             # UNC: \\\\server\\share
        root = "\\\\"
    elif root:
        root = root.rstrip("\\/") + ("\\" if ":" in root or root.startswith("\\")
                                       else "/")
    return root, parts


def _node():
    return {"dirs": {}, "files": [], "size": 0, "count": 0}


def build_tree(rows):
    """rows of (path, is_dir, size, mtime) -> {root: node}. Every folder
    carries the total size and file count of everything beneath it."""
    roots = {}
    for path, is_dir, size, mtime in rows:
        root, parts = _split_path(path)
        node = roots.setdefault(root, _node())
        if is_dir:
            for part in parts:
                node = node["dirs"].setdefault(part, _node())
            continue
        chain = [node]
        for part in parts[:-1]:
            node = node["dirs"].setdefault(part, _node())
            chain.append(node)
        node["files"].append((parts[-1] if parts else path, size or 0, mtime))
        for n in chain:
            n["size"] += size or 0
            n["count"] += 1
    return roots


def _sorted_dirs(node):
    return sorted(node["dirs"].items(), key=lambda kv: kv[0].lower())


def _sorted_files(node):
    return sorted(node["files"], key=lambda f: f[0].lower())


def write_tree_text(roots, out):
    """The classic `tree` drawing, with folder totals."""
    def label(name, node):
        return "{}  [{}, {:,} file{}]".format(
            name, human(node["size"]), node["count"],
            "" if node["count"] == 1 else "s")

    def walk(node, prefix):
        dirs, files = _sorted_dirs(node), _sorted_files(node)
        entries = [(True, n, d) for n, d in dirs] + [(False, f[0], f) for f in files]
        for i, (is_dir, name, item) in enumerate(entries):
            last = i == len(entries) - 1
            branch = "└── " if last else "├── "
            if is_dir:
                out.write(prefix + branch + label(name + "/", item) + "\n")
                walk(item, prefix + ("    " if last else "│   "))
            else:
                out.write(prefix + branch + name + "  ({})\n".format(human(item[1])))

    for root, node in sorted(roots.items()):
        out.write(label(root, node) + "\n")
        walk(node, "")
        out.write("\n")


def write_tree_csv(rows, out):
    import csv
    w = csv.writer(out)
    w.writerow(["path", "type", "size", "modified"])
    for path, is_dir, size, mtime in rows:
        w.writerow([path, "folder" if is_dir else "file",
                    "" if is_dir else (size or 0),
                    time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
                    if mtime else ""])


def write_tree_json(roots, out):
    import json

    def conv(name, node):
        return {"name": name, "size": node["size"], "files": node["count"],
                "folders": [conv(n, d) for n, d in _sorted_dirs(node)],
                "items": [{"name": f[0], "size": f[1]}
                          for f in _sorted_files(node)]}
    json.dump([conv(r, n) for r, n in sorted(roots.items())], out,
              indent=1, ensure_ascii=False)


def export_tree(conn, out_path, fmt=None, under=None):
    """Write the index as a tree. fmt = txt / csv / json, or taken from the
    file name. Returns (folders, files) written."""
    fmt = (fmt or os.path.splitext(out_path)[1].lstrip(".").lower()
           or "txt").lower()
    if fmt not in ("txt", "csv", "json"):
        raise ValueError("format must be txt, csv or json, not " + fmt)
    sql = "SELECT path, is_dir, size, mtime FROM files"
    params = ()
    if under:
        sep = "\\" if "\\" in under or (len(under) > 1 and under[1] == ":") \
            else "/"
        sql += " WHERE path = ? OR path LIKE ? ESCAPE '!'"
        params = (under, like_escape(under.rstrip("\\/")) + sep + "%")
    rows = conn.execute(sql + " ORDER BY path", params).fetchall()
    folders = sum(1 for r in rows if r[1])
    with open(out_path, "w", encoding="utf-8", newline="") as out:
        if fmt == "csv":
            write_tree_csv(rows, out)
        elif fmt == "json":
            write_tree_json(build_tree(rows), out)
        else:
            write_tree_text(build_tree(rows), out)
    return folders, len(rows) - folders


def cmd_tree(args):
    """Export the whole index as a file tree."""
    conn = open_db_ro(args.db)
    out = args.out or os.path.join(
        downloads_dir(), "findex-tree-{}.{}".format(
            time.strftime("%Y-%m-%d"), args.format or "txt"))
    try:
        folders, files = export_tree(conn, out, args.format, args.under)
    except ValueError as exc:
        sys.stderr.write(str(exc) + "\n")
        return 2
    finally:
        conn.close()
    print("Wrote {}\n  {:,} folders, {:,} files".format(out, folders, files))
    return 0


def cmd_vacuum(args):
    conn = open_db(args.db)
    print("Optimising FTS index...")
    conn.execute("INSERT INTO docs(docs) VALUES('optimize')")
    conn.commit()
    print("Vacuuming...")
    conn.execute("VACUUM")
    conn.close()
    print("Database size: {}".format(human(os.path.getsize(args.db))))
    return 0


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------

def tool_modules():
    """The optional tool modules that sit beside this file and add their own
    subcommands (each has an add_commands(subparsers) function). Imported
    here rather than at the top because they import findex themselves.
    Plain `import` statements on purpose - PyInstaller reads them, so the
    modules are compiled into the standalone builds without being listed.
    A missing module just means its commands are absent."""
    mods = []
    try:
        import findex_hash
        mods.append(findex_hash)
    except ImportError:
        pass
    try:
        import findex_schedule
        mods.append(findex_schedule)
    except ImportError:
        pass
    return mods


REFRESH_LOG = "findex-refresh.log"   # output of console-less runs, by the db


def _headless_log(fallback, argv=None):
    """A text stream for a run that has no console: findex-refresh.log in
    the database's folder (--db is looked for in argv by hand - the parser
    has not run yet and may itself want to print). Truncated per run, so it
    is always the last run's output. `fallback` when even that fails
    (os.devnull, opened only then, when no fallback is given)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    folder = os.path.dirname(os.path.abspath(DEFAULT_DB))
    for i, a in enumerate(argv):
        if a == "--db" and i + 1 < len(argv):
            folder = os.path.dirname(os.path.abspath(argv[i + 1]))
        elif a.startswith("--db="):
            folder = os.path.dirname(os.path.abspath(a[5:]))
    try:
        return open(os.path.join(folder, REFRESH_LOG), "w", encoding="utf-8",
                    errors="replace", buffering=1)
    except OSError:
        return fallback if fallback is not None else open(os.devnull, "w")


def _machine_flags(p):
    """--json / --csv on the commands that list results, for scripts."""
    g = p.add_mutually_exclusive_group()
    g.add_argument("--json", action="store_true",
                   help="write the results as a JSON array on stdout (UTF-8)")
    g.add_argument("--csv", action="store_true",
                   help="write the results as CSV on stdout (UTF-8, header row)")


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="findex", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default=DEFAULT_DB, help="index database path")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("index", help="build or update the index")
    p.add_argument("roots", nargs="*", help="folders or drives to index "
                   "(none = the remembered ones, see 'roots')")
    p.add_argument("--workers", type=int, default=None)
    p.add_argument("--rebuild", action="store_true",
                   help="re-extract everything, ignore mtime checks")
    p.add_argument("--include-cloud", action="store_true",
                   help="extract text from OneDrive online-only files "
                        "(forces downloads; their names are indexed either way)")
    p.add_argument("--ocr", action="store_true",
                   help="OCR scanned PDFs and image files (png, jpg, tiff, "
                        "webp...) with the engine built into Windows/macOS, "
                        "or tesseract (slow; first {} pages of each)"
                        .format(OCR_MAX_PAGES))
    p.add_argument("--progress", action="store_true",
                   help="emit machine-readable @P progress lines (used by the GUI)")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("watch", help="live updates: index changes as they "
                                     "happen (until stopped)")
    p.add_argument("roots", nargs="*", help="folders or drives to watch "
                   "(none = the remembered ones)")
    p.add_argument("--include-cloud", action="store_true")
    p.add_argument("--ocr", action="store_true")
    p.set_defaults(func=cmd_watch)

    p = sub.add_parser("find", help="Everything-style search: bare words = "
                       "names, content:word, C:\\ paths, ext:pdf, "
                       "before:2020, older:3y, size:>10mb, !not")
    p.add_argument("query")
    p.add_argument("-n", "--limit", type=int, default=50)
    _machine_flags(p)
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("dupes", help="duplicate files: same name and size "
                       "(instant), --exact identical bytes, --near similar "
                       "text, --images similar pictures")
    p.add_argument("-n", "--limit", type=int, default=0)
    p.add_argument("-e", "--ext", nargs="+", help="restrict to extensions")
    p.add_argument("--exact", action="store_true",
                   help="byte-identical files, whatever they are called "
                        "(hashes size-collision candidates first)")
    p.add_argument("--near", action="store_true",
                   help="documents whose extracted text is nearly the same - "
                        "revisions of one document under different names")
    p.add_argument("--images", action="store_true",
                   help="pictures that look alike - the same photo resized, "
                        "re-saved or lightly edited (perceptual fingerprints)")
    p.add_argument("--distance", type=int, default=None, metavar="BITS",
                   help="how different two fingerprints may be and still "
                        "match: default 10 of 64 for --images, 3 for --near")
    p.add_argument("--under", metavar="FOLDER", help="only beneath this folder")
    p.add_argument("--no-hash", action="store_true",
                   help="use the hashes already stored; do not read any file")
    _machine_flags(p)
    p.set_defaults(func=cmd_dupes)

    p = sub.add_parser("search", help="full-text search of file contents")
    p.add_argument("query")
    p.add_argument("-n", "--limit", type=int, default=25)
    p.add_argument("-e", "--ext", nargs="+", help="restrict to extensions")
    _machine_flags(p)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("name", help="filename search")
    p.add_argument("pattern")
    p.add_argument("-n", "--limit", type=int, default=50)
    p.add_argument("-e", "--ext", nargs="+", help="restrict to extensions")
    _machine_flags(p)
    p.set_defaults(func=cmd_name)

    p = sub.add_parser("gui", help="open the desktop app")
    p.set_defaults(func=cmd_gui)

    p = sub.add_parser("clear", help="delete the index and start fresh")
    p.add_argument("--yes", action="store_true",
                   help="skip the confirmation prompt")
    p.set_defaults(func=cmd_clear)

    p = sub.add_parser("stats", help="index statistics")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("roots", help="the folders and drives remembered for "
                       "indexing (used by 'index' and 'watch' when given none)")
    p.add_argument("--add", nargs="+", metavar="PATH", help="remember these")
    p.add_argument("--forget", nargs="+", metavar="PATH", help="drop these")
    p.add_argument("--restamp", action="store_true",
                   help="re-record which drive each location is on - after "
                        "a drive was reformatted or replaced on purpose, so "
                        "the index stops treating the new one as a stranger")
    p.set_defaults(func=cmd_roots)

    p = sub.add_parser("tree", help="export the whole index as a file tree")
    p.add_argument("-o", "--out", help="file to write (default: Downloads/"
                   "findex-tree-DATE.txt)")
    p.add_argument("-f", "--format", choices=("txt", "csv", "json"),
                   help="txt = tree drawing (default), csv = one row per "
                   "path, json = nested")
    p.add_argument("--under", metavar="FOLDER", help="only this folder")
    p.set_defaults(func=cmd_tree)

    p = sub.add_parser("vacuum", help="optimise and compact the database")
    p.set_defaults(func=cmd_vacuum)

    for mod in tool_modules():
        mod.add_commands(sub)

    # A run with no console at all - the windowed standalone exe, or
    # pythonw, started by the background refresh (findex schedule) - has
    # None for its streams, and the first stderr.write would end it. Send
    # both to a log file beside the database instead; the last run is kept.
    if sys.stdout is None or sys.stderr is None:
        log = _headless_log(None, argv)
        sys.stdout = sys.stdout or log
        sys.stderr = sys.stderr or log

    # A file name the console/pipe encoding cannot represent must never
    # kill a run (Windows pipes default to cp1252): replace, don't raise.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass    # not a text stream

    args = ap.parse_args(argv)
    try:
        return args.func(args) or 0
    except BrokenPipeError:          # `findex stats | head` - not an error
        try:
            sys.stdout = open(os.devnull, "w")
        except OSError:
            pass
        return 0


if __name__ == "__main__":
    sys.exit(main())
