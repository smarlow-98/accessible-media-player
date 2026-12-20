"""
Accessible Media Player for Windows

A media player built for screen reader users (NVDA, JAWS, Narrator).

The installer built by GitHub Actions includes VLC's engine and FFmpeg, so
users need nothing else. To run from source:
    - Python 3.10+ (64-bit)
    - Either 64-bit VLC installed, or a 'vlc' folder next to this file
      containing libvlc.dll, libvlccore.dll and the plugins folder
    - For the file converter: ffmpeg.exe in an 'ffmpeg' folder next to this
      file, or FFmpeg installed and on your PATH
The Python packages (wxPython, python-vlc, mutagen, and accessible_output2
for screen reader speech) are installed automatically on first run.

Keyboard shortcuts (also listed in the menus):
    Ctrl+O              Open files (replaces the playlist)
    Ctrl+Shift+O        Add files to the playlist
    Ctrl+L              Open an M3U playlist
    Ctrl+S              Save the playlist as M3U
    Ctrl+Shift+C        Convert a file (MP3, WAV, FLAC, M4A, OGG, Opus, MP4, MKV)
    Ctrl+I              View and edit tags
    Ctrl+P              Play / pause
    Ctrl+Shift+P        Stop
    Ctrl+Shift+Right    Next track
    Ctrl+Shift+Left     Previous track
    Ctrl+Right/Left     Long jump forward / back (30 seconds; adjustable)
    Alt+Right/Left      Short jump forward / back (5 seconds; adjustable)
    Ctrl+PageDown/Up    Next / previous chapter
    Ctrl+Shift+L        Chapter list
    Ctrl+Shift+Up/Down  Faster / slower (0.5x to 3x, natural pitch)
    Ctrl+0              Normal speed
    Ctrl+Shift+T        Sleep timer
    Ctrl+1 / Ctrl+2     Show the player / show the library
    Ctrl+J              Progress window (conversions and library scans)
    Ctrl+Shift+J        Speak the progress of running tasks
    Ctrl+Up/Down        Volume up / down
    Ctrl+T              Announce elapsed and total time
    Ctrl+B              Add a bookmark (M4B audiobooks)
    Ctrl+Shift+B        List bookmarks for the current M4B audiobook
    Enter               Play the selected playlist item
    Delete              Remove the selected playlist item
    Alt+Up/Down         Move the selected playlist item up or down
"""
import collections
import importlib.util
import io
import json
import math
import os
import queue
import random
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import urllib.parse
import wave

try:
    import winsound
except ImportError:
    winsound = None

_STARTUP_START = time.perf_counter()
_startup_steps = []


def startup_step(name):
    """Record how long startup takes; written to startup-log.txt in the settings folder."""
    _startup_steps.append(f"{time.perf_counter() - _STARTUP_START:6.2f}s  {name}")


# ---------- first-run setup: install missing packages automatically ----------
REQUIRED = {"wx": "wxPython", "vlc": "python-vlc", "mutagen": "mutagen"}
OPTIONAL = {"accessible_output2": "accessible_output2"}


def _ensure_packages():
    missing = [pkg for mod, pkg in REQUIRED.items() if importlib.util.find_spec(mod) is None]
    extras = [pkg for mod, pkg in OPTIONAL.items() if importlib.util.find_spec(mod) is None]
    if not missing and not extras:
        return
    print("First run: installing " + ", ".join(missing + extras) + ". This may take a minute.")
    for pkg in missing + extras:
        result = subprocess.run([sys.executable, "-m", "pip", "install", pkg])
        if result.returncode != 0:
            if pkg in missing:
                print(f"Could not install {pkg}. Try running: pip install {pkg}")
                input("Press Enter to exit.")
                sys.exit(1)
            print(f"Optional package {pkg} could not be installed; speech announcements will be off.")
    importlib.invalidate_caches()


if not getattr(sys, "frozen", False):  # the built .exe already has everything
    _ensure_packages()


def bundled_vlc_dir():
    """The program's own copy of VLC (a 'vlc' folder next to it), if there is one."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    vlc_dir = os.path.join(base, "vlc")
    return vlc_dir if os.path.isfile(os.path.join(vlc_dir, "libvlc.dll")) else None


def _use_bundled_vlc():
    """Point python-vlc at the bundled copy of VLC so users don't need VLC
    installed. Falls back to an installed VLC when running from source."""
    vlc_dir = bundled_vlc_dir()
    if not vlc_dir:
        startup_step("Using an installed copy of VLC")
        return
    if hasattr(os, "add_dll_directory"):
        os.add_dll_directory(vlc_dir)
    os.environ["PATH"] = vlc_dir + os.pathsep + os.environ.get("PATH", "")
    os.environ["PYTHON_VLC_LIB_PATH"] = os.path.join(vlc_dir, "libvlc.dll")
    os.environ["PYTHON_VLC_MODULE_PATH"] = vlc_dir
    # VLC finds its plugins next to libvlccore.dll on its own. (Setting
    # VLC_PLUGIN_PATH as well made it scan the same plugins a second time.)
    os.environ.pop("VLC_PLUGIN_PATH", None)
    cache = os.path.join(vlc_dir, "plugins", "plugins.dat")
    startup_step("VLC plugin cache " + ("found" if os.path.isfile(cache) else "MISSING"))


def rebuild_vlc_cache_if_missing():
    """If VLC's plugin cache is missing (for example in the portable version),
    rebuild it in the background so the next launch is fast."""
    vlc_dir = bundled_vlc_dir()
    if not vlc_dir:
        return
    plugins = os.path.join(vlc_dir, "plugins")
    generator = os.path.join(vlc_dir, "vlc-cache-gen.exe")
    if os.path.isfile(os.path.join(plugins, "plugins.dat")) or not os.path.isfile(generator):
        return

    def work():
        try:
            subprocess.run([generator, plugins], timeout=600,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception:
            pass

    threading.Thread(target=work, daemon=True).start()


_use_bundled_vlc()

import wx
import mutagen

try:
    import vlc
except (ImportError, OSError, FileNotFoundError):
    vlc = None  # VLC itself isn't installed; handled at startup

startup_step("Python libraries loaded")

# ---------- screen reader speech ----------
# The program looks at which screen reader is actually running (NVDA, then
# JAWS, then Narrator) and talks only to that one, which is much faster than
# trying every screen reader and Windows voice in turn.
import ctypes
from ctypes import wintypes

_speaker = None
_speaker_name = None
_last_reader_check = 0.0
_main_hwnd = None


def running_process_names():
    """Names of running programs, in lower case (for example 'nvda.exe')."""
    names = set()
    if os.name != "nt":
        return names

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
                    ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
                    ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
                    ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", ctypes.c_long),
                    ("dwFlags", wintypes.DWORD), ("szExeFile", ctypes.c_wchar * 260)]

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel32.CreateToolhelp32Snapshot(2, 0)  # 2 = all processes
    if not snapshot or snapshot == wintypes.HANDLE(-1).value:
        return names
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            names.add(entry.szExeFile.lower())
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return names


class NVDAOutput:
    """Talks to NVDA directly through its controller DLL."""

    def __init__(self):
        name = "nvdaControllerClient64.dll" if ctypes.sizeof(ctypes.c_void_p) == 8 else "nvdaControllerClient32.dll"
        folders = []
        if hasattr(sys, "_MEIPASS"):
            folders.append(os.path.join(sys._MEIPASS, "accessible_output2", "lib"))
        spec = importlib.util.find_spec("accessible_output2")
        if spec is not None and spec.submodule_search_locations:
            folders += [os.path.join(p, "lib") for p in spec.submodule_search_locations]
        dll_path = next((os.path.join(f, name) for f in folders
                         if os.path.isfile(os.path.join(f, name))), None)
        if dll_path is None:
            raise RuntimeError("NVDA controller DLL not found")
        self.dll = ctypes.WinDLL(dll_path)
        self.dll.nvdaController_speakText.argtypes = [ctypes.c_wchar_p]
        if self.dll.nvdaController_testIfRunning() != 0:
            raise RuntimeError("NVDA isn't running")

    def speak(self, text, interrupt=True):
        if interrupt:
            self.dll.nvdaController_cancelSpeech()
        self.dll.nvdaController_speakText(text)


class JawsOutput:
    def __init__(self):
        from accessible_output2.outputs.jaws import Jaws
        self.jaws = Jaws()
        if not self.jaws.is_active():
            raise RuntimeError("JAWS isn't running")

    def speak(self, text, interrupt=True):
        self.jaws.speak(text, interrupt=interrupt)


class NarratorOutput:
    """Narrator has no speech API, so messages are sent as Windows UI Automation
    notifications from the program's window, which Narrator reads out."""

    def __init__(self, hwnd):
        self.hwnd = hwnd
        self.uia = ctypes.windll.UIAutomationCore
        self.oleaut = ctypes.windll.oleaut32
        self.uia.UiaHostProviderFromHwnd.argtypes = [wintypes.HWND, ctypes.POINTER(ctypes.c_void_p)]
        self.uia.UiaHostProviderFromHwnd.restype = ctypes.c_long
        self.uia.UiaRaiseNotificationEvent.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int,
                                                       ctypes.c_void_p, ctypes.c_void_p]
        self.uia.UiaRaiseNotificationEvent.restype = ctypes.c_long
        self.oleaut.SysAllocString.argtypes = [ctypes.c_wchar_p]
        self.oleaut.SysAllocString.restype = ctypes.c_void_p
        self.oleaut.SysFreeString.argtypes = [ctypes.c_void_p]

    def speak(self, text, interrupt=True):
        provider = ctypes.c_void_p()
        if self.uia.UiaHostProviderFromHwnd(self.hwnd, ctypes.byref(provider)) != 0 or not provider:
            return
        message = self.oleaut.SysAllocString(text)
        activity = self.oleaut.SysAllocString("AccessibleMediaPlayer")
        try:
            # 4 = "other" notification; 1 = important, replaces older messages, 2 = queue them
            self.uia.UiaRaiseNotificationEvent(provider, 4, 1 if interrupt else 2, message, activity)
        finally:
            self.oleaut.SysFreeString(message)
            self.oleaut.SysFreeString(activity)
            vtable = ctypes.cast(ctypes.cast(provider, ctypes.POINTER(ctypes.c_void_p))[0],
                                 ctypes.POINTER(ctypes.c_void_p))
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtable[2])(provider)  # Release


SCREEN_READERS = [  # checked in this order
    ("NVDA", "nvda.exe", lambda: NVDAOutput()),
    ("JAWS", "jfw.exe", lambda: JawsOutput()),
    ("Narrator", "narrator.exe", lambda: NarratorOutput(_main_hwnd)),
]


def init_speech(hwnd=None):
    """Connect to whichever screen reader is running right now. If it's the
    same one as last time, the existing connection is kept."""
    global _speaker, _speaker_name, _last_reader_check, _main_hwnd
    if hwnd:
        _main_hwnd = hwnd
    _last_reader_check = time.monotonic()
    running = running_process_names()
    for name, exe, connect in SCREEN_READERS:
        if exe not in running:
            continue
        if name == _speaker_name and _speaker is not None:
            return name
        try:
            _speaker, _speaker_name = connect(), name
            return name
        except Exception:
            continue
    _speaker, _speaker_name = None, None
    return None

APP_TITLE = "Accessible Media Player"

TAG_FIELDS = [
    ("title", "Title"),
    ("artist", "Artist"),
    ("album", "Album"),
    ("albumartist", "Album artist"),
    ("date", "Year"),
    ("genre", "Genre"),
    ("tracknumber", "Track number"),
]

MEDIA_EXTS = ("*.mp3;*.flac;*.ogg;*.opus;*.m4a;*.m4b;*.aac;*.wav;*.wma;"
              "*.mp4;*.mkv;*.avi;*.mov;*.wmv;*.webm;*.m4v;*.ts")
MEDIA_WILDCARD = (f"Media files and playlists|{MEDIA_EXTS};*.m3u;*.m3u8|"
                  f"Media files|{MEDIA_EXTS}|All files (*.*)|*.*")
PLAYLIST_WILDCARD = "M3U playlists (*.m3u8;*.m3u)|*.m3u8;*.m3u|All files (*.*)|*.*"
PLAYLIST_EXTS = (".m3u", ".m3u8")

# label, file extension, FFmpeg settings, whether the audio quality choice applies
FORMATS = [
    ("MP3 audio", "mp3", ["-vn", "-c:a", "libmp3lame"], True),
    ("WAV audio (uncompressed)", "wav", ["-vn", "-c:a", "pcm_s16le"], False),
    ("FLAC audio (lossless)", "flac", ["-vn", "-c:a", "flac"], False),
    ("M4A audio (AAC)", "m4a", ["-vn", "-c:a", "aac"], True),
    ("M4B audiobook (AAC)", "m4b", ["-vn", "-c:a", "aac", "-f", "mp4"], True),
    ("OGG Vorbis audio", "ogg", ["-vn", "-c:a", "libvorbis"], True),
    ("Opus audio", "opus", ["-vn", "-c:a", "libopus"], True),
    ("MP4 video (H.264)", "mp4", ["-c:v", "libx264", "-preset", "medium", "-crf", "23",
                                  "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"], False),
    ("MKV video (H.264)", "mkv", ["-c:v", "libx264", "-preset", "medium", "-crf", "23",
                                  "-c:a", "aac", "-b:a", "192k"], False),
]
BITRATES = [("128 kbps", "128k"), ("192 kbps (recommended)", "192k"),
            ("256 kbps", "256k"), ("320 kbps (best)", "320k")]
DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def announce(text):
    """Have the screen reader speak a message, if one is running."""
    # Check again every 15 seconds, in case you start or switch screen readers.
    if _main_hwnd and time.monotonic() - _last_reader_check > 15:
        init_speech()
    if _speaker:
        try:
            _speaker.speak(text, interrupt=True)
        except Exception:
            pass


def nvda_active():
    """True when NVDA is the screen reader running right now."""
    if _main_hwnd and time.monotonic() - _last_reader_check > 15:
        init_speech()
    return _speaker_name == "NVDA"


