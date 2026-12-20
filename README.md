# Accessible Media Player for Windows

A media player built for screen reader users (NVDA, JAWS, Narrator). It plays nearly any audio or video format using VLC's engine, supports M3U playlists, and includes a file converter. VLC and FFmpeg are bundled with the installer, so nothing else needs to be installed.

## Download

Get the installer or the portable zip from the Releases page.

## Features

- Library browser like iTunes: browse all tracks, songs, artists, albums, genres, audiobooks, videos, playlists, recently added or folders, with search
- Plays nearly any audio or video format, plus internet streams in playlists
- Playlist with M3U and M3U8 support: open, save, add, remove and reorder
- Background progress window (Ctrl+J) for conversions and library scans, with NVDA-style progress beeps when NVDA is running
- File converter: MP3, WAV, FLAC, M4A (AAC), M4B audiobook, OGG Vorbis, Opus, MP4 and MKV video
- M4B audiobooks, with named bookmarks saved separately for each audiobook
- Chapter navigation with spoken chapter titles (M4B, MP4, MKV and other files with chapters)
- Playback speed from 0.5x to 3x, keeping voices at their natural pitch
- Adjustable short and long jump distances
- Sleep timer: after a set time, or at the end of the chapter or track
- View and edit tags (MP3, FLAC, OGG, Opus, M4A, M4B)
- Spoken announcements through whichever screen reader is running: NVDA, JAWS or Narrator

## Keyboard shortcuts

When the program opens, focus starts on the Play/Pause button. The playlist is last in the Tab order.


- Ctrl+O: open files (replaces the playlist)
- Ctrl+Shift+O: add files to the playlist
- Ctrl+L: open an M3U playlist
- Ctrl+S: save the playlist as M3U
- Ctrl+Shift+C: convert a file (it runs in the background)
- Ctrl+J: progress window for conversions and library scans
- Ctrl+Shift+J: speak the progress of running tasks
- Ctrl+I: view and edit tags and file info
- Ctrl+P: play or pause
- Ctrl+Shift+P: stop
- Ctrl+Shift+Right and Ctrl+Shift+Left: next and previous track
- Ctrl+Right and Ctrl+Left: long jump forward or back (30 seconds by default)
- Alt+Right and Alt+Left: short jump forward or back (5 seconds by default)
- Ctrl+PageDown and Ctrl+PageUp: next and previous chapter
- Ctrl+Shift+L: chapter list
- Ctrl+Shift+Up and Ctrl+Shift+Down: faster and slower
- Ctrl+0: normal speed
- Ctrl+Shift+T: sleep timer
- Ctrl+Up and Ctrl+Down: volume
- Ctrl+1 and Ctrl+2: switch between the player and the library
- Ctrl+T: speak the time, plus the chapter, speed and sleep timer when they apply
- Ctrl+B: add a bookmark (M4B audiobooks)
- Ctrl+Shift+B: list, rename, delete or go to the current audiobook's bookmarks
- In the playlist: Enter plays the selected item, Delete removes it, and Alt+Up or Alt+Down moves it

Jump distances can be changed from the Playback menu (Jump distances). Speed and jump settings are remembered between sessions.

## Progress window

Conversions and library scans run in the background, so you can keep using the player. Press Ctrl+J to open the progress window. Each task has a status line you can Tab to, plus Cancel, and for finished conversions Play and Open file location. Escape hides the window without stopping anything. Conversions wait their turn in a queue. While NVDA is running, the player plays NVDA-style progress beeps (turn them off under View, Progress beeps). With JAWS or Narrator, conversions announce every 25 percent instead.

## Library

Press Ctrl+2 to open the library. Choose how to browse in "Browse by", type in "Search library" to filter, then use the lists: Enter on an artist, album, genre or playlist plays all of it, and Enter on a track plays from that track. The context menu (Applications key or Shift+F10) on a track also offers Add to playlist and Open file location. "All tracks" lists every media file in your library folders, duplicates included, and "Folders" lets you browse folder by folder. The library starts with your Music and Videos folders; use "Library folders" to add others, such as an external drive. If a drive isn't connected, its tracks are hidden and come back as soon as it's plugged in again, without being read from scratch. New and changed files are picked up automatically each time the program starts.

## Building

Every push to main builds the installer automatically with GitHub Actions; download it from the run's Artifacts. Pushing a tag like `v1.0.0` also publishes a Release.

To run from source, install 64-bit Python and 64-bit VLC, then run `python media_player.py`. Missing Python packages install automatically on first run. For the converter, put `ffmpeg.exe` in an `ffmpeg` folder next to the script, or install FFmpeg and add it to your PATH.

## Licenses

The installer includes VLC's engine (LGPL/GPL) and FFmpeg (GPL). Their license files are included alongside them.
