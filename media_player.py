"""
Accessible Media Player - starter version (Windows)

The installer built by GitHub Actions includes VLC's engine, so users need
nothing else. To run from source:
    - Python 3.10+ (64-bit)
    - Either 64-bit VLC installed, or a 'vlc' folder next to this file
      containing libvlc.dll, libvlccore.dll and the plugins folder
The Python packages (wxPython, python-vlc, mutagen, and accessible_output2
for screen reader speech) are installed automatically on first run.

Keyboard shortcuts (also listed in the menus):
    Ctrl+O          Open file
    Ctrl+P          Play / pause
    Ctrl+Shift+P    Stop
    Ctrl+Right/Left Seek forward / back 10 seconds
    Ctrl+Up/Down    Volume up / down
    Ctrl+T          Announce elapsed and total time
    Ctrl+I          View and edit tags
"""
import importlib.util
import os
import subprocess
import sys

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


def _use_bundled_vlc():
    """Point python-vlc at a private copy of VLC (a 'vlc' folder next to the
    program) so users don't need VLC installed. Falls back to an installed VLC."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    vlc_dir = os.path.join(base, "vlc")
    lib = os.path.join(vlc_dir, "libvlc.dll")
    if not os.path.isfile(lib):
        return
    if hasattr(os, "add_dll_directory"):
        os.add_dll_directory(vlc_dir)
    os.environ["PATH"] = vlc_dir + os.pathsep + os.environ.get("PATH", "")
    os.environ["PYTHON_VLC_LIB_PATH"] = lib
    os.environ["PYTHON_VLC_MODULE_PATH"] = vlc_dir
    os.environ["VLC_PLUGIN_PATH"] = os.path.join(vlc_dir, "plugins")


_use_bundled_vlc()

import wx
import mutagen

try:
    import vlc
except (ImportError, OSError, FileNotFoundError):
    vlc = None  # VLC itself isn't installed; handled at startup

try:
    from accessible_output2.outputs.auto import Auto
    _speaker = Auto()
except Exception:
    _speaker = None

TAG_FIELDS = [
    ("title", "Title"),
    ("artist", "Artist"),
    ("album", "Album"),
    ("albumartist", "Album artist"),
    ("date", "Year"),
    ("genre", "Genre"),
    ("tracknumber", "Track number"),
]

MEDIA_WILDCARD = (
    "Media files|*.mp3;*.flac;*.ogg;*.opus;*.m4a;*.aac;*.wav;*.wma;"
    "*.mp4;*.mkv;*.avi;*.mov;*.wmv;*.webm;*.m4v;*.ts|All files (*.*)|*.*"
)


def fmt_time(ms):
    if ms is None or ms < 0:
        return "0:00"
    s = ms // 1000
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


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


class PlayerFrame(wx.Frame):
    SEEK_MS = 10_000
    VOLUME_STEP = 5

    def __init__(self):
        super().__init__(None, title="Accessible Media Player", size=(900, 600))
        self.instance = vlc.Instance()
        self.player = self.instance.media_player_new()
        self.current_path = None
        self.end_announced = False

        self._build_menu()
        self._build_controls()
        self.CreateStatusBar(2)
        self.SetStatusWidths([-2, -1])

        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_timer, self.timer)
        self.timer.Start(500)
        self.Bind(wx.EVT_CLOSE, self.on_close)

        self.speak("Ready. Press Control O to open a file.")

    # ---------- UI ----------
    def _build_menu(self):
        bar = wx.MenuBar()
        file_menu = wx.Menu()
        self._add(file_menu, "&Open...\tCtrl+O", self.on_open)
        self._add(file_menu, "&Tags and file info...\tCtrl+I", self.on_tags)
        file_menu.AppendSeparator()
        self._add(file_menu, "E&xit", lambda e: self.Close(), wx.ID_EXIT)

        play_menu = wx.Menu()
        self._add(play_menu, "&Play/Pause\tCtrl+P", self.on_play_pause)
        self._add(play_menu, "&Stop\tCtrl+Shift+P", self.on_stop)
        self._add(play_menu, "&Forward 10 seconds\tCtrl+Right", lambda e: self.seek(self.SEEK_MS))
        self._add(play_menu, "&Back 10 seconds\tCtrl+Left", lambda e: self.seek(-self.SEEK_MS))
        self._add(play_menu, "Volume &up\tCtrl+Up", lambda e: self.change_volume(self.VOLUME_STEP))
        self._add(play_menu, "Volume &down\tCtrl+Down", lambda e: self.change_volume(-self.VOLUME_STEP))
        self._add(play_menu, "Announce &time\tCtrl+T", self.announce_time)

        bar.Append(file_menu, "&File")
        bar.Append(play_menu, "&Playback")
        self.SetMenuBar(bar)

    def _add(self, menu, label, handler, item_id=wx.ID_ANY):
        item = menu.Append(item_id, label)
        self.Bind(wx.EVT_MENU, handler, item)

    def _build_controls(self):
        panel = wx.Panel(self)
        self.video_panel = wx.Panel(panel)
        self.video_panel.SetBackgroundColour(wx.BLACK)

        self.play_btn = wx.Button(panel, label="Play/Pause")
        self.stop_btn = wx.Button(panel, label="Stop")
        pos_lbl = wx.StaticText(panel, label="Position in seconds:")
        self.pos_slider = wx.Slider(panel, value=0, minValue=0, maxValue=1, name="Position in seconds")
        vol_lbl = wx.StaticText(panel, label="Volume:")
        self.vol_slider = wx.Slider(panel, value=80, minValue=0, maxValue=100, name="Volume")

        self.play_btn.Bind(wx.EVT_BUTTON, self.on_play_pause)
        self.stop_btn.Bind(wx.EVT_BUTTON, self.on_stop)
        self.pos_slider.Bind(wx.EVT_SLIDER, self.on_pos_slider)
        self.vol_slider.Bind(wx.EVT_SLIDER, self.on_vol_slider)

        row = wx.BoxSizer(wx.HORIZONTAL)
        row.Add(self.play_btn, 0, wx.ALL, 4)
        row.Add(self.stop_btn, 0, wx.ALL, 4)
        row.Add(pos_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        row.Add(self.pos_slider, 1, wx.EXPAND | wx.ALL, 4)
        row.Add(vol_lbl, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        row.Add(self.vol_slider, 0, wx.ALL, 4)

        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(self.video_panel, 1, wx.EXPAND)
        root.Add(row, 0, wx.EXPAND)
        panel.SetSizer(root)
        self.player.audio_set_volume(80)
        self.play_btn.SetFocus()

    def speak(self, text):
        self.SetStatusText(text, 0)
        if _speaker:
            try:
                _speaker.speak(text, interrupt=True)
            except Exception:
                pass

    # ---------- playback ----------
    def load(self, path, start_ms=0, autoplay=True):
        self.player.set_media(self.instance.media_new(path))
        self.player.set_hwnd(self.video_panel.GetHandle())
        self.current_path = path
        self.end_announced = False
        self.player.play()
        if start_ms:
            wx.CallLater(300, self.player.set_time, start_ms)
        if not autoplay:
            wx.CallLater(400, self.player.set_pause, 1)
        self.SetTitle(f"{os.path.basename(path)} - Accessible Media Player")

    def describe(self, path):
        try:
            audio = mutagen.File(path, easy=True)
            title = audio["title"][0] if audio else None
            artist = audio["artist"][0] if audio and "artist" in audio else None
        except Exception:
            title = artist = None
        name = title or os.path.basename(path)
        return f"{name} by {artist}" if artist else name

    def on_open(self, evt=None):
        with wx.FileDialog(self, "Open media file", wildcard=MEDIA_WILDCARD,
                           style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dlg:
            if dlg.ShowModal() == wx.ID_OK:
                self.open_path(dlg.GetPath())

    def open_path(self, path):
        self.load(path)
        self.speak(f"Playing {self.describe(path)}")

    def on_play_pause(self, evt=None):
        if not self.current_path:
            return self.on_open()
        if self.player.is_playing():
            self.player.pause()
            self.speak("Paused")
        else:
            if self.player.get_state() == vlc.State.Ended:
                self.player.stop()
                self.end_announced = False
            self.player.play()
            self.speak("Playing")

    def on_stop(self, evt=None):
        self.player.stop()
        self.speak("Stopped")

    def seek(self, delta):
        if not self.current_path:
            return
        length = self.player.get_length()
        t = max(0, self.player.get_time() + delta)
        if length > 0:
            t = min(t, length - 500)
        self.player.set_time(t)
        self.speak(fmt_time(t))

    def change_volume(self, delta):
        v = max(0, min(100, self.player.audio_get_volume() + delta))
        self.player.audio_set_volume(v)
        self.vol_slider.SetValue(v)
        self.speak(f"Volume {v}")

    def announce_time(self, evt=None):
        if not self.current_path:
            return self.speak("Nothing is playing")
        self.speak(f"{fmt_time(self.player.get_time())} of {fmt_time(self.player.get_length())}")

    def on_pos_slider(self, evt):
        self.player.set_time(self.pos_slider.GetValue() * 1000)

    def on_vol_slider(self, evt):
        self.player.audio_set_volume(self.vol_slider.GetValue())

    def on_timer(self, evt):
        if not self.current_path:
            return
        t, length = self.player.get_time(), self.player.get_length()
        self.SetStatusText(f"{fmt_time(t)} / {fmt_time(length)}", 1)
        # Only move the slider when it isn't focused, so the screen reader
        # doesn't announce a new value every half second while you're on it.
        if length > 0 and wx.Window.FindFocus() is not self.pos_slider:
            self.pos_slider.SetMax(max(1, length // 1000))
            self.pos_slider.SetValue(max(0, t // 1000))
        if self.player.get_state() == vlc.State.Ended and not self.end_announced:
            self.end_announced = True
            self.speak("End of file")

    # ---------- tags ----------
    def on_tags(self, evt=None):
        if not self.current_path:
            return self.speak("Open a file first")
        try:
            audio = mutagen.File(self.current_path, easy=True)
        except Exception as e:
            return wx.MessageBox(f"Couldn't read this file's tags: {e}", "Error", wx.ICON_ERROR)
        if audio is None:
            return wx.MessageBox("Tag editing isn't supported for this file type yet.",
                                 "Tags", wx.ICON_INFORMATION)
        with TagDialog(self, self.current_path, audio) as dlg:
            if dlg.ShowModal() != wx.ID_OK:
                return
            was_playing = self.player.is_playing()
            pos = self.player.get_time()
            self.player.stop()  # release the file so it can be written
            try:
                dlg.save()
                self.speak("Tags saved")
            except Exception as e:
                wx.MessageBox(f"Couldn't save tags: {e}", "Error", wx.ICON_ERROR)
            self.load(self.current_path, start_ms=pos, autoplay=was_playing)

    def on_close(self, evt):
        self.timer.Stop()
        self.player.stop()
        self.player.release()
        self.instance.release()
        self.Destroy()


if __name__ == "__main__":
    app = wx.App()
    if vlc is None or vlc.Instance() is None:
        wx.MessageBox(
            "The VLC playback engine wasn't found. Use the installer from the "
            "GitHub Releases page, or, if running from source, install 64-bit VLC "
            "or put a 'vlc' folder (libvlc.dll, libvlccore.dll and plugins) "
            "next to this file.",
            "VLC not found", wx.ICON_ERROR)
        sys.exit(1)
    frame = PlayerFrame()
    frame.Show()
    if len(sys.argv) > 1 and os.path.isfile(sys.argv[1]):
        frame.open_path(sys.argv[1])
    app.MainLoop()