class ProgressBeeper:
    """NVDA-style progress beeps: the pitch rises as the percentage goes up,
    using NVDA's own formula (110 Hz times 2 to the power of percent/25, 40 ms)."""

    def __init__(self):
        self.cache = {}
        self.queue = queue.Queue(maxsize=1)
        self.last_time = 0.0
        if winsound is not None:
            threading.Thread(target=self.run, daemon=True).start()

    def tone(self, percent):
        percent = max(0, min(100, int(percent)))
        if percent not in self.cache:
            rate, ms = 44100, 40
            count = rate * ms // 1000
            ramp = int(rate * 0.004)  # short fade in and out, so it doesn't click
            freq = 110 * 2 ** (percent / 25)
            samples = bytearray()
            for i in range(count):
                fade = min(1.0, i / ramp, (count - 1 - i) / ramp)
                value = int(32767 * 0.3 * fade * math.sin(2 * math.pi * freq * i / rate))
                samples += struct.pack("<h", value)
            buf = io.BytesIO()
            with wave.open(buf, "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(bytes(samples))
            self.cache[percent] = buf.getvalue()
        return self.cache[percent]

    def beep(self, percent):
        if winsound is None:
            return
        now = time.monotonic()
        if now - self.last_time < 0.15:
            return
        self.last_time = now
        data = self.tone(percent)
        try:
            self.queue.get_nowait()  # only the newest beep matters
        except queue.Empty:
            pass
        try:
            self.queue.put_nowait(data)
        except queue.Full:
            pass

    def run(self):
        while True:
            data = self.queue.get()
            try:
                winsound.PlaySound(data, winsound.SND_MEMORY | winsound.SND_NODEFAULT)
            except Exception:
                pass


def fmt_time(ms):
    if ms is None or ms < 0:
        return "0:00"
    s = int(ms) // 1000
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


def is_url(path):
    return "://" in path


def title_for(path):
    """A friendly name for a file: 'Title by Artist' from its tags, or its file name."""
    if is_url(path):
        return path
    try:
        audio = mutagen.File(path, easy=True)
        if audio is not None and audio.tags is not None:
            title = (audio.get("title") or [None])[0]
            artist = (audio.get("artist") or [None])[0]
            if title:
                return f"{title} by {artist}" if artist else title
    except Exception:
        pass
    return os.path.splitext(os.path.basename(path))[0]


def read_m3u(path):
    """Read an M3U or M3U8 playlist. Returns a list of {"path", "title"} items."""
    raw = open(path, "rb").read()
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    folder = os.path.dirname(os.path.abspath(path))
    items, pending_title = [], None
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            pending_title = line.split(",", 1)[1].strip() if "," in line else None
            continue
        if line.startswith("#"):
            continue
        if line.lower().startswith("file:///"):
            entry = urllib.parse.unquote(line[8:]).replace("/", os.sep)
        elif is_url(line):
            entry = line  # internet stream
        else:
            entry = line.replace("/", os.sep)
            if not os.path.isabs(entry):
                entry = os.path.normpath(os.path.join(folder, entry))
        items.append({"path": entry, "title": pending_title})
        pending_title = None
    return items


def write_m3u(path, items):
    """Save a playlist as M3U (UTF-8), using paths relative to the playlist when possible."""
    folder = os.path.dirname(os.path.abspath(path))
    lines = ["#EXTM3U"]
    for item in items:
        entry = item["path"]
        if not is_url(entry):
            try:
                entry = os.path.relpath(entry, folder)
            except ValueError:
                pass  # on a different drive: keep the full path
        lines.append(f"#EXTINF:-1,{item['title']}")
        lines.append(entry)
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def is_m4b(path):
    return not is_url(path) and path.lower().endswith(".m4b")


def settings_folder():
    folder = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "AccessibleMediaPlayer")
    os.makedirs(folder, exist_ok=True)
    return folder


def load_bookmarks():
    try:
        with open(os.path.join(settings_folder(), "bookmarks.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_bookmarks(data):
    path = os.path.join(settings_folder(), "bookmarks.json")
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.replace(path + ".tmp", path)


SETTINGS_DEFAULTS = {"jump_short": 5, "jump_long": 30, "speed": 1.0, "announce_chapters": True,
                     "progress_beeps": True}
JUMP_CHOICES = [5, 10, 15, 20, 30, 45, 60, 90, 120, 300]
SPEED_CHOICES = [0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0, 2.5, 3.0]
SLEEP_CHOICES = [  # label, minutes, or a special kind
    ("Off", None), ("5 minutes", 5), ("10 minutes", 10), ("15 minutes", 15),
    ("20 minutes", 20), ("30 minutes", 30), ("45 minutes", 45), ("1 hour", 60),
    ("1 hour 30 minutes", 90), ("2 hours", 120),
    ("End of current chapter", "chapter"), ("End of current track", "track"),
]
SLEEP_FADE_SECONDS = 8


def load_settings():
    settings = dict(SETTINGS_DEFAULTS)
    try:
        with open(os.path.join(settings_folder(), "settings.json"), encoding="utf-8") as f:
            settings.update(json.load(f))
    except Exception:
        pass
    if "library_folders" not in settings:
        settings["library_folders"] = default_library_folders()
    return settings


def save_settings(settings):
    try:
        path = os.path.join(settings_folder(), "settings.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(settings, f, indent=1)
        os.replace(path + ".tmp", path)
    except Exception as e:
        print("Couldn't save settings:", e)


def seconds_label(seconds):
    if seconds % 60 == 0 and seconds >= 60:
        minutes = seconds // 60
        return f"{minutes} minute" + ("" if minutes == 1 else "s")
    return f"{seconds} seconds"


def speed_label(rate):
    text = f"{rate:.2f}".rstrip("0").rstrip(".")
    return "normal speed" if abs(rate - 1.0) < 0.001 else f"{text} times speed"


def parse_ffmetadata_chapters(text):
    """Chapters from FFmpeg's metadata format, as [{"ms": ..., "title": ...}]."""
    chapters, current = [], None
    for line in text.splitlines():
        line = line.rstrip("\r")
        if line == "[CHAPTER]":
            current = {"num": 1, "den": 1000, "start": 0, "title": None}
            chapters.append(current)
        elif line.startswith("["):
            current = None
        elif current is not None and "=" in line:
            key, value = line.split("=", 1)
            if key == "TIMEBASE" and "/" in value:
                num, den = value.split("/", 1)
                current["num"], current["den"] = int(num), int(den)
            elif key == "START":
                current["start"] = int(value)
            elif key.lower() == "title":
                current["title"] = re.sub(r"\\(.)", r"\1", value)
    return [{"ms": int(c["start"] * c["num"] * 1000 / c["den"]), "title": c["title"]}
            for c in chapters]


def read_chapters(path):
    """Read a file's chapters with FFmpeg (or mutagen as a fallback)."""
    if is_url(path):
        return []
    chapters = []
    ffmpeg = find_ffmpeg()
    if ffmpeg:
        try:
            result = subprocess.run(
                [ffmpeg, "-hide_banner", "-nostdin", "-i", path, "-f", "ffmetadata", "-"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            chapters = parse_ffmetadata_chapters(result.stdout)
        except Exception:
            chapters = []
    if not chapters:
        try:
            from mutagen.mp4 import MP4
            chapters = [{"ms": int(c.start * 1000), "title": c.title}
                        for c in (MP4(path).chapters or [])]
        except Exception:
            chapters = []
    chapters.sort(key=lambda c: c["ms"])
    for n, c in enumerate(chapters):
        if not c["title"]:
            c["title"] = f"Chapter {n + 1}"
    return chapters if len(chapters) > 1 else []


def bookmark_key(path):
    return os.path.normcase(os.path.abspath(path))


def find_ffmpeg():
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    bundled = os.path.join(base, "ffmpeg", "ffmpeg.exe")
    if os.path.isfile(bundled):
        return bundled
    return shutil.which("ffmpeg")


class TagDialog(wx.Dialog):
    """Shows file info and editable tags. Labels are created right before
    each text box so screen readers read the label with the field."""

    def __init__(self, parent, path, audio):
        super().__init__(parent, title=f"Tags - {os.path.basename(path)}")
        self.audio = audio
        self.fields = {}

        grid = wx.FlexGridSizer(cols=2, vgap=6, hgap=8)
        grid.AddGrowableCol(1)
        for key, label in TAG_FIELDS:
            lbl = wx.StaticText(self, label=f"{label}:")
            ctrl = wx.TextCtrl(self, value=self._get(key), size=(320, -1), name=label)
            grid.Add(lbl, 0, wx.ALIGN_CENTER_VERTICAL)
            grid.Add(ctrl, 1, wx.EXPAND)
            self.fields[key] = ctrl

        info_lbl = wx.StaticText(self, label="File information:")
        info = wx.TextCtrl(self, value=self._info_text(path),
                           style=wx.TE_MULTILINE | wx.TE_READONLY, size=(-1, 110),
                           name="File information")

        note = wx.StaticText(self, label="Separate multiple values with a semicolon.")
        buttons = self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL)
        self.FindWindowById(wx.ID_OK).SetLabel("&Save")

        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(grid, 0, wx.EXPAND | wx.ALL, 10)
        root.Add(note, 0, wx.LEFT | wx.RIGHT, 10)
        root.Add(info_lbl, 0, wx.LEFT | wx.TOP, 10)
        root.Add(info, 1, wx.EXPAND | wx.ALL, 10)
        root.Add(buttons, 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizerAndFit(root)
        self.fields["title"].SetFocus()

    def _get(self, key):
        try:
            return "; ".join(self.audio[key])
        except (KeyError, TypeError, ValueError):
            return ""

    def _info_text(self, path):
        i = self.audio.info
        lines = [f"Format: {type(self.audio).__name__.replace('Easy', '')}"]
        if getattr(i, "length", None):
            lines.append(f"Length: {fmt_time(int(i.length * 1000))}")
        if getattr(i, "bitrate", None):
            lines.append(f"Bitrate: {i.bitrate // 1000} kbps")
        if getattr(i, "sample_rate", None):
            lines.append(f"Sample rate: {i.sample_rate} Hz")
        if getattr(i, "channels", None):
            lines.append(f"Channels: {i.channels}")
        lines.append(f"Size: {os.path.getsize(path) / 1_048_576:.1f} MB")
        if self.audio.tags is None:
            lines.append("This file has no tags yet. Fill in the fields and save to add them.")
        return "\n".join(lines)

    def save(self):
        if self.audio.tags is None:
            self.audio.add_tags()
        for key, ctrl in self.fields.items():
            value = ctrl.GetValue().strip()
            if value:
                self.audio[key] = [v.strip() for v in value.split(";") if v.strip()]
            else:
                try:
                    del self.audio[key]
                except KeyError:
                    pass
        self.audio.save()



class ConvertDialog(wx.Dialog):
    """Chooses what to convert. The conversion itself runs in the background
    and shows up in the progress window (Ctrl+J). Every label is created right
    before its control so screen readers read them together."""

    def __init__(self, parent, ffmpeg, source="", busy_paths=()):
        super().__init__(parent, title="Convert file",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.ffmpeg = ffmpeg
        self.busy_paths = {os.path.normcase(os.path.abspath(p)) for p in busy_paths}
        self.output_edited = False
        self.spec = None

        grid = wx.FlexGridSizer(cols=3, vgap=8, hgap=8)
        grid.AddGrowableCol(1)

        grid.Add(wx.StaticText(self, label="Source file:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.source = wx.TextCtrl(self, value=source, size=(420, -1), name="Source file")
        grid.Add(self.source, 1, wx.EXPAND)
        self.source_btn = wx.Button(self, label="&Browse for source...")
        grid.Add(self.source_btn)

        grid.Add(wx.StaticText(self, label="Convert to:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.fmt = wx.Choice(self, choices=[f[0] for f in FORMATS], name="Convert to")
        self.fmt.SetSelection(0)
        grid.Add(self.fmt, 1, wx.EXPAND)
        grid.AddSpacer(0)

        grid.Add(wx.StaticText(self, label="Audio quality:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.quality = wx.Choice(self, choices=[b[0] for b in BITRATES], name="Audio quality")
        self.quality.SetSelection(1)
        grid.Add(self.quality, 1, wx.EXPAND)
        grid.AddSpacer(0)

        grid.Add(wx.StaticText(self, label="Save as:"), 0, wx.ALIGN_CENTER_VERTICAL)
        self.output = wx.TextCtrl(self, size=(420, -1), name="Save as")
        grid.Add(self.output, 1, wx.EXPAND)
        self.output_btn = wx.Button(self, label="C&hoose where to save...")
        grid.Add(self.output_btn)

        note = wx.StaticText(self, label="The conversion runs in the background, so you can keep "
                                         "using the player. Press Control J to see its progress.")
        self.convert_btn = wx.Button(self, label="&Convert")
        close_btn = wx.Button(self, wx.ID_CANCEL, "Close")
        self.convert_btn.SetDefault()

        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.Add(self.convert_btn, 0, wx.RIGHT, 8)
        buttons.Add(close_btn)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(grid, 0, wx.EXPAND | wx.ALL, 10)
        root.Add(note, 0, wx.LEFT | wx.RIGHT, 10)
        root.Add(buttons, 0, wx.ALIGN_RIGHT | wx.ALL, 10)
        self.SetSizerAndFit(root)

        self.source.Bind(wx.EVT_TEXT, lambda e: self.update_output())
        self.output.Bind(wx.EVT_TEXT, self.on_output_typed)
        self.fmt.Bind(wx.EVT_CHOICE, self.on_format)
        self.source_btn.Bind(wx.EVT_BUTTON, self.on_browse_source)
        self.output_btn.Bind(wx.EVT_BUTTON, self.on_browse_output)
        self.convert_btn.Bind(wx.EVT_BUTTON, self.on_convert)

        self.update_output()
        (self.fmt if source else self.source).SetFocus()

    # ----- choosing files and formats -----
    def current_format(self):
        return FORMATS[self.fmt.GetSelection()]

    def update_output(self):
        src = self.source.GetValue().strip()
        ext = self.current_format()[1]
        if self.output_edited:
            out = self.output.GetValue().strip()
            if out:
                self.output.ChangeValue(os.path.splitext(out)[0] + "." + ext)
            return
        if not src:
            self.output.ChangeValue("")
            return
        if is_url(src):
            folder, base = os.path.join(os.path.expanduser("~"), "Music"), "converted"
        else:
            folder = os.path.dirname(os.path.abspath(src))
            base = os.path.splitext(os.path.basename(src))[0]
        out = os.path.join(folder, f"{base}.{ext}")
        if not is_url(src) and os.path.normcase(os.path.abspath(out)) == os.path.normcase(os.path.abspath(src)):
            out = os.path.join(folder, f"{base} (converted).{ext}")
        self.output.ChangeValue(out)

    def on_output_typed(self, evt):
        self.output_edited = bool(self.output.GetValue().strip())

    def on_format(self, evt):
        self.quality.Enable(self.current_format()[3])
        self.update_output()

    def on_browse_source(self, evt):
        with wx.FileDialog(self, "Choose a file to convert", wildcard=MEDIA_WILDCARD,
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.source.SetValue(dlg.GetPath())

    def on_browse_output(self, evt):
        label, ext = self.current_format()[0], self.current_format()[1]
        current = self.output.GetValue().strip()
        with wx.FileDialog(self, "Save the converted file as", wildcard=f"{label} (*.{ext})|*.{ext}",
                           defaultDir=os.path.dirname(current) if current else "",
                           defaultFile=os.path.basename(current) if current else "",
                           style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                path = dlg.GetPath()
                if not path.lower().endswith("." + ext):
                    path += "." + ext
                self.output.ChangeValue(path)
                self.output_edited = True

    def on_convert(self, evt):
        src = self.source.GetValue().strip()
        dst = self.output.GetValue().strip()
        if not src or (not is_url(src) and not os.path.isfile(src)):
            wx.MessageBox("Choose a source file that exists.", "Convert file", wx.ICON_WARNING, self)
            return self.source.SetFocus()
        if not dst:
            wx.MessageBox("Choose where to save the converted file.", "Convert file",
                          wx.ICON_WARNING, self)
            return self.output.SetFocus()
        dst_key = os.path.normcase(os.path.abspath(dst))
        if not is_url(src) and os.path.normcase(os.path.abspath(src)) == dst_key:
            wx.MessageBox("The converted file needs a different name from the source file.",
                          "Convert file", wx.ICON_WARNING, self)
            return self.output.SetFocus()
        if dst_key in self.busy_paths:
            wx.MessageBox("Another conversion is already saving to that file. Choose a different "
                          "name.", "Convert file", wx.ICON_WARNING, self)
            return self.output.SetFocus()
        if os.path.exists(dst) and wx.MessageBox(
                f"{os.path.basename(dst)} already exists. Replace it?", "Convert file",
                wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self) != wx.YES:
            return

        label, ext, args, uses_bitrate = self.current_format()
        cmd = [self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", src] + list(args)
        if uses_bitrate:
            cmd += ["-b:a", BITRATES[self.quality.GetSelection()][1]]
        cmd += ["-map_metadata", "0", "-progress", "pipe:1", "-nostats", dst]
        self.spec = {"cmd": cmd, "src": src, "dst": dst, "label": label}
        self.EndModal(wx.ID_OK)


# ---------- background tasks and the progress window ----------
def eta_text(seconds):
    seconds = int(seconds)
    if seconds < 60:
        return "less than a minute left"
    minutes = (seconds + 30) // 60
    if minutes < 60:
        return f"about {minutes} minute{'s' if minutes != 1 else ''} left"
    hours, minutes = divmod(minutes, 60)
    text = f"about {hours} hour{'s' if hours != 1 else ''}"
    if minutes:
        text += f" {minutes} minute{'s' if minutes != 1 else ''}"
    return text + " left"


class Job:
    """One background task, such as a conversion or a library scan."""

    def __init__(self, title, kind, quiet_seconds=0):
        self.title = title
        self.kind = kind  # "convert" or "scan"
        self.state = "waiting"  # waiting, running, done, failed or cancelled
        self.percent = None  # None while there's no percentage yet
        self.status = "Waiting to start"
        self.detail = ""  # longer text, such as FFmpeg's error message
        self.result_path = None
        self.cancel_event = threading.Event()
        self.on_cancel = None  # called on the main thread when Cancel is pressed
        self.started = time.monotonic()
        # Short automatic tasks (like the library check at start-up) don't beep
        # unless they take longer than this.
        self.quiet_until = self.started + quiet_seconds
        self.announce_milestones = False
        self.spoken_milestone = 0
        self.row = None

    @property
    def active(self):
        return self.state in ("waiting", "running")

    def display(self):
        if self.state == "running" and self.percent is not None:
            return f"{self.percent} percent. {self.status}"
        return self.status


class JobManager:
    """Keeps track of background tasks and shows them in the progress window."""

    def __init__(self, frame):
        self.frame = frame
        self.jobs = []
        self.window = None
        self.beeper = ProgressBeeper()
        self.convert_queue = []  # conversions run one at a time, in order
        self.converting = None

    # ----- the list of tasks -----
    def add(self, job):
        self.jobs.append(job)
        if self.window:
            self.window.add_row(job)

    def remove(self, job):
        if job.active or job not in self.jobs:
            return
        self.jobs.remove(job)
        try:
            if self.window:
                self.window.remove_row(job)
        except RuntimeError:  # the window is closing
            pass

    def clear_finished(self):
        for job in [j for j in self.jobs if not j.active]:
            self.remove(job)

    def refresh(self, job):
        try:
            if job.row:
                job.row.refresh()
        except RuntimeError:  # the window is closing
            job.row = None

    def set_running(self, job, status):
        job.state = "running"
        job.status = status
        job.started = time.monotonic()
        self.refresh(job)

    def update(self, job, percent=None, status=None):
        """Called on the main thread with new progress for a task."""
        if job not in self.jobs or not job.active:
            return
        if status is not None:
            job.status = status
        if percent is not None:
            percent = max(0, min(100, int(percent)))
            if percent != job.percent:
                job.percent = percent
                self.progress_feedback(job)
        self.refresh(job)

    def finish(self, job, state, status, detail=""):
        job.state = state
        job.status = status
        job.detail = detail
        if state == "done":
            job.percent = 100
        self.refresh(job)
        if job.kind == "scan" and state != "failed":
            wx.CallLater(10000, self.remove, job)  # tidy away finished scans

    def cancel(self, job):
        if not job.active:
            return
        job.cancel_event.set()
        if job in self.convert_queue:  # hadn't started yet
            self.convert_queue.remove(job)
            self.finish(job, "cancelled", "Cancelled before it started.")
            self.update_queue_positions()
            return
        job.status = "Cancelling..."
        self.refresh(job)
        if job.on_cancel:
            job.on_cancel()

    def cancel_all(self):
        for job in list(self.jobs):
            if job.active:
                job.cancel_event.set()
                if job.on_cancel:
                    try:
                        job.on_cancel()
                    except Exception:
                        pass

    def active_destinations(self):
        return [j.spec["dst"] for j in self.jobs if j.kind == "convert" and j.active]

    # ----- beeps and spoken progress -----
    def beep_job(self):
        """Beeps follow one task at a time: the oldest running one with a percentage."""
        for job in self.jobs:
            if job.state == "running" and job.percent is not None:
                return job
        return None

    def progress_feedback(self, job):
        if job is not self.beep_job():
            return
        if nvda_active():
            if not self.frame.settings.get("progress_beeps", True):
                return
            if time.monotonic() < job.quiet_until:
                return
            # While the progress window is in front, NVDA beeps for its progress
            # bars by itself, so the player stays quiet to avoid double beeps.
            if self.window and self.window.IsShown() and self.window.IsActive():
                return
            self.beeper.beep(job.percent)
        elif job.announce_milestones:
            # JAWS, Narrator or no screen reader: speak every quarter instead.
            milestone = job.percent - job.percent % 25
            if 0 < milestone < 100 and milestone > job.spoken_milestone:
                job.spoken_milestone = milestone
                announce(f"{job.title}: {milestone} percent")

    def summary(self):
        active = [j for j in self.jobs if j.active]
        if not active:
            return "No tasks running"
        return ". ".join(f"{j.title}: {j.display()}" for j in active)

    # ----- the window -----
    def show_window(self):
        if not self.window:
            self.window = ProgressWindow(self.frame, self)
        self.window.show_and_focus()

    # ----- conversions -----
    def start_conversion(self, spec):
        job = Job(f"Convert {os.path.basename(spec['src'])} to {spec['label']}", "convert")
        job.spec = spec
        job.announce_milestones = True
        job.on_cancel = lambda: self.stop_process(job)
        self.add(job)
        self.convert_queue.append(job)
        self.update_queue_positions()
        self.next_conversion()
        return job

    def update_queue_positions(self):
        for n, job in enumerate(self.convert_queue):
            ahead = n + (1 if self.converting else 0)
            job.status = (f"Waiting: {ahead} conversion{'s' if ahead != 1 else ''} ahead of it"
                          if ahead else "Waiting to start")
            self.refresh(job)

    def next_conversion(self):
        if self.converting or not self.convert_queue:
            return
        job = self.convert_queue.pop(0)
        self.converting = job
        self.set_running(job, "Starting")
        self.update_queue_positions()
        threading.Thread(target=self.convert_worker, args=(job,), daemon=True).start()

    @staticmethod
    def stop_process(job):
        proc = getattr(job, "proc", None)
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass

    def convert_worker(self, job):
        duration = [None]
        tail = collections.deque(maxlen=20)
        try:
            job.proc = subprocess.Popen(
                job.spec["cmd"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace",
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            wx.CallAfter(self.conversion_done, job, -1, [str(e)])
            return
        if job.cancel_event.is_set():
            self.stop_process(job)

        def read_errors():
            for line in job.proc.stderr:
                tail.append(line.rstrip())
                if duration[0] is None:
                    m = DURATION_RE.search(line)
                    if m:
                        h, mi, s = m.groups()
                        duration[0] = int(h) * 3600 + int(mi) * 60 + float(s)

        reader = threading.Thread(target=read_errors, daemon=True)
        reader.start()
        last_report = 0.0
        for line in job.proc.stdout:
            key, _, value = line.strip().partition("=")
            if key not in ("out_time_us", "out_time_ms"):
                continue
            try:
                done_seconds = int(value) / 1_000_000
            except ValueError:
                continue
            now = time.monotonic()
            if now - last_report < 0.25:
                continue
            last_report = now
            if duration[0]:
                percent = max(0, min(99, int(done_seconds * 100 / duration[0])))
                elapsed = now - job.started
                status = (eta_text(elapsed * (100 - percent) / percent)
                          if percent >= 2 else "Working out how long it will take")
                wx.CallAfter(self.update, job, percent, status)
            else:
                wx.CallAfter(self.update, job, None,
                             f"Converting: {fmt_time(done_seconds * 1000)} done")
        code = job.proc.wait()
        reader.join(timeout=2)
        wx.CallAfter(self.conversion_done, job, code, list(tail))

    @staticmethod
    def remove_partial(path):
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass

    def conversion_done(self, job, code, tail):
        dst = job.spec["dst"]
        name = os.path.basename(dst)
        if job.cancel_event.is_set():
            self.remove_partial(dst)
            self.finish(job, "cancelled", "Cancelled. The unfinished file was removed.")
            announce(f"Conversion cancelled: {name}")
        elif code == 0:
            job.result_path = dst
            self.finish(job, "done", f"Finished. Saved as {dst}")
            announce(f"Conversion finished: {name}")
        else:
            self.remove_partial(dst)
            lines = [line for line in tail if line.strip()]
            reason = lines[-1] if lines else "FFmpeg stopped with an error"
            self.finish(job, "failed", f"Failed: {reason}", "\n".join(lines[-8:]))
            announce(f"Conversion failed: {name}")
        if self.converting is job:
            self.converting = None
        self.next_conversion()


class JobRow(wx.Panel):
    """One task in the progress window. Tab moves through its status text and buttons."""

    def __init__(self, parent, manager, job):
        super().__init__(parent)
        self.manager, self.job = manager, job
        box = wx.StaticBoxSizer(wx.VERTICAL, self, job.title)  # read as a group name
        owner = box.GetStaticBox()
        status_lbl = wx.StaticText(owner, label="Status:")
        self.text = wx.TextCtrl(owner, style=wx.TE_READONLY, name="Status")
        progress_lbl = wx.StaticText(owner, label="Progress:")
        self.gauge = wx.Gauge(owner, range=100, name="Progress")
        self.cancel_btn = wx.Button(owner, label="Cancel")
        self.play_btn = wx.Button(owner, label="Play")
        self.folder_btn = wx.Button(owner, label="Open file location")
        self.details_btn = wx.Button(owner, label="Details")
        self.remove_btn = wx.Button(owner, label="Remove from list")

        line = wx.BoxSizer(wx.HORIZONTAL)
        line.Add(status_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        line.Add(self.text, 1)
        gauge_line = wx.BoxSizer(wx.HORIZONTAL)
        gauge_line.Add(progress_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        gauge_line.Add(self.gauge, 1, wx.ALIGN_CENTER_VERTICAL)
        self.buttons = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.cancel_btn, self.play_btn, self.folder_btn, self.details_btn, self.remove_btn):
            self.buttons.Add(b, 0, wx.RIGHT, 6)
        box.Add(line, 0, wx.EXPAND | wx.ALL, 4)
        box.Add(gauge_line, 0, wx.EXPAND | wx.ALL, 4)
        box.Add(self.buttons, 0, wx.ALL, 4)
        self.SetSizer(box)

        self.cancel_btn.Bind(wx.EVT_BUTTON, lambda e: manager.cancel(job))
        self.play_btn.Bind(wx.EVT_BUTTON, lambda e: manager.frame.play_converted(job.result_path))
        self.folder_btn.Bind(wx.EVT_BUTTON, lambda e: subprocess.Popen(
            f'explorer /select,"{job.result_path}"'))
        self.details_btn.Bind(wx.EVT_BUTTON, self.on_details)
        self.remove_btn.Bind(wx.EVT_BUTTON, lambda e: manager.remove(job))
        self.last_state = None
        self.refresh()

    def refresh(self):
        job = self.job
        text = job.display()
        if self.text.GetValue() != text:
            self.text.ChangeValue(text)
        if job.percent is not None and self.gauge.GetValue() != job.percent:
            self.gauge.SetValue(job.percent)
        elif job.percent is None and job.state == "running":
            self.gauge.Pulse()
        if job.state != self.last_state:
            self.last_state = job.state
            self.update_buttons()

    def update_buttons(self):
        job = self.job
        focus = wx.Window.FindFocus()
        wanted = {
            self.cancel_btn: job.active,
            self.play_btn: job.state == "done" and bool(job.result_path),
            self.folder_btn: job.state == "done" and bool(job.result_path),
            self.details_btn: job.state == "failed" and bool(job.detail),
            self.remove_btn: not job.active,
        }
        for button, show in wanted.items():
            button.Show(show)
        self.Layout()
        if focus in wanted and not wanted[focus]:
            self.text.SetFocus()  # the focused button went away
        self.GetParent().FitInside()

    def pulse(self):
        if self.job.state == "running" and self.job.percent is None:
            self.gauge.Pulse()

    def on_details(self, evt):
        wx.MessageBox(f"{self.job.title}\n\n{self.job.status}\n\nDetails from FFmpeg:\n{self.job.detail}",
                      "Task details", wx.ICON_INFORMATION, self)


class ProgressWindow(wx.Frame):
    """A separate window listing background tasks. It doesn't block the player:
    switch back with Alt+Tab, or press Escape to hide it. Tasks keep running."""

    def __init__(self, frame, manager):
        super().__init__(frame, title=f"Progress - {APP_TITLE}", size=(680, 440))
        self.frame, self.manager = frame, manager
        panel = wx.Panel(self)
        self.scroll = wx.ScrolledWindow(panel, style=wx.VSCROLL | wx.TAB_TRAVERSAL)
        self.scroll.SetScrollRate(0, 20)
        self.rows = wx.BoxSizer(wx.VERTICAL)
        self.empty = wx.StaticText(self.scroll, label="No tasks right now.")
        self.rows.Add(self.empty, 0, wx.ALL, 10)
        self.scroll.SetSizer(self.rows)
        clear_btn = wx.Button(panel, label="Clear &finished")
        close_btn = wx.Button(panel, label="&Close")
        self.close_btn = close_btn
        bottom = wx.BoxSizer(wx.HORIZONTAL)
        bottom.Add(clear_btn, 0, wx.RIGHT, 8)
        bottom.Add(close_btn)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(self.scroll, 1, wx.EXPAND | wx.ALL, 6)
        root.Add(bottom, 0, wx.ALIGN_RIGHT | wx.ALL, 8)
        panel.SetSizer(root)

        clear_btn.Bind(wx.EVT_BUTTON, lambda e: self.on_clear())
        close_btn.Bind(wx.EVT_BUTTON, lambda e: self.hide())
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.Bind(wx.EVT_CHAR_HOOK, self.on_key)
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, lambda e: self.pulse(), self.timer)
        self.timer.Start(200)
        for job in manager.jobs:
            self.add_row(job)

    def add_row(self, job):
        row = JobRow(self.scroll, self.manager, job)
        job.row = row
        self.rows.Add(row, 0, wx.EXPAND | wx.ALL, 6)
        self.empty.Hide()
        self.relayout()

    def remove_row(self, job):
        row, job.row = job.row, None
        if not row:
            return
        focus = wx.Window.FindFocus()
        had_focus = focus is not None and (focus is row or row.IsDescendant(focus))
        rows = [j.row for j in self.manager.jobs if j.row]
        row.Destroy()
        self.empty.Show(not rows)
        self.relayout()
        if had_focus and self.IsActive():
            (rows[0].text if rows else self.close_btn).SetFocus()

    def relayout(self):
        self.scroll.Layout()
        self.scroll.FitInside()

    def pulse(self):
        for job in self.manager.jobs:
            if job.row:
                job.row.pulse()

    def on_clear(self):
        self.manager.clear_finished()
        announce("Finished tasks cleared")

    def show_and_focus(self):
        self.Show()
        self.Raise()
        rows = [j.row for j in self.manager.jobs if j.row]
        active = [j.row for j in self.manager.jobs if j.row and j.active]
        target = (active or rows)
        (target[0].text if target else self.close_btn).SetFocus()
        if not rows:
            announce("Progress window. No tasks right now.")

    def hide(self):
        self.Hide()
        self.frame.Raise()

    def on_key(self, evt):
        if evt.GetKeyCode() == wx.WXK_ESCAPE:
            self.hide()
        else:
            evt.Skip()

    def on_close(self, evt):
        if evt.CanVeto():  # just hide; tasks keep running
            evt.Veto()
            self.hide()
        else:
            self.timer.Stop()
            evt.Skip()


class BookmarksDialog(wx.Dialog):
    """Lists the bookmarks for one audiobook. Enter goes to the selected one."""

    def __init__(self, parent, title, marks):
        super().__init__(parent, title=f"Bookmarks - {title}",
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.marks = marks  # list of {"ms": ..., "name": ...}, edited in place
        self.chosen = None
        label = wx.StaticText(self, label="Bookmarks:")
        self.list_box = wx.ListBox(self, size=(420, 220), name="Bookmarks")
        self.go_btn = wx.Button(self, label="&Go to bookmark")
        self.rename_btn = wx.Button(self, label="&Rename")
        self.delete_btn = wx.Button(self, label="&Delete")
        close_btn = wx.Button(self, wx.ID_CANCEL, "Close")
        self.go_btn.SetDefault()

        row = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.go_btn, self.rename_btn, self.delete_btn, close_btn):
            row.Add(b, 0, wx.RIGHT, 6)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(label, 0, wx.LEFT | wx.TOP, 10)
        root.Add(self.list_box, 1, wx.EXPAND | wx.ALL, 10)
        root.Add(row, 0, wx.ALL, 10)
        self.SetSizerAndFit(root)

        self.go_btn.Bind(wx.EVT_BUTTON, self.on_go)
        self.rename_btn.Bind(wx.EVT_BUTTON, self.on_rename)
        self.delete_btn.Bind(wx.EVT_BUTTON, self.on_delete)
        self.list_box.Bind(wx.EVT_LISTBOX_DCLICK, self.on_go)
        self.list_box.Bind(wx.EVT_KEY_DOWN, self.on_key)
        self.refresh()
        self.list_box.SetFocus()

    def refresh(self, select=0):
        self.marks.sort(key=lambda m: m["ms"])
        self.list_box.Set([f"{fmt_time(m['ms'])}, {m['name']}" for m in self.marks])
        has = bool(self.marks)
        for b in (self.go_btn, self.rename_btn, self.delete_btn):
            b.Enable(has)
        if has:
            self.list_box.SetSelection(max(0, min(select, len(self.marks) - 1)))

    def selected(self):
        n = self.list_box.GetSelection()
        return n if n != wx.NOT_FOUND else None

    def on_key(self, evt):
        key = evt.GetKeyCode()
        if key in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.on_go()
        elif key == wx.WXK_DELETE:
            self.on_delete()
        elif key == wx.WXK_F2:
            self.on_rename()
        else:
            evt.Skip()

    def on_go(self, evt=None):
        n = self.selected()
        if n is not None:
            self.chosen = self.marks[n]["ms"]
            self.EndModal(wx.ID_OK)

    def on_rename(self, evt=None):
        n = self.selected()
        if n is None:
            return
        with wx.TextEntryDialog(self, "Bookmark name:", "Rename bookmark",
                                self.marks[n]["name"]) as dlg:
            if dlg.ShowModal() == wx.ID_OK and dlg.GetValue().strip():
                self.marks[n]["name"] = dlg.GetValue().strip()
                self.refresh(n)

    def on_delete(self, evt=None):
        n = self.selected()
        if n is None:
            return
        removed = self.marks.pop(n)
        self.refresh(n)
        announce(f"Deleted {removed['name']}")


# ---------- media library ----------
AUDIO_EXTS = {".mp3", ".mp2", ".mpa", ".flac", ".ogg", ".oga", ".opus", ".spx", ".m4a", ".m4b",
              ".m4r", ".aac", ".ac3", ".eac3", ".dts", ".wav", ".wave", ".wma", ".aif", ".aiff",
              ".aifc", ".ape", ".wv", ".mka", ".mpc", ".tta", ".alac", ".dsf", ".dff", ".amr",
              ".awb", ".au", ".snd", ".caf", ".ra", ".weba", ".3ga", ".mid", ".midi", ".mod",
              ".xm", ".it", ".s3m"}
VIDEO_EXTS = {".mp4", ".m4v", ".mkv", ".avi", ".mov", ".qt", ".wmv", ".asf", ".webm", ".ts",
              ".mts", ".m2ts", ".m2t", ".mpg", ".mpeg", ".mpe", ".m1v", ".m2v", ".vob", ".flv",
              ".f4v", ".3gp", ".3g2", ".ogv", ".divx", ".xvid", ".rm", ".rmvb", ".mxf", ".dv",
              ".wtv", ".dvr-ms", ".y4m", ".h264", ".hevc"}
LIBRARY_VIEWS = [  # label, key, label for the group list
    ("All tracks", "all", None),
    ("Songs", "songs", None),
    ("Artists", "artists", "Artists"),
    ("Albums", "albums", "Albums"),
    ("Genres", "genres", "Genres"),
    ("Audiobooks", "audiobooks", None),
    ("Videos", "videos", None),
    ("Playlists", "playlists", "Playlists"),
    ("Recently added", "recent", None),
    ("Folders", "folders", "Folders"),
]
SKIP_FOLDERS = {"$recycle.bin", "system volume information"}


def fs_path(path):
    """Windows needs a special prefix for paths longer than 260 characters."""
    if os.name == "nt" and len(path) >= 240 and not path.startswith("\\\\?\\"):
        full = os.path.abspath(path)
        if full.startswith("\\\\"):
            return "\\\\?\\UNC\\" + full[2:]
        return "\\\\?\\" + full
    return path


def folder_key(folder):
    return os.path.normcase(os.path.abspath(folder)).rstrip("\\/") + os.sep


def default_library_folders():
    home = os.path.expanduser("~")
    return [p for p in (os.path.join(home, "Music"), os.path.join(home, "Videos")) if os.path.isdir(p)]


def tag_value(audio, *keys):
    for key in keys:
        try:
            value = audio[key]
        except Exception:
            continue
        if isinstance(value, list):
            value = value[0] if value else ""
        value = str(value).strip()
        if value:
            return value
    return ""


def tag_number(text):
    try:
        return int(str(text).split("/")[0].strip() or 0)
    except ValueError:
        return 0


def read_track_info(path):
    ext = os.path.splitext(path)[1].lower()
    info = {"path": path, "title": os.path.splitext(os.path.basename(path))[0], "artist": "",
            "album": "", "albumartist": "", "genre": "", "track": 0, "disc": 0, "year": "",
            "length": 0, "kind": "video" if ext in VIDEO_EXTS else "music"}
    try:
        audio = mutagen.File(fs_path(path), easy=True)
    except Exception:
        audio = None
    if audio is not None:
        info["length"] = int(getattr(audio.info, "length", 0) or 0)
        if audio.tags is not None:
            info["title"] = tag_value(audio, "title", "Title") or info["title"]
            info["artist"] = tag_value(audio, "artist", "Author", "WM/AlbumArtist")
            info["album"] = tag_value(audio, "album", "WM/AlbumTitle")
            info["albumartist"] = tag_value(audio, "albumartist", "WM/AlbumArtist")
            info["genre"] = tag_value(audio, "genre", "WM/Genre")
            info["track"] = tag_number(tag_value(audio, "tracknumber", "WM/TrackNumber"))
            info["disc"] = tag_number(tag_value(audio, "discnumber", "WM/PartOfSet"))
            info["year"] = tag_value(audio, "date", "WM/Year")[:4]
    genre = info["genre"].lower()
    if info["kind"] == "music" and (ext == ".m4b" or "audiobook" in genre or genre in ("spoken word", "speech")):
        info["kind"] = "audiobook"
    return info


def track_title(track):
    return f"{track['title']} by {track['artist']}" if track.get("artist") else track["title"]


def album_order(track):
    return (track["album"].lower(), track["disc"], track["track"], track["title"].lower())


def load_library_cache():
    try:
        with open(os.path.join(settings_folder(), "library.json"), encoding="utf-8") as f:
            data = json.load(f)
        return {t["path"]: t for t in data.get("tracks", [])}, data.get("playlists", [])
    except Exception:
        return {}, []


def save_library_cache(tracks, playlists):
    try:
        path = os.path.join(settings_folder(), "library.json")
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"version": 1, "tracks": list(tracks.values()), "playlists": playlists}, f)
        os.replace(path + ".tmp", path)
    except Exception as e:
        print("Couldn't save the library:", e)


class TrackList(wx.ListCtrl):
    """A fast list of tracks with Title, Artist, Album and Length columns."""

    COLUMNS = [("Title", 260), ("Artist", 170), ("Album", 170), ("Length", 70), ("Folder", 170)]

    def __init__(self, parent):
        super().__init__(parent, style=wx.LC_REPORT | wx.LC_VIRTUAL | wx.LC_SINGLE_SEL,
                         name="Tracks")
        for n, (label, width) in enumerate(self.COLUMNS):
            self.InsertColumn(n, label, width=width)
        self.tracks = []

    def set_tracks(self, tracks):
        self.tracks = tracks
        self.SetItemCount(len(tracks))
        self.Refresh()
        if tracks:
            self.Select(0)
            self.Focus(0)

    def OnGetItemText(self, item, column):
        if not 0 <= item < len(self.tracks):
            return ""
        t = self.tracks[item]
        if column == 0:
            return t["title"]
        if column == 1:
            return t["artist"] or t["albumartist"]
        if column == 2:
            return t["album"]
        if column == 3:
            return fmt_time(t["length"] * 1000) if t["length"] else ""
        return os.path.basename(os.path.dirname(t["path"]))

    def selected(self):
        n = self.GetFirstSelected()
        return n if n >= 0 else None


class LibraryFoldersDialog(wx.Dialog):
    def __init__(self, parent, folders):
        super().__init__(parent, title="Library folders")
        self.folders = list(folders)
        label = wx.StaticText(self, label="Folders in your library:")
        self.list_box = wx.ListBox(self, choices=self.folders, size=(460, 160), name="Library folders")
        add_btn = wx.Button(self, label="&Add folder...")
        remove_btn = wx.Button(self, label="&Remove folder")
        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(add_btn, 0, wx.RIGHT, 6)
        row.Add(remove_btn)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(label, 0, wx.LEFT | wx.TOP, 10)
        root.Add(self.list_box, 1, wx.EXPAND | wx.ALL, 10)
        root.Add(row, 0, wx.LEFT | wx.RIGHT, 10)
        root.Add(self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizerAndFit(root)
        add_btn.Bind(wx.EVT_BUTTON, self.on_add)
        remove_btn.Bind(wx.EVT_BUTTON, self.on_remove)
        if self.folders:
            self.list_box.SetSelection(0)
        self.list_box.SetFocus()

    def on_add(self, evt):
        with wx.DirDialog(self, "Choose a folder to add to your library",
                          style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                path = dlg.GetPath()
                if path not in self.folders:
                    self.folders.append(path)
                    self.list_box.Append(path)
                self.list_box.SetSelection(self.folders.index(path))
                announce(f"Added {path}")

    def on_remove(self, evt):
        n = self.list_box.GetSelection()
        if n == wx.NOT_FOUND:
            return
        removed = self.folders.pop(n)
        self.list_box.Delete(n)
        if self.folders:
            self.list_box.SetSelection(min(n, len(self.folders) - 1))
        announce(f"Removed {removed}")


class LibraryPanel(wx.Panel):
    """iTunes-style library: browse by songs, artists, albums, genres,
    audiobooks, videos, playlists or recently added, with search."""

    def __init__(self, parent, frame):
        super().__init__(parent)
        self.frame = frame
        self.tracks = {}
        self.playlists = []
        self.scanning = False
        self.groups = []
        self.search_timer = None

        view_lbl = wx.StaticText(self, label="Browse by:")
        self.view = wx.Choice(self, choices=[v[0] for v in LIBRARY_VIEWS], name="Browse by")
        self.view.SetSelection(0)
        search_lbl = wx.StaticText(self, label="Search library:")
        self.search = wx.TextCtrl(self, name="Search library")
        self.group_label = wx.StaticText(self, label="Artists:")
        self.group_list = wx.ListBox(self, name="Artists")
        tracks_lbl = wx.StaticText(self, label="Tracks:")
        self.track_list = TrackList(self)
        self.play_btn = wx.Button(self, label="Play selected")
        self.play_all_btn = wx.Button(self, label="Play all")
        self.shuffle_btn = wx.Button(self, label="Shuffle all")
        self.add_btn = wx.Button(self, label="Add to playlist")
        self.folders_btn = wx.Button(self, label="Library folders...")
        self.rescan_btn = wx.Button(self, label="Rescan library")
        self.status = wx.StaticText(self, label="Loading library...")

        top = wx.BoxSizer(wx.HORIZONTAL)
        top.Add(view_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        top.Add(self.view, 0, wx.RIGHT, 16)
        top.Add(search_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 6)
        top.Add(self.search, 1)
        self.group_box = wx.BoxSizer(wx.VERTICAL)
        self.group_box.Add(self.group_label, 0, wx.BOTTOM, 4)
        self.group_box.Add(self.group_list, 1, wx.EXPAND)
        track_box = wx.BoxSizer(wx.VERTICAL)
        track_box.Add(tracks_lbl, 0, wx.BOTTOM, 4)
        track_box.Add(self.track_list, 1, wx.EXPAND)
        middle = wx.BoxSizer(wx.HORIZONTAL)
        middle.Add(self.group_box, 1, wx.EXPAND | wx.RIGHT, 8)
        middle.Add(track_box, 3, wx.EXPAND)
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        for b in (self.play_btn, self.play_all_btn, self.shuffle_btn, self.add_btn,
                  self.folders_btn, self.rescan_btn):
            buttons.Add(b, 0, wx.RIGHT, 6)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(top, 0, wx.EXPAND | wx.ALL, 8)
        root.Add(middle, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 8)
        root.Add(buttons, 0, wx.ALL, 8)
        root.Add(self.status, 0, wx.LEFT | wx.RIGHT | wx.BOTTOM, 8)
        self.SetSizer(root)

        self.view.Bind(wx.EVT_CHOICE, lambda e: self.refresh_view())
        self.search.Bind(wx.EVT_TEXT, self.on_search)
        self.group_list.Bind(wx.EVT_LISTBOX, lambda e: self.show_group())
        self.group_list.Bind(wx.EVT_LISTBOX_DCLICK, lambda e: self.play_tracks(self.track_list.tracks))
        self.group_list.Bind(wx.EVT_KEY_DOWN, self.on_group_key)
        self.track_list.Bind(wx.EVT_LIST_ITEM_ACTIVATED, lambda e: self.play_selected())
        self.track_list.Bind(wx.EVT_CONTEXT_MENU, self.on_track_menu)
        self.play_btn.Bind(wx.EVT_BUTTON, lambda e: self.play_selected())
        self.play_all_btn.Bind(wx.EVT_BUTTON, lambda e: self.play_tracks(self.track_list.tracks))
        self.shuffle_btn.Bind(wx.EVT_BUTTON, lambda e: self.play_tracks(self.track_list.tracks, shuffle=True))
        self.add_btn.Bind(wx.EVT_BUTTON, lambda e: self.add_selected())
        self.folders_btn.Bind(wx.EVT_BUTTON, self.on_folders)
        self.rescan_btn.Bind(wx.EVT_BUTTON, lambda e: self.start_scan(announce_result=True))

        # Load the saved library in the background, then check for changes.
        threading.Thread(target=self._load_cache, daemon=True).start()

    # ----- loading and scanning -----
    def _load_cache(self):
        tracks, playlists = load_library_cache()
        wx.CallAfter(self._cache_loaded, tracks, playlists)

    def _cache_loaded(self, tracks, playlists):
        if not self:
            return
        self.tracks, self.playlists = tracks, playlists
        self.refresh_view()
        self.update_status()
        wx.CallLater(1500, self.start_scan)  # look for new or changed files shortly after launch

    def offline_folders(self):
        return [f for f in self.frame.settings["library_folders"] if not os.path.isdir(f)]

    def available_tracks(self):
        """Every track, except ones on a drive that isn't connected right now."""
        offline = [folder_key(f) for f in self.offline_folders()]
        if not offline:
            return list(self.tracks.values())
        return [t for t in self.tracks.values()
                if not any(os.path.normcase(t["path"]).startswith(k) for k in offline)]

    def update_status(self, prefix=""):
        tracks = self.available_tracks()
        counts = collections.Counter(t["kind"] for t in tracks)
        text = (f"{len(tracks):,} files: {counts['music']:,} songs, {counts['audiobook']:,} audiobooks, "
                f"{counts['video']:,} videos, {len(self.playlists):,} playlists")
        offline = self.offline_folders()
        if offline:
            text += ". Not connected: " + ", ".join(offline)
        if not self.frame.settings["library_folders"]:
            text = "No library folders yet. Choose Library folders to add one."
        self.status.SetLabel(prefix + text)
        return text

    def start_scan(self, announce_result=False):
        if not self:
            return
        if self.scanning:
            if announce_result:
                announce("The library is already being scanned. Press Control J to see its progress.")
            return
        all_folders = list(self.frame.settings["library_folders"])
        folders = [f for f in all_folders if os.path.isdir(f)]
        # Tracks on a drive that isn't plugged in are kept, so they don't all
        # have to be read again when you reconnect it.
        offline = [folder_key(f) for f in all_folders if not os.path.isdir(f)]
        self.scanning = True
        self.rescan_btn.Disable()
        self.status.SetLabel("Scanning library...")
        if announce_result:
            announce("Scanning library. Press Control J to see progress.")
        old = dict(self.tracks)
        old_playlists = list(self.playlists)
        # The automatic check at start-up only beeps if it takes a while.
        job = Job("Library scan", "scan", quiet_seconds=0 if announce_result else 3)
        jobs = self.frame.jobs
        jobs.add(job)
        jobs.set_running(job, "Starting")
        last = [0.0]

        def report(percent, status, force=False):
            now = time.monotonic()
            if force or now - last[0] >= 0.25:
                last[0] = now
                wx.CallAfter(self._scan_report, job, percent, status)

        def work():
            new, playlists = {}, set()
            for path, info in old.items():
                if any(os.path.normcase(path).startswith(k) for k in offline):
                    new[path] = info
            playlists.update(p for p in old_playlists
                             if any(os.path.normcase(p).startswith(k) for k in offline))

            # Step 1: find every media file in the library folders.
            candidates = []
            for folder in folders:
                for root, dirs, files in os.walk(folder):
                    if job.cancel_event.is_set():
                        return wx.CallAfter(self._scan_cancelled, job, announce_result)
                    dirs[:] = [d for d in dirs if d.lower() not in SKIP_FOLDERS]
                    for name in files:
                        ext = os.path.splitext(name)[1].lower()
                        path = os.path.join(root, name)
                        if ext in PLAYLIST_EXTS:
                            playlists.add(path)
                        elif ext in AUDIO_EXTS or ext in VIDEO_EXTS:
                            candidates.append(path)
                    report(None, f"Looking for media files in {folder}: "
                                 f"{len(candidates):,} found so far")

            # Step 2: check each file, and read the tags of new or changed ones.
            total, changed = len(candidates), 0
            for n, path in enumerate(candidates, 1):
                if job.cancel_event.is_set():
                    return wx.CallAfter(self._scan_cancelled, job, announce_result)
                try:
                    st = os.stat(fs_path(path))
                except OSError:
                    continue
                prev = old.get(path)
                if prev and prev.get("mtime") == st.st_mtime and prev.get("size") == st.st_size:
                    new[path] = prev
                    doing = ""
                else:
                    doing = f" Reading tags: {os.path.basename(path)}"
                    info = read_track_info(path)
                    info.update(mtime=st.st_mtime, size=st.st_size,
                                added=prev.get("added", time.time()) if prev else time.time())
                    new[path] = info
                    changed += 1
                report(n * 100 // max(1, total),
                       f"Checking files: {n:,} of {total:,}. {changed:,} new or changed.{doing}")
                if n % 25 == 0:
                    time.sleep(0.001)  # stay responsive while scanning

            # Step 3: save.
            removed = len([p for p in old if p not in new])
            report(100, "Saving the library", force=True)
            playlists = sorted(playlists, key=lambda p: os.path.basename(p).lower())
            save_library_cache(new, playlists)
            summary = (f"Finished. {total:,} files checked, {changed:,} new or changed, "
                       f"{removed:,} removed.")
            wx.CallAfter(self._scan_done, job, new, playlists, announce_result, summary)

        def safe_work():
            try:
                work()
            except Exception as e:
                wx.CallAfter(self._scan_failed, job, str(e))

        threading.Thread(target=safe_work, daemon=True).start()

    def _scan_report(self, job, percent, status):
        if not self:
            return
        self.frame.jobs.update(job, percent, status)
        self.status.SetLabel("Scanning library: " + job.display())

    def _scan_finished(self):
        self.scanning = False
        self.rescan_btn.Enable()

    def _scan_cancelled(self, job, announce_result):
        if not self:
            return
        self._scan_finished()
        self.update_status()
        self.frame.jobs.finish(job, "cancelled", "Cancelled. The library wasn't changed.")
        announce("Library scan cancelled")

    def _scan_failed(self, job, error):
        if not self:
            return
        self._scan_finished()
        self.update_status()
        self.frame.jobs.finish(job, "failed", f"Failed: {error}", error)
        announce("The library scan failed. Press Control J for details.")

    def _scan_done(self, job, tracks, playlists, announce_result, summary):
        if not self:
            return
        self._scan_finished()
        changed = (set(tracks) != set(self.tracks) or playlists != self.playlists
                   or any(tracks[p] is not self.tracks.get(p) for p in tracks))
        self.tracks, self.playlists = tracks, playlists
        if changed:
            self.refresh_view(keep_position=True)
        text = self.update_status()
        self.frame.jobs.finish(job, "done", summary)
        if announce_result:
            announce(f"Library updated. {text}")

    def on_folders(self, evt):
        with LibraryFoldersDialog(self, self.frame.settings["library_folders"]) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            self.frame.settings["library_folders"] = dlg.folders
        save_settings(self.frame.settings)
        self.start_scan(announce_result=True)

    # ----- browsing -----
    def view_key(self):
        return LIBRARY_VIEWS[self.view.GetSelection()][1]

    def matches(self, track, query):
        return (query in track["title"].lower() or query in track["artist"].lower()
                or query in track["album"].lower() or query in track["albumartist"].lower()
                or query in track["genre"].lower())

    def on_search(self, evt):
        if self.search_timer:
            self.search_timer.Stop()
        self.search_timer = wx.CallLater(300, self.refresh_view)

    def refresh_view(self, keep_position=False):
        if not self:
            return
        key = self.view_key()
        query = self.search.GetValue().strip().lower()
        everything = self.available_tracks()
        if query:
            everything = [t for t in everything if self.matches(t, query)]
        music = [t for t in everything if t["kind"] == "music"]

        if key == "all":  # every file, duplicates included
            return self.set_groups(None, sorted(everything, key=lambda t: (t["title"].lower(),
                                                                          t["path"].lower())), keep_position)
        if key == "songs":
            return self.set_groups(None, sorted(music, key=lambda t: t["title"].lower()), keep_position)
        if key == "folders":
            by_folder = collections.defaultdict(list)
            for t in everything:
                by_folder[os.path.dirname(t["path"])].append(t)
            groups = [(folder, sorted(tracks, key=lambda t: (t["disc"], t["track"],
                                                             os.path.basename(t["path"]).lower())))
                      for folder, tracks in sorted(by_folder.items(), key=lambda kv: kv[0].lower())]
            return self.set_groups(groups, None, keep_position)
        if key == "audiobooks":
            books = [t for t in everything if t["kind"] == "audiobook"]
            return self.set_groups(None, sorted(books, key=lambda t: t["title"].lower()), keep_position)
        if key == "videos":
            videos = [t for t in everything if t["kind"] == "video"]
            return self.set_groups(None, sorted(videos, key=lambda t: t["title"].lower()), keep_position)
        if key == "recent":
            recent = sorted(everything, key=lambda t: t.get("added", 0), reverse=True)[:300]
            return self.set_groups(None, recent, keep_position)
        if key == "playlists":
            names = [p for p in self.playlists
                     if not query or query in os.path.basename(p).lower()]
            groups = [(os.path.splitext(os.path.basename(p))[0], p) for p in names]
            return self.set_groups(groups, None, keep_position)

        grouped = collections.defaultdict(list)
        for t in music:
            if key == "artists":
                name = t["albumartist"] or t["artist"] or "Unknown artist"
            elif key == "albums":
                artist = t["albumartist"] or t["artist"]
                name = (t["album"] or "Unknown album") + (f", {artist}" if artist else "")
            else:
                name = t["genre"] or "Unknown genre"
            grouped[name].append(t)
        groups = []
        for name in sorted(grouped, key=str.lower):
            tracks = sorted(grouped[name], key=album_order)
            groups.append((name, tracks))
        all_label = {"artists": "All artists", "albums": "All albums", "genres": "All genres"}[key]
        groups.insert(0, (all_label, sorted(music, key=lambda t: (
            (t["albumartist"] or t["artist"]).lower(),) + album_order(t))))
        self.set_groups(groups, None, keep_position)

    def set_groups(self, groups, tracks, keep_position=False):
        old_group = self.group_list.GetStringSelection() if keep_position else None
        old_track = self.track_list.selected() if keep_position else None
        if groups is None:
            self.groups = []
            self.group_label.Hide()
            self.group_list.Hide()
            self.Layout()
            self.track_list.set_tracks(tracks)
            if old_track is not None and old_track < len(tracks):
                self.select_track(old_track)
            return
        label = next(v[2] for v in LIBRARY_VIEWS if v[1] == self.view_key())
        self.group_label.SetLabel(f"{label}:")
        self.group_list.SetName(label)
        self.group_label.Show()
        self.group_list.Show()
        self.Layout()
        self.groups = groups
        labels = []
        for name, content in groups:
            if isinstance(content, str):  # a playlist file
                labels.append(name)
            else:
                labels.append(f"{name} ({len(content)} track{'s' if len(content) != 1 else ''})")
        self.group_list.Set(labels)
        if not groups:
            self.track_list.set_tracks([])
            return
        index = 0
        if old_group:
            base = old_group.rsplit(" (", 1)[0]
            for n, (name, _) in enumerate(groups):
                if name == base:
                    index = n
                    break
        self.group_list.SetSelection(index)
        self.show_group()
        if old_track is not None and old_track < len(self.track_list.tracks):
            self.select_track(old_track)

    def select_track(self, n):
        self.track_list.Select(n)
        self.track_list.Focus(n)

    def show_group(self):
        n = self.group_list.GetSelection()
        if n == wx.NOT_FOUND or n >= len(self.groups):
            return
        content = self.groups[n][1]
        if isinstance(content, str):  # playlist: read it now
            tracks = []
            try:
                for entry in read_m3u(content):
                    known = self.tracks.get(entry["path"])
                    if known:
                        tracks.append(known)
                    else:
                        name = entry["title"] or os.path.splitext(os.path.basename(entry["path"]))[0]
                        tracks.append({"path": entry["path"], "title": name, "artist": "",
                                       "album": "", "albumartist": "", "genre": "", "track": 0,
                                       "disc": 0, "length": 0, "kind": "music"})
            except Exception as e:
                announce(f"Couldn't read playlist: {e}")
            content = tracks
        self.track_list.set_tracks(content)

    def on_group_key(self, evt):
        if evt.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.play_tracks(self.track_list.tracks)
        else:
            evt.Skip()

    # ----- playing -----
    def items_for(self, tracks):
        return [{"path": t["path"], "title": track_title(t)} for t in tracks]

    def play_tracks(self, tracks, start=0, shuffle=False):
        if not tracks:
            return self.frame.speak("Nothing to play")
        tracks = list(tracks)
        if shuffle:
            random.shuffle(tracks)
            start = 0
        self.frame.play_list(self.items_for(tracks), start,
                             show_video=tracks[start].get("kind") == "video")

    def play_selected(self):
        n = self.track_list.selected()
        if n is None:
            return self.frame.speak("Nothing selected")
        self.play_tracks(self.track_list.tracks, n)

    def add_selected(self):
        n = self.track_list.selected()
        if n is None:
            return self.frame.speak("Nothing selected")
        self.frame.append_items(self.items_for([self.track_list.tracks[n]]))

    def on_track_menu(self, evt):
        n = self.track_list.selected()
        if n is None:
            return
        track = self.track_list.tracks[n]
        menu = wx.Menu()
        play = menu.Append(wx.ID_ANY, "Play")
        add = menu.Append(wx.ID_ANY, "Add to playlist")
        folder = menu.Append(wx.ID_ANY, "Open file location")
        self.Bind(wx.EVT_MENU, lambda e: self.play_selected(), play)
        self.Bind(wx.EVT_MENU, lambda e: self.add_selected(), add)
        self.Bind(wx.EVT_MENU, lambda e: subprocess.Popen(f'explorer /select,"{track["path"]}"'), folder)
        self.track_list.PopupMenu(menu)
        menu.Destroy()

    def focus_default(self):
        if self.group_list.IsShown() and self.group_list.GetCount():
            self.group_list.SetFocus()
        elif self.track_list.tracks:
            self.track_list.SetFocus()
        else:
            self.view.SetFocus()


class JumpDistancesDialog(wx.Dialog):
    def __init__(self, parent, short, long):
        super().__init__(parent, title="Jump distances")
        labels = [seconds_label(s) for s in JUMP_CHOICES]
        grid = wx.FlexGridSizer(cols=2, vgap=8, hgap=8)
        grid.Add(wx.StaticText(self, label="Short jump (Alt+Left and Alt+Right):"), 0,
                 wx.ALIGN_CENTER_VERTICAL)
        self.short = wx.Choice(self, choices=labels, name="Short jump")
        grid.Add(self.short)
        grid.Add(wx.StaticText(self, label="Long jump (Ctrl+Left and Ctrl+Right):"), 0,
                 wx.ALIGN_CENTER_VERTICAL)
        self.long = wx.Choice(self, choices=labels, name="Long jump")
        grid.Add(self.long)
        self.short.SetSelection(JUMP_CHOICES.index(short) if short in JUMP_CHOICES else 0)
        self.long.SetSelection(JUMP_CHOICES.index(long) if long in JUMP_CHOICES else 4)
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(grid, 0, wx.ALL, 10)
        root.Add(self.CreateStdDialogButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizerAndFit(root)
        self.short.SetFocus()

    def values(self):
        return JUMP_CHOICES[self.short.GetSelection()], JUMP_CHOICES[self.long.GetSelection()]


class PlayerFrame(wx.Frame):
    SEEK_MS = 10_000
    VOLUME_STEP = 5

    def __init__(self, instance):
        super().__init__(None, title=APP_TITLE, size=(1000, 700))
        self.instance = instance
        self.player = self.instance.media_player_new()
        self.playlist = []  # items: {"path": ..., "title": ...}
        self.index = -1
        self.end_handled = False
        self.settings = load_settings()
        self.chapters = []
        self.last_chapter = None
        self.sleep = None  # active sleep timer, if any
        self.fade_volume = None  # volume to restore after the sleep timer fades out
        self.jobs = JobManager(self)  # background conversions and library scans

        self._build_menu()
        self._build_controls()
        self.CreateStatusBar(2)
        self.SetStatusWidths([-2, -1])

        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_timer, self.timer)
        self.timer.Start(500)
        self.Bind(wx.EVT_CLOSE, self.on_close)

        self.Bind(wx.EVT_CHAR_HOOK, self.on_char_hook)
        wx.CallLater(50, self.finish_startup)

    def finish_startup(self):
        rebuild_vlc_cache_if_missing()
        reader = init_speech(self.GetHandle())
        startup_step(f"Screen reader speech connected ({reader or 'no screen reader found'})")
        self.speak("Ready. Press Control O to open files, or Control 2 for your library.")
        try:
            with open(os.path.join(settings_folder(), "startup-log.txt"), "w", encoding="utf-8") as f:
                f.write("\n".join(_startup_steps) + "\n")
        except Exception:
            pass

    @property
    def current(self):
        return self.playlist[self.index] if 0 <= self.index < len(self.playlist) else None

    # ---------- interface ----------
    def _build_menu(self):
        bar = wx.MenuBar()
        file_menu = wx.Menu()
        self._add(file_menu, "&Open files...\tCtrl+O", self.on_open)
        self._add(file_menu, "&Add files to playlist...\tCtrl+Shift+O", self.on_add)
        self._add(file_menu, "Open &playlist...\tCtrl+L", self.on_open_playlist)
        self._add(file_menu, "&Save playlist...\tCtrl+S", self.on_save_playlist)
        file_menu.AppendSeparator()
        self._add(file_menu, "&Convert file...\tCtrl+Shift+C", self.on_convert)
        self._add(file_menu, "&Tags and file info...\tCtrl+I", self.on_tags)
        file_menu.AppendSeparator()
        self._add(file_menu, "E&xit", lambda e: self.Close(), wx.ID_EXIT)

        play_menu = wx.Menu()
        self._add(play_menu, "&Play/Pause\tCtrl+P", self.on_play_pause)
        self._add(play_menu, "&Stop\tCtrl+Shift+P", self.on_stop)
        # These shortcuts are handled in on_char_hook, so they still work as
        # normal editing keys while you're typing in the library search box.
        self._add(play_menu, "&Next track (Ctrl+Shift+Right)", self.on_next)
        self._add(play_menu, "Pre&vious track (Ctrl+Shift+Left)", self.on_previous)
        self._add(play_menu, "Long jump &forward (Ctrl+Right)", lambda e: self.jump(1, "jump_long"))
        self._add(play_menu, "Long jump &back (Ctrl+Left)", lambda e: self.jump(-1, "jump_long"))
        self._add(play_menu, "Short jump forw&ard (Alt+Right)", lambda e: self.jump(1, "jump_short"))
        self._add(play_menu, "Short jump bac&k (Alt+Left)", lambda e: self.jump(-1, "jump_short"))
        self._add(play_menu, "&Jump distances...", self.on_jump_distances)
        self._add(play_menu, "Volume &up\tCtrl+Up", lambda e: self.change_volume(self.VOLUME_STEP))
        self._add(play_menu, "Volume &down\tCtrl+Down", lambda e: self.change_volume(-self.VOLUME_STEP))
        self._add(play_menu, "Announce &time\tCtrl+T", self.announce_time)

        book_menu = wx.Menu()
        self._add(book_menu, "&Next chapter\tCtrl+PageDown", self.on_next_chapter)
        self._add(book_menu, "&Previous chapter\tCtrl+PageUp", self.on_previous_chapter)
        self._add(book_menu, "&Chapter list...\tCtrl+Shift+L", self.on_chapter_list)
        item = book_menu.AppendCheckItem(wx.ID_ANY, "&Announce chapter changes")
        item.Check(bool(self.settings["announce_chapters"]))
        self.Bind(wx.EVT_MENU, self.on_toggle_chapter_announce, item)
        book_menu.AppendSeparator()
        self._add(book_menu, "&Faster\tCtrl+Shift+Up", lambda e: self.change_speed(0.1))
        self._add(book_menu, "&Slower\tCtrl+Shift+Down", lambda e: self.change_speed(-0.1))
        self._add(book_menu, "N&ormal speed\tCtrl+0", lambda e: self.set_speed(1.0))
        self._add(book_menu, "Choose spee&d...", self.on_choose_speed)
        book_menu.AppendSeparator()
        self._add(book_menu, "Sleep &timer...\tCtrl+Shift+T", self.on_sleep_timer)
        book_menu.AppendSeparator()
        self._add(book_menu, "Add &bookmark...\tCtrl+B", self.on_add_bookmark)
        self._add(book_menu, "&List bookmarks...\tCtrl+Shift+B", self.on_list_bookmarks)

        list_menu = wx.Menu()
        self._add(list_menu, "&Play selected item", self.on_list_activate)
        self._add(list_menu, "&Remove selected item (Delete)", self.on_remove)
        self._add(list_menu, "Move selected item &up (Alt+Up)", lambda e: self.move_selected(-1))
        self._add(list_menu, "Move selected item &down (Alt+Down)", lambda e: self.move_selected(1))
        self._add(list_menu, "&Clear playlist", self.on_clear)

        view_menu = wx.Menu()
        self._add(view_menu, "&Player\tCtrl+1", lambda e: self.show_page(0))
        self._add(view_menu, "&Library\tCtrl+2", lambda e: self.show_page(1))
        self._add(view_menu, "&Rescan library", lambda e: self.library.start_scan(announce_result=True))
        self._add(view_menu, "Library &folders...", lambda e: self.library.on_folders(None))
        view_menu.AppendSeparator()
        self._add(view_menu, "Progress &window\tCtrl+J", lambda e: self.jobs.show_window())
        self._add(view_menu, "&Speak progress\tCtrl+Shift+J", lambda e: self.speak(self.jobs.summary()))
        item = view_menu.AppendCheckItem(wx.ID_ANY, "Progress &beeps when NVDA is running")
        item.Check(bool(self.settings["progress_beeps"]))
        self.Bind(wx.EVT_MENU, self.on_toggle_progress_beeps, item)

        bar.Append(file_menu, "&File")
        bar.Append(view_menu, "&View")
        bar.Append(play_menu, "&Playback")
        bar.Append(list_menu, "Play&list")
        bar.Append(book_menu, "&Audiobook")
        self.SetMenuBar(bar)

    def _add(self, menu, label, handler, item_id=wx.ID_ANY):
        item = menu.Append(item_id, label)
        self.Bind(wx.EVT_MENU, handler, item)

    def _build_controls(self):
        self.notebook = wx.Notebook(self)
        panel = wx.Panel(self.notebook)
        self.video_panel = wx.Panel(panel)
        self.video_panel.SetBackgroundColour(wx.BLACK)

        # Controls are created in Tab order: Play/Pause first, the playlist last.
        self.play_btn = wx.Button(panel, label="Play/Pause")
        self.stop_btn = wx.Button(panel, label="Stop")
        self.prev_btn = wx.Button(panel, label="Previous")
        self.next_btn = wx.Button(panel, label="Next")
        pos_lbl = wx.StaticText(panel, label="Position in seconds:")
        self.pos_slider = wx.Slider(panel, value=0, minValue=0, maxValue=1, name="Position in seconds")
        vol_lbl = wx.StaticText(panel, label="Volume:")
        self.vol_slider = wx.Slider(panel, value=80, minValue=0, maxValue=100, name="Volume")

        list_label = wx.StaticText(panel, label="Playlist:")
        self.list_box = wx.ListBox(panel, style=wx.LB_SINGLE, name="Playlist")
        self.list_box.Bind(wx.EVT_LISTBOX_DCLICK, self.on_list_activate)
        self.list_box.Bind(wx.EVT_KEY_DOWN, self.on_list_key)

        self.prev_btn.Bind(wx.EVT_BUTTON, self.on_previous)
        self.play_btn.Bind(wx.EVT_BUTTON, self.on_play_pause)
        self.stop_btn.Bind(wx.EVT_BUTTON, self.on_stop)
        self.next_btn.Bind(wx.EVT_BUTTON, self.on_next)
        self.pos_slider.Bind(wx.EVT_SLIDER, self.on_pos_slider)
        self.vol_slider.Bind(wx.EVT_SLIDER, self.on_vol_slider)

        row = wx.BoxSizer(wx.HORIZONTAL)
        for btn in (self.play_btn, self.stop_btn, self.prev_btn, self.next_btn):
            row.Add(btn, 0, wx.ALL, 4)
        row.Add(pos_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        row.Add(self.pos_slider, 1, wx.EXPAND | wx.ALL, 4)
        row.Add(vol_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        row.Add(self.vol_slider, 0, wx.ALL, 4)

        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(self.video_panel, 2, wx.EXPAND)
        root.Add(list_label, 0, wx.LEFT | wx.TOP, 6)
        root.Add(self.list_box, 1, wx.EXPAND | wx.ALL, 4)
        root.Add(row, 0, wx.EXPAND)
        panel.SetSizer(root)
        self.library = LibraryPanel(self.notebook, self)
        self.notebook.AddPage(panel, "Player")
        self.notebook.AddPage(self.library, "Library")
        self.player.audio_set_volume(80)
        self.play_btn.SetFocus()

    def speak(self, text):
        self.SetStatusText(text, 0)
        announce(text)

    def show_page(self, n):
        self.notebook.SetSelection(n)
        if n == 0:
            self.play_btn.SetFocus()
            self.speak("Player")
        else:
            self.library.focus_default()
            self.speak("Library")

    def play_list(self, items, start=0, show_video=False):
        """Replace the playlist with these items and play from 'start' (used by the library)."""
        self.player.stop()
        self.playlist = list(items)
        self.index = -1
        self.refresh_list()
        if show_video:
            self.notebook.SetSelection(0)
        self.play_index(start)

    def append_items(self, items):
        start = len(self.playlist)
        self.playlist.extend(items)
        self.refresh_list()
        if self.current is None:
            self.play_index(start)
        else:
            self.speak(f"Added {items[0]['title']} to the playlist" if len(items) == 1
                       else f"Added {len(items)} items to the playlist")

    def on_char_hook(self, evt):
        key, mods = evt.GetKeyCode(), evt.GetModifiers()
        focus = wx.Window.FindFocus()
        typing = isinstance(focus, wx.TextCtrl)
        arrows = (wx.WXK_LEFT, wx.WXK_RIGHT)
        if key in arrows and mods in (wx.MOD_CONTROL, wx.MOD_CONTROL | wx.MOD_SHIFT, wx.MOD_ALT) and not typing:
            direction = 1 if key == wx.WXK_RIGHT else -1
            if mods == wx.MOD_CONTROL:
                return self.jump(direction, "jump_long")
            if mods == wx.MOD_ALT:
                return self.jump(direction, "jump_short")
            return self.on_next() if direction > 0 else self.on_previous()
        if focus is self.list_box:
            if key == wx.WXK_DELETE and mods == wx.MOD_NONE:
                return self.on_remove()
            if key in (wx.WXK_UP, wx.WXK_DOWN) and mods == wx.MOD_ALT:
                return self.move_selected(-1 if key == wx.WXK_UP else 1)
        evt.Skip()

    # ---------- playlist ----------
    def refresh_list(self):
        self.list_box.Set([f"{n + 1}. {item['title']}" for n, item in enumerate(self.playlist)])
        if self.current is not None:
            self.list_box.SetSelection(self.index)

    def items_from_paths(self, paths):
        items = []
        for path in paths:
            if path.lower().endswith(PLAYLIST_EXTS) and os.path.isfile(path):
                try:
                    found = read_m3u(path)
                except Exception as e:
                    self.speak(f"Couldn't read playlist {os.path.basename(path)}: {e}")
                    continue
            else:
                found = [{"path": path, "title": None}]
            for item in found:
                if not item["title"]:
                    # Show the file name for now; the real title is read in the
                    # background so playback can start right away.
                    path = item["path"]
                    item["title"] = path if is_url(path) else os.path.splitext(os.path.basename(path))[0]
                    item["needs_title"] = not is_url(path)
                items.append(item)
        return items

    def fill_titles(self, items):
        """Read titles from tags in the background, then update the playlist."""
        todo = [item for item in items if item.pop("needs_title", False)]
        if not todo:
            return

        def work():
            results = [(item, title_for(item["path"])) for item in todo]
            wx.CallAfter(self.apply_titles, results)

        threading.Thread(target=work, daemon=True).start()

    def apply_titles(self, results):
        if not self:  # window already closed
            return
        positions = {id(item): n for n, item in enumerate(self.playlist)}
        for item, title in results:
            if title == item["title"]:
                continue
            item["title"] = title
            n = positions.get(id(item))
            if n is not None:
                self.list_box.SetString(n, f"{n + 1}. {title}")
        if self.current is not None:
            self.SetTitle(f"{self.current['title']} - {APP_TITLE}")

    def open_paths(self, paths, replace=True):
        """Add files or playlists. With replace, the playlist is replaced and playback starts."""
        items = self.items_from_paths(paths)
        if not items:
            return self.speak("Nothing to add")
        if replace:
            self.player.stop()
            self.playlist = items
            self.index = -1
            self.refresh_list()
            self.play_index(0)
            self.fill_titles(items)
        else:
            start = len(self.playlist)
            self.playlist.extend(items)
            self.refresh_list()
            self.fill_titles(items)
            if self.current is None:
                return self.play_index(start)
            self.speak(f"Added {len(items)} {'item' if len(items) == 1 else 'items'} to the playlist")

    def on_open(self, evt=None):
        with wx.FileDialog(self, "Open media files or playlists", wildcard=MEDIA_WILDCARD,
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.open_paths(dlg.GetPaths(), replace=True)

    def on_add(self, evt=None):
        with wx.FileDialog(self, "Add media files or playlists", wildcard=MEDIA_WILDCARD,
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.open_paths(dlg.GetPaths(), replace=False)

    def on_open_playlist(self, evt=None):
        with wx.FileDialog(self, "Open playlist", wildcard=PLAYLIST_WILDCARD,
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.open_paths([dlg.GetPath()], replace=True)

    def on_save_playlist(self, evt=None):
        if not self.playlist:
            return self.speak("The playlist is empty")
        with wx.FileDialog(self, "Save playlist", wildcard=PLAYLIST_WILDCARD,
                           defaultFile="playlist.m3u8",
                           style=wx.FD_SAVE | wx.FD_OVERWRITE_PROMPT) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            path = dlg.GetPath()
        if not path.lower().endswith(PLAYLIST_EXTS):
            path += ".m3u8"
        try:
            write_m3u(path, self.playlist)
            self.speak(f"Playlist saved as {os.path.basename(path)}")
        except Exception as e:
            wx.MessageBox(f"Couldn't save the playlist: {e}", "Error", wx.ICON_ERROR)

    def on_list_key(self, evt):
        if evt.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.on_list_activate()
        else:
            evt.Skip()

    def on_list_activate(self, evt=None):
        sel = self.list_box.GetSelection()
        if sel != wx.NOT_FOUND:
            self.play_index(sel)

    def on_remove(self, evt=None):
        sel = self.list_box.GetSelection()
        if sel == wx.NOT_FOUND:
            return self.speak("Nothing selected")
        removed = self.playlist.pop(sel)
        if sel == self.index:
            self.player.stop()
            self.index = -1
        elif sel < self.index:
            self.index -= 1
        self.refresh_list()
        if self.playlist:
            self.list_box.SetSelection(min(sel, len(self.playlist) - 1))
        self.speak(f"Removed {removed['title']}")

    def move_selected(self, direction):
        sel = self.list_box.GetSelection()
        target = sel + direction
        if sel == wx.NOT_FOUND or not 0 <= target < len(self.playlist):
            return
        self.playlist[sel], self.playlist[target] = self.playlist[target], self.playlist[sel]
        if self.index == sel:
            self.index = target
        elif self.index == target:
            self.index = sel
        self.refresh_list()
        self.list_box.SetSelection(target)
        self.speak(f"Moved to position {target + 1}")

    def on_clear(self, evt=None):
        self.player.stop()
        self.playlist = []
        self.index = -1
        self.refresh_list()
        self.SetTitle(APP_TITLE)
        self.speak("Playlist cleared")

    # ---------- playback ----------
    def play_index(self, i, start_ms=0, autoplay=True, announce_it=True):
        if not 0 <= i < len(self.playlist):
            return
        item = self.playlist[i]
        media = self.instance.media_new(item["path"])
        if start_ms:
            media.add_option(f":start-time={start_ms / 1000:.3f}")
        self.player.set_media(media)
        self.player.set_hwnd(self.video_panel.GetHandle())
        self.index = i
        self.end_handled = False
        self.list_box.SetSelection(i)
        self.SetTitle(f"{item['title']} - {APP_TITLE}")
        self.chapters = item.get("chapters") or []
        self.last_chapter = None
        if "chapters" not in item:
            self.load_chapters(item)
        if autoplay:
            self.player.play()
            self.apply_speed()
            if announce_it:
                self.speak(f"Playing {item['title']}")

    def load_chapters(self, item):
        """Read chapters in the background so playback isn't delayed."""
        def work():
            chapters = read_chapters(item["path"])
            wx.CallAfter(self.chapters_loaded, item, chapters)

        threading.Thread(target=work, daemon=True).start()

    def chapters_loaded(self, item, chapters):
        if not self:
            return
        item["chapters"] = chapters
        if item is self.current:
            self.chapters = chapters
            self.last_chapter = self.chapter_at(self.player.get_time()) if chapters else None

    def on_play_pause(self, evt=None):
        if self.current is None:
            if self.playlist:
                sel = self.list_box.GetSelection()
                return self.play_index(sel if sel != wx.NOT_FOUND else 0)
            return self.on_open()
        if self.player.is_playing():
            self.player.pause()
            self.speak("Paused")
        elif self.player.get_state() in (vlc.State.Ended, vlc.State.Stopped, vlc.State.Error):
            self.play_index(self.index)  # finished or stopped: start over
        else:
            self.player.play()
            self.apply_speed()
            self.speak("Playing")

    def on_stop(self, evt=None):
        self.player.stop()
        self.speak("Stopped")

    def on_next(self, evt=None):
        if self.index + 1 < len(self.playlist):
            self.play_index(self.index + 1)
        else:
            self.speak("End of playlist")

    def on_previous(self, evt=None):
        if self.current is None:
            return
        if self.player.get_time() > 3000 or self.index == 0:
            self.player.set_time(0)
            self.speak("Start of track")
        else:
            self.play_index(self.index - 1)

    def seek(self, delta, message=None):
        if self.current is None:
            return
        length = self.player.get_length()
        t = max(0, self.player.get_time() + delta)
        if length > 0:
            t = min(t, length - 500)
        self.player.set_time(int(t))
        self.last_chapter = self.chapter_at(t) if self.chapters else None
        self.speak(f"{message}, {fmt_time(t)}" if message else fmt_time(t))

    def jump(self, direction, setting):
        seconds = int(self.settings[setting])
        word = "Forward" if direction > 0 else "Back"
        self.seek(direction * seconds * 1000, f"{word} {seconds_label(seconds)}")

    def on_jump_distances(self, evt=None):
        with JumpDistancesDialog(self, self.settings["jump_short"], self.settings["jump_long"]) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            short, long = dlg.values()
        self.settings["jump_short"], self.settings["jump_long"] = short, long
        save_settings(self.settings)
        self.speak(f"Short jump {seconds_label(short)}, long jump {seconds_label(long)}")

    # ----- speed -----
    def apply_speed(self):
        rate = float(self.settings["speed"])
        self.player.set_rate(rate)
        wx.CallLater(300, lambda: self and self.player.set_rate(rate))  # some files reset it on start

    def set_speed(self, rate):
        rate = round(max(0.5, min(3.0, rate)), 2)
        self.settings["speed"] = rate
        save_settings(self.settings)
        self.player.set_rate(rate)
        self.speak(speed_label(rate).capitalize())

    def change_speed(self, delta):
        self.set_speed(float(self.settings["speed"]) + delta)

    def on_choose_speed(self, evt=None):
        labels = [speed_label(r).capitalize() for r in SPEED_CHOICES]
        with wx.SingleChoiceDialog(self, "Playback speed:", "Choose speed", labels) as dlg:
            current = float(self.settings["speed"])
            closest = min(range(len(SPEED_CHOICES)), key=lambda n: abs(SPEED_CHOICES[n] - current))
            dlg.SetSelection(closest)
            if dlg.ShowModal() == wx.ID_OK:
                self.set_speed(SPEED_CHOICES[dlg.GetSelection()])

    # ----- chapters -----
    def chapter_at(self, ms):
        index = 0
        for n, chapter in enumerate(self.chapters):
            if chapter["ms"] <= ms + 250:
                index = n
        return index

    def chapter_text(self, n):
        return f"Chapter {n + 1} of {len(self.chapters)}: {self.chapters[n]['title']}"

    def require_chapters(self):
        if self.current is None:
            self.speak("Nothing is playing")
            return False
        if not self.chapters:
            self.speak("This file has no chapters" if "chapters" in self.current
                       else "Still reading chapters, try again in a moment")
            return False
        return True

    def go_to_chapter(self, n):
        self.last_chapter = n
        self.go_to(self.chapters[n]["ms"], self.chapter_text(n))

    def on_next_chapter(self, evt=None):
        if not self.require_chapters():
            return
        n = self.chapter_at(self.player.get_time())
        if n + 1 < len(self.chapters):
            self.go_to_chapter(n + 1)
        else:
            self.speak("This is the last chapter")

    def on_previous_chapter(self, evt=None):
        if not self.require_chapters():
            return
        t = self.player.get_time()
        n = self.chapter_at(t)
        # Like a CD player: go to the start of this chapter, or to the previous
        # one if you're already within 3 seconds of the start.
        if t - self.chapters[n]["ms"] < 3000 and n > 0:
            n -= 1
        self.go_to_chapter(n)

    def on_chapter_list(self, evt=None):
        if not self.require_chapters():
            return
        labels = [f"{n + 1}. {c['title']} ({fmt_time(c['ms'])})" for n, c in enumerate(self.chapters)]
        with wx.SingleChoiceDialog(self, "Choose a chapter:", "Chapters", labels) as dlg:
            dlg.SetSelection(self.chapter_at(self.player.get_time()))
            if dlg.ShowModal() == wx.ID_OK:
                self.go_to_chapter(dlg.GetSelection())

    def on_toggle_chapter_announce(self, evt):
        self.settings["announce_chapters"] = evt.IsChecked()
        save_settings(self.settings)
        self.speak("Chapter changes will be announced" if evt.IsChecked()
                   else "Chapter changes won't be announced")

    # ----- sleep timer -----
    def sleep_status(self):
        if not self.sleep:
            return "Sleep timer is off"
        if self.sleep["kind"] == "time":
            minutes = max(0, int((self.sleep["deadline"] - time.monotonic() + 59) // 60))
            return f"Sleep timer: {minutes} minute{'s' if minutes != 1 else ''} left"
        if self.sleep["kind"] == "chapter":
            return "Sleep timer: end of this chapter"
        return "Sleep timer: end of this track"

    def on_sleep_timer(self, evt=None):
        labels = [label for label, _ in SLEEP_CHOICES]
        with wx.SingleChoiceDialog(self, f"{self.sleep_status()}.\nStop playback after:",
                                   "Sleep timer", labels) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            label, value = SLEEP_CHOICES[dlg.GetSelection()]
        self.cancel_fade()
        if value is None:
            self.sleep = None
            return self.speak("Sleep timer off")
        if value == "chapter":
            if not self.chapters:
                self.speak("This file has no chapters, so the timer will stop at the end of the track")
                self.sleep = {"kind": "track"}
                return
            self.sleep = {"kind": "chapter", "index": self.chapter_at(self.player.get_time())}
        elif value == "track":
            self.sleep = {"kind": "track"}
        else:
            self.sleep = {"kind": "time", "deadline": time.monotonic() + value * 60}
        self.speak(f"Sleep timer set: {label.lower()}")

    def cancel_fade(self):
        if self.fade_volume is not None:
            self.player.audio_set_volume(self.fade_volume)
            self.fade_volume = None

    def sleep_now(self):
        self.sleep = None
        if self.player.is_playing():
            self.player.set_pause(1)
        self.cancel_fade()
        self.speak("Sleep timer finished. Playback paused.")

    def check_sleep(self):
        if not self.sleep:
            return
        kind = self.sleep["kind"]
        if kind == "time":
            remaining = self.sleep["deadline"] - time.monotonic()
            if remaining <= 0:
                return self.sleep_now()
            if remaining <= SLEEP_FADE_SECONDS and self.player.is_playing():
                if self.fade_volume is None:
                    self.fade_volume = self.player.audio_get_volume()
                self.player.audio_set_volume(int(self.fade_volume * remaining / SLEEP_FADE_SECONDS))
        elif kind == "chapter" and self.player.is_playing() and self.chapters:
            t = self.player.get_time()
            n = self.chapter_at(t)
            target = self.sleep["index"]
            speed = max(1.0, float(self.settings["speed"]))
            if n == target:
                if n + 1 < len(self.chapters) and t >= self.chapters[n + 1]["ms"] - 600:
                    self.sleep_now()
            elif n == target + 1 and t - self.chapters[n]["ms"] < 2000 * speed:
                self.sleep_now()  # just crossed into the next chapter
            else:
                self.sleep["index"] = n  # you moved to another chapter: follow it

    def change_volume(self, delta):
        v = max(0, min(100, self.player.audio_get_volume() + delta))
        self.player.audio_set_volume(v)
        self.vol_slider.SetValue(v)
        self.speak(f"Volume {v}")

    def announce_time(self, evt=None):
        if self.current is None:
            return self.speak("Nothing is playing")
        t = self.player.get_time()
        parts = [f"{fmt_time(t)} of {fmt_time(self.player.get_length())}"]
        if self.chapters:
            parts.append(self.chapter_text(self.chapter_at(t)))
        if abs(float(self.settings["speed"]) - 1.0) > 0.001:
            parts.append(speed_label(float(self.settings["speed"])))
        if self.sleep:
            parts.append(self.sleep_status())
        self.speak(". ".join(parts))

    def on_pos_slider(self, evt):
        self.player.set_time(self.pos_slider.GetValue() * 1000)

    def on_vol_slider(self, evt):
        self.player.audio_set_volume(self.vol_slider.GetValue())

    def on_timer(self, evt):
        if self.current is None:
            return
        t, length = self.player.get_time(), self.player.get_length()
        status = f"{fmt_time(t)} / {fmt_time(length)}"
        if abs(float(self.settings["speed"]) - 1.0) > 0.001:
            status += f", {float(self.settings['speed']):g}x"
        if self.sleep:
            status += ", sleep timer on"
        self.SetStatusText(status, 1)
        self.check_sleep()
        if self.chapters and self.player.is_playing():
            n = self.chapter_at(t)
            if self.last_chapter is None:
                self.last_chapter = n
            elif n != self.last_chapter:
                self.last_chapter = n
                if self.settings["announce_chapters"]:
                    self.speak(self.chapter_text(n))
        # Only move the slider when it isn't focused, so the screen reader
        # doesn't announce a new value every half second while you're on it.
        if length > 0 and wx.Window.FindFocus() is not self.pos_slider:
            self.pos_slider.SetMax(max(1, length // 1000))
            self.pos_slider.SetValue(max(0, t // 1000))
        state = self.player.get_state()
        if state == vlc.State.Ended and not self.end_handled:
            self.end_handled = True
            if self.sleep and self.sleep["kind"] in ("track", "chapter"):
                self.sleep = None
                self.speak("Sleep timer finished. Playback stopped.")
            elif self.index + 1 < len(self.playlist):
                self.play_index(self.index + 1)
            else:
                self.speak("End of playlist")
        elif state == vlc.State.Error and not self.end_handled:
            self.end_handled = True
            self.speak(f"Couldn't play {self.current['title']}")

    # ---------- bookmarks (M4B audiobooks only) ----------
    def current_m4b(self):
        item = self.current
        if item is None:
            self.speak("Nothing is playing")
            return None
        if not is_m4b(item["path"]):
            self.speak("Bookmarks are available for M4B audiobooks")
            return None
        return item

    def on_add_bookmark(self, evt=None):
        item = self.current_m4b()
        if item is None:
            return
        ms = max(0, self.player.get_time())
        with wx.TextEntryDialog(self, f"Name for the bookmark at {fmt_time(ms)}:",
                                "Add bookmark", f"Bookmark at {fmt_time(ms)}") as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            name = dlg.GetValue().strip() or f"Bookmark at {fmt_time(ms)}"
        data = load_bookmarks()
        data.setdefault(bookmark_key(item["path"]), []).append({"ms": int(ms), "name": name})
        try:
            save_bookmarks(data)
            self.speak(f"Bookmark added at {fmt_time(ms)}")
        except Exception as e:
            wx.MessageBox(f"Couldn't save the bookmark: {e}", "Error", wx.ICON_ERROR)

    def on_list_bookmarks(self, evt=None):
        item = self.current_m4b()
        if item is None:
            return
        data = load_bookmarks()
        key = bookmark_key(item["path"])
        marks = data.get(key, [])
        if not marks:
            return self.speak("No bookmarks for this audiobook yet. Press Control B to add one.")
        with BookmarksDialog(self, item["title"], marks) as dlg:
            result = dlg.ShowModal()
            chosen = dlg.chosen
        if marks:
            data[key] = marks
        else:
            data.pop(key, None)
        try:
            save_bookmarks(data)
        except Exception as e:
            wx.MessageBox(f"Couldn't save bookmarks: {e}", "Error", wx.ICON_ERROR)
        if result == wx.ID_OK and chosen is not None:
            self.go_to(chosen)

    def go_to(self, ms, message=None):
        state = self.player.get_state()
        if state in (vlc.State.Ended, vlc.State.Stopped, vlc.State.Error, vlc.State.NothingSpecial):
            self.play_index(self.index, start_ms=ms, announce_it=False)
        else:
            self.player.set_time(int(ms))
        if self.chapters:
            self.last_chapter = self.chapter_at(ms)
        self.speak(message or f"Moved to {fmt_time(ms)}")

    # ---------- tags ----------
    def on_tags(self, evt=None):
        item = self.current
        if item is None:
            return self.speak("Open a file first")
        if is_url(item["path"]):
            return self.speak("Internet streams don't have editable tags")
        try:
            audio = mutagen.File(item["path"], easy=True)
        except Exception as e:
            return wx.MessageBox(f"Couldn't read this file's tags: {e}", "Error", wx.ICON_ERROR)
        if audio is None:
            return wx.MessageBox("Tag editing isn't supported for this file type yet.",
                                 "Tags", wx.ICON_INFORMATION)
        with TagDialog(self, item["path"], audio) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            was_playing = self.player.is_playing()
            pos = max(0, self.player.get_time())
            self.player.stop()  # release the file so it can be written
            try:
                dlg.save()
                item["title"] = title_for(item["path"])
                self.refresh_list()
                self.speak("Tags saved")
            except Exception as e:
                wx.MessageBox(f"Couldn't save tags: {e}", "Error", wx.ICON_ERROR)
            self.play_index(self.index, start_ms=pos, autoplay=was_playing, announce_it=False)

    # ---------- converter ----------
    def on_convert(self, evt=None):
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            wx.MessageBox("The file converter needs FFmpeg. The installer from the GitHub "
                          "Releases page includes it. If you're running from source, put "
                          "ffmpeg.exe in an 'ffmpeg' folder next to this file, or install "
                          "FFmpeg and add it to your PATH.", "FFmpeg not found", wx.ICON_ERROR)
            return
        item = self.current
        source = item["path"] if item and not is_url(item["path"]) else ""
        dlg = ConvertDialog(self, ffmpeg, source, self.jobs.active_destinations())
        result = dlg.ShowModal()
        spec = dlg.spec
        dlg.Destroy()
        if result != wx.ID_OK or not spec:
            return
        queued = self.jobs.converting is not None
        self.jobs.start_conversion(spec)
        name = os.path.basename(spec["src"])
        if queued:
            self.speak(f"{name} added to the conversion queue. Press Control J to see progress.")
        else:
            self.speak(f"Converting {name} to {spec['label']}. Press Control J to see progress.")

    def play_converted(self, path):
        if not path or not os.path.exists(path):
            return self.speak("The converted file isn't there any more")
        start = len(self.playlist)
        new_items = self.items_from_paths([path])
        self.playlist.extend(new_items)
        self.refresh_list()
        self.notebook.SetSelection(0)
        self.Raise()
        self.play_index(start)
        self.fill_titles(new_items)

    def on_toggle_progress_beeps(self, evt):
        self.settings["progress_beeps"] = evt.IsChecked()
        save_settings(self.settings)
        self.speak("Progress beeps on" if evt.IsChecked() else "Progress beeps off")

    def on_close(self, evt):
        running = [j for j in self.jobs.jobs if j.kind == "convert" and j.active]
        if running and evt.CanVeto():
            count = len(running)
            if wx.MessageBox(f"{count} conversion{'s are' if count != 1 else ' is'} still running or "
                             "waiting. If you quit now, unfinished conversions are cancelled.\n\n"
                             "Quit anyway?", "Conversions in progress",
                             wx.YES_NO | wx.NO_DEFAULT | wx.ICON_QUESTION, self) != wx.YES:
                evt.Veto()
                return
        self.jobs.cancel_all()
        for job in running:  # wait for FFmpeg to stop, then remove its unfinished file
            proc = getattr(job, "proc", None)
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except Exception:
                    pass
                self.jobs.remove_partial(job.spec["dst"])
        self.timer.Stop()
        self.player.stop()
        self.player.release()
        self.instance.release()
        self.Destroy()


if __name__ == "__main__":
    app = wx.App()
    # VLC is started once and shared. --audio-time-stretch keeps voices at
    # their natural pitch when the speed changes.
    instance = vlc.Instance(["--file-caching=150", "--no-video-title-show", "--quiet",
                             "--audio-time-stretch"]) if vlc is not None else None
    startup_step("VLC engine started")
    if instance is None:
        wx.MessageBox(
            "The VLC playback engine wasn't found. Use the installer from the "
            "GitHub Releases page, or, if running from source, install 64-bit VLC "
            "or put a 'vlc' folder (libvlc.dll, libvlccore.dll and plugins) "
            "next to this file.",
            "VLC not found", wx.ICON_ERROR)
        sys.exit(1)
    frame = PlayerFrame(instance)
    frame.Show()
    startup_step("Window shown")
    start_paths = [a for a in sys.argv[1:] if os.path.exists(a) or is_url(a)]
    if start_paths:
        frame.open_paths(start_paths, replace=True)
    app.MainLoop()
