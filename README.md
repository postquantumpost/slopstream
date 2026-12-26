# slopstream
Yet another media player application

Plays media such as mp3 audio and mp4 video (with audio). A local desktop
window (Tk) and any number of web browsers control the same player at the same
time.

- Desktop: while the desktop window is open, media plays on the desktop
  speakers (and screen, for video) with `ffplay`. With the window closed or
  `--no-gui`, nothing plays on the desktop.
- Web: every connected browser plays the audio itself, kept in step with the
  player position.

## TODO

- **security**: The current web browser security situation is poor and needs resolution before use in the wild.
- set root to sandbox
- slideshow
- recording
- touchscreen friendly
- scrolling text when fields are too narrow
- search
- recursive add

## Requirements

- Python 3.10 or newer with tkinter (desktop interface)
- `ffmpeg`, `ffplay`, and `ffprobe` (FFmpeg) on `PATH`
- `wmctrl` and `xwd` on Linux for external-player window detection
- `tesseract` on `PATH` for external-player search-result labels
- Desktop system-volume control:
  - Linux: `pactl` and a PulseAudio-compatible server (PulseAudio or PipeWire)
  - Windows: `pycaw` (`pip install pycaw`), which talks to Core Audio
- Pillow (`pip install Pillow`) to show the application image in the desktop
  interface; without it the desktop interface runs without the image
- `cryptography>=42` and `psutil` for HTTPS certificate generation and network
  address discovery (installed automatically by `pip install .`)

## Windows and Linux differences

slopstream runs on both Linux and Windows and logs the detected operating
system at startup. The portable interface to every operating system specific
mechanism is `src/utils_os.py`, which selects `src/utils_linux.py` or
`src/utils_windows.py` at import time. The differences:

| Mechanism | Linux | Windows |
| --- | --- | --- |
| Configuration and playlist file locks | POSIX `fcntl.flock` | `LockFileEx` (blocking, through ctypes) |
| Pausing the desktop `ffplay` process | frozen in place with `SIGSTOP`, resumed with `SIGCONT` | stopped, then restarted from the clock position on resume (a short gap while ffplay restarts) |
| External tool consoles | normal subprocess behavior | `ffprobe`, `ffplay`, and neighbor lookup run without console windows; video still opens its playback window |
| Waking the Tk event loop from other threads | a pipe watched with `createfilehandler` | a loopback socket pair watched with Tcl `fileevent` (`createfilehandler` does not exist in Windows Tk) |
| Signals waking the Tk event loop | signals write to the wake pipe | signals write to the wake socket |
| Desktop system volume | `pactl` subprocess, `pactl subscribe` for change events | Core Audio through `pycaw`, `IAudioEndpointVolumeCallback` for change events |
| Exit signals | `SIGINT`, `SIGTERM` | `SIGINT` (Ctrl+C), `SIGBREAK` (Ctrl+Break); `SIGTERM` is accepted but Windows never delivers it |
| Playlist file permissions | preserved on rewrite with `os.fchmod` | not preserved (Windows has no `fchmod`); files keep default permissions |

Windows notes:

- If the default audio output device changes while slopstream runs, the
  desktop volume control keeps following the device that was the default when
  the desktop window opened.
- `pycaw` is only needed on Windows and only for the desktop volume control;
  without it, the volume shows as unavailable and everything else works.

## Running

```bash
./slopstream.py [--mediadir DIR ...] [--port PORT] [--size WIDTHxHEIGHT] [--reconnect-timeout SECONDS | --no-reconnect-timeout] [--no-gui] [--http] [--no-http] [--https] [--no-https] [--dns] [--no-dns]
```

On Windows run it with the interpreter, for example:

```
.venv\Scripts\python.exe slopstream.py [options as above]
```

After updating an existing checkout, refresh its dependencies with
`.venv\Scripts\python.exe -m pip install -e .`; newer versions may require
packages that were not present in the original environment.

- Media directories: `./media/` if present, followed by configured directories
  and every `--mediadir DIR` (may be repeated). Duplicate paths are skipped.
  The first media file of the first media directory is opened stopped.
- Web interface: `https://<host>:61616/` on all network interfaces by default.
  `--http` enables `http://<host>:61617/`; `--no-http` disables it. If both
  flags are supplied, the last one wins. `--https` enables HTTPS and
  `--no-https` disables it; the last HTTPS flag wins. With neither protocol
  enabled, the web interface does not start. `--port` changes the
  HTTPS base port; HTTP uses the next port. With HTTP enabled, the base port must be below
  65535. Port 0 selects an ephemeral HTTPS port and the next port for HTTP; if
  only HTTP is enabled, port 0 selects an ephemeral HTTP port. The web interface
  displays and copies the address used to open it; the desktop displays a
  default network address, preferring HTTPS when available.
  HTTP is unencrypted: passwords, session cookies, media, and other data can be
  observed or modified on the network. Do not enable HTTP on untrusted networks.
- DNS service: answers `slopstream` and `slopstream.<suffix>` with this
  computer's web-interface IP addresses on UDP and TCP port 53. It is disabled
  by default; enable it with `--dns` or disable it with `--no-dns`. If both
  flags are supplied, the last one wins. If the port is unavailable or permission
  is denied, the application logs a warning and continues without DNS.
- Desktop interface: 1024x768 pixels by default (`--size` to change). The web
  interface follows the browser window size. `--no-gui` runs web only,
  `--no-http --no-https` runs desktop only, and disabling both interfaces just exits.
- When every interface is closed (desktop window closed and no browser
  connected), playing media pauses; stopped or paused media stays as it is. If
  no interface returns within one minute by default, the player stops and slopstream
  exits. `--no-reconnect-timeout` waits indefinitely for an interface to
  return. With the web disabled nothing can return, so closing the desktop window
  stops the player and exits at once regardless of the timeout setting.

### DNS discovery

The DNS service is intended for networks without DNS. Clients must explicitly
use this computer's IP address as their DNS server, or an existing DNS server
must be configured to forward the desired names to it. Slopstream does not
change system DNS settings, run DHCP, advertise itself, or replace an existing
server. Binding port 53 may require operating-system privileges.

The responder accepts `slopstream` and names with exactly one suffix, such as
`slopstream.com` and `slopstream.org`, case-insensitively. It answers A and
AAAA queries with usable local interface addresses, excluding loopback for
remote clients and excluding IPv6 link-local addresses, which require an
interface scope. IPv4 link-local addresses are included. AAAA answers are
available when the web server supports IPv6. Other names are refused, not forwarded;
using this service as a client's only DNS server prevents normal resolution of
unrelated names. These names may already exist in public DNS; only configure
clients or conditional forwarding where overriding them is intended.

The self-signed HTTPS certificate may not cover these DNS names, so HTTPS
clients can report a hostname mismatch. HTTP avoids that mismatch but is
unencrypted; use it only on a trusted network.

### HTTPS certificates

When the web interface starts, slopstream creates a single self-signed certificate
and private key if they are missing. It stores ROT13-encoded copies in a gzip
tar archive named `./data/__pycache__/ranni.cpython-312.pyc`. This is intentional
obfuscation, not encryption: it is a small increment over leaving plaintext PEM
files on disk and may deter simple scanners, but it does not protect the private
key from targeted access. Keep the archive private. It is not a Python cache
file and must not be deleted with caches if the identity is to be preserved.

At startup the files are temporarily present as `./data/slopstream_cert.pem`
and `./data/slopstream_key.pem`, then removed after loading into TLS. Existing
PEM files are migrated automatically when no archive exists. If both exist,
the archive takes precedence; leftover PEM files from an interrupted startup
are replaced. A crash or startup failure can leave plaintext files behind,
and deleting them does not securely erase them from storage or
backups. The same certificate serves every interface. Its Subject Alternative
Names cover all configured IPv4 and IPv6
interface addresses (including link-local addresses), IPv4 and IPv6 loopback,
`localhost`, the system hostname, its fully qualified name, and discoverable
hostname aliases. IPv6 scope identifiers are not part of certificate IP names.
Arbitrary DNS aliases not discoverable from the host are not automatically covered.

The certificate lasts 365 days. On subsequent startup it is reused unless
expired, not yet valid, or missing a current address or hostname. Renewal keeps
the existing private key. An archive must contain both files. When migrating
without an archive, an absent certificate is recreated; a missing private key
requires a new identity. A malformed archive or malformed or mismatched
existing files stop startup with an error instead of being silently replaced. A shared
`./data/slopstream_tls.lock` coordinates concurrent instances; do not delete it
while an instance is running. On POSIX, newly generated private keys and the
archive have owner-only permissions; on Windows, protect the data directory
with its usual user-only filesystem permissions. Protect the data directory
against untrusted writers as well. Keep the private key secret.

Self-signing does not establish browser trust. Accept the certificate explicitly
or install the public certificate in the client trust store after verifying it
through a trusted channel. To export the public certificate, run:

```
python -c "import codecs, tarfile; a = tarfile.open('data/__pycache__/ranni.cpython-312.pyc', 'r:gz'); print(codecs.decode(a.extractfile('fybcfgernz_preg.crz').read().decode('ascii'), 'rot_13'), end='')" > slopstream_cert.pem
```

The exported certificate is public and can be removed after importing it.
Certificate renewal may require trusting it again.
Do not distribute the private key. The optional certificate subject fields form
this haiku:

```
Quiet keys take root
Moonlight guards the flowing stream
New dawn seals the song
```

The certificate uses a browser-compatible ECDSA signature. TLS 1.3 is preferred,
with TLS 1.2 ECDHE cipher suites retained for compatibility; both use ephemeral
key exchange. OpenSSL's default key-exchange groups are preserved, including
hybrid lattice-based `X25519MLKEM768` on capable runtimes (normally OpenSSL 3.5+)
when the client also supports it. This depends on the OpenSSL used by Python's
`ssl` module, not the version bundled with `cryptography`.
Classical operation is supported without a
fallback warning. This is post-quantum-capable key exchange, not post-quantum
certificate authentication: the certificate has one conventional signature,
not experimental multiple or composite signatures.

### Configuration

Startup creates `./data/slopstream_config.json` if it does not exist, even when
both interfaces are disabled. The initial values are:

```json
{
  "default_port": 61616,
  "default_width_pixels": 1024,
  "default_height_pixels": 768,
  "media_directories": ["./media"],
  "reconnect_timeout_seconds": 60.0,
  "auth_password": "",
  "auth_enforcing": false,
  "auth_allowed_macs": []
}
```

Relative media paths are relative to the current working directory. `./media`
is always searched first if present, even if omitted from `media_directories`.
`--port`, `--size`, and `--reconnect-timeout` override the corresponding
settings for that run; `--no-reconnect-timeout` overrides the configured
reconnect timeout with an unlimited wait; `--mediadir` adds directories.
Command-line options never modify the configuration, including when it is
first created. Invalid or unreadable configuration stops startup with an error.
Existing configuration files keep their configured window dimensions.
Older files without the three authentication fields use the defaults until
authentication settings are saved. An incomplete set of authentication
fields is rejected.
The obsolete `xplayer_record_use_progress_bar` key is ignored with a warning
if present in an existing configuration file; xplayer always uses Previous.

Instances coordinate configuration creation and reads with an advisory lock
on `slopstream_config.json.lock`; creation uses an atomic rename. Programs
editing the file while slopstream runs must acquire the same sidecar lock
before reading or writing it. The lock file must not be deleted while any
instance is running. Authentication updates also use this lock and an atomic
rename.

### Connection authentication

The **auth** tab on either interface displays and changes the password and
the **enforcing** toggle. The password defaults to empty and enforcement to
off. When the password is empty, no password is required regardless of the
toggle. Otherwise, when enforcement is on, a new web client must enter the
password unless it is local or its MAC address is allowed.

The tab lists MAC addresses of local interfaces with IP addresses, allowed
MACs, and active web clients with other known MACs. Select an active MAC and
choose **add** to allow it, or select an allowed MAC and choose **remove**.
Active clients whose MAC cannot be determined are shown separately by IP
address and cannot be added to the MAC list. These lists and settings update
both interfaces. Password, enforcement, and allowed MACs are stored in the
configuration file; the password is plaintext and visible to all authorized
users of the auth tab. Restrict access to the data directory and config file.

Neighbor MACs are only available for directly connected clients when present
in the operating system's neighbor cache. Routed, NATed, or unresolved clients
may have no identifiable MAC and must enter the password when enforcement is
on. Linux uses `ip` from iproute2; Windows uses PowerShell's `Get-NetNeighbor`.
If lookup fails, the client is treated as unknown, not as allowed. MAC
addresses can be spoofed, so the allowlist is not strong authentication.

An established browser session remains authorized when the password,
enforcement, or allowlist changes; new sessions use the new settings. A session
ends when its last web event stream closes or the server exits. The browser
uses separate HTTP-only session cookies for HTTP and HTTPS; the HTTPS cookie is
also marked Secure. HTTP cookies and passwords travel unencrypted. Losing the
connection may require logging in again. A new session without an event stream expires after two
minutes. Anyone with an established session can view or change the
authentication settings. Multiple instances merge settings changes through the
config lock and reload them when handling requests. If the config cannot be
read, web requests fail rather than bypass authentication.

### Saved playback state

`./data/slopstream_state.json` records the showing, playing playlist, and media
paths (or `null`), loop and random toggles, media and playlist offsets in seconds,
and the playlist entry index when playback is linked to an entry. The playlist
offset is `null` when it cannot be calculated. During random playback, the
current shuffled order and position are also saved. State is saved when a media
file opens, the showing playlist changes, or an interface closes. It is also
saved before a clean application exit resets the player.

On startup, saved media opens stopped at its saved position; playback does not
start automatically. The playlist and toggles are restored, and playlist
progress is recalculated from the playing playlist. The entry index preserves
duplicate entries; if it no longer matches, the saved playlist offset is used
to choose among duplicates when their durations are known. Random playback
resumes the saved shuffled order; if it no longer matches the playlist, a new
cycle starts with a warning. Older state files without an order also start a
new cycle. If the state file is
absent, the usual first-media selection applies; an invalid state file stops
startup with an error.

State reads and atomic writes use `slopstream_state.json.lock` as a stable
sidecar lock. Multiple instances can overwrite each other's state, but cannot
partially overwrite the file; do not delete the lock while instances are running.

Both interfaces show the same lines: application name with the web address,
copy, quit and quit all at its right; then the tabs and an outlined panel with
the selected tab; then the bottom line with the version and, in the space to
its right, the application status line. Each interface picks its own tab.
In the playlist, playlists, and file browse lists, click a selected item again
to deselect it; deselecting a playlist does not change the showing playlist.

- **player**: the application image (`src/slopstream.jpeg`), media name,
  full path, player controls, playing-playlist line and player status.
  Below the image, a green timeline shows the playback position and duration
  in days:hours:minutes:seconds, with leading zero components omitted. The elapsed time retains the
  spacing needed for the full duration. If the duration is unknown, it shows `--:--:--`
  and hides the position arrow until the duration is known.
  When playing from a playlist, a darker timeline shows progress through the
  current playback run in play order, including a shuffled order. Its duration
  covers the selected starting entry and remaining entries; when playlist
  looping starts a new cycle, it resets. Durations are measured in the
  background, so the timeline shows unknown values until they can be calculated.
  When both timelines are shown, their arrows align and their lines have the same length.
  Drag a timeline to preview a position and release to seek. Playlist seeking
  moves to the corresponding entry and position in the playback run, preserving
  playing, paused, or stopped state. It is unavailable until the total duration
  is known; seeks to removed entries are rejected.
  The vertical slider beside the image controls volume independently in each
  browser, initially 100%. On the desktop it tracks and controls the system's
  default output, including changes made outside slopstream. A muted output
  shows zero; moving the slider unmutes it. The slider ranges from 0% to 100%,
  so higher system levels are displayed at 100%. If system volume is unavailable,
  the desktop slider is disabled and displays an error.
  The **playing playlist** line is display-only and shows the playlist whose
  entry is playing, or "no list selected". If the currently playing playlist
  entry is removed or a file outside the playing playlist is opened, playback
  continues but the line shows "no list selected". Changing the showing
  playlist does not change this line.
  **-10s** and **+10s** move the playback position by ten seconds, clamped
  to the start and, when its duration is known, the end. Seeking preserves
  playback or pause; reaching the end while playing finishes the item.
  **restart** returns to the beginning of the current media. **prev** and
  **next** move to the beginning of the previous or next available entry in
  the current playback run, including its shuffled order. They do not wrap
  at either end, even when playlist looping is enabled. These controls
  preserve playing, paused, or stopped state; prev and next require an
  active playlist entry and work even when durations are unknown.
  **loop song**, **loop playlist**, and **random play** are shared on/off
  toggles. Loop song repeats the current media and takes precedence over
  playlist playback. Loop playlist repeats the playlist from the first entry.
  Random play visits each entry once per shuffled cycle, starting with the
  selected entry; with loop playlist on, it starts a new shuffled cycle.
  These modes do not modify playlist files. Removing a playing playlist still
  stops playback after its current item, even if looping is enabled.
  **add to showing playlist** appends
  the current media to the showing playlist, creating an `unnamed` playlist
  when none is selected. **add to A playlist** and **add to B playlist**
  append to their respective slots, creating an `unnamed` playlist in the
  chosen slot if it is empty, without changing the showing playlist.
- **playlist**: the showing playlist name and a scrollable list of its media
  filenames in order. Click the name to edit it in place; Enter or leaving
  the field saves it, and Escape cancels. Select an entry and press **play**,
  or double-click it, to play from that entry through the end of the playlist.
  With nothing selected, **play** starts at the first entry. Either play action
  sets the playing-playlist slot to the showing playlist. Playback stops at
  the end of the list unless looping is enabled, or if a subsequent entry is unavailable or has changed.
  When the duration is unknown, the desktop player or a browser playing the
  media reports its end before the next entry can start.
  Select an entry to remove it from the playlist without deleting the
  media file. Randomize shuffles and saves the showing playlist. Randomize to
  new list leaves the showing playlist unchanged and creates a shuffled
  `unnamed` copy in slot A, moving the previous A to B.
  Shuffles use the operating system's cryptographic random source; a shuffle
  can produce the original order.
- **playlists**: the showing, A and B playlist slots, followed by a scrollable
  list of playlists in the data directory. Click a slot's name to rename it.
  Selecting a list entry only highlights it. Use **set slot showing**, **set
  slot A**, or **set slot B** to assign the highlighted playlist to a slot.
  Setting showing moves the previous showing playlist to A and A to B; selecting
  the same showing playlist does not shift the slots. Slot A or B may contain
  duplicates. Opening a playlist through file browse makes it current.
  **play** starts the highlighted playlist (or the showing one when nothing is
  highlighted) from its first entry and switches to the player.
  **remove playlist** deletes the selected playlist file, or the showing one
  if nothing is selected, without deleting media. All occurrences of the
  removed playlist are cleared from the slots and remaining slots move up.
  Both buttons are disabled when no playlist is selected or showing.
  The **clear slot** buttons empty slots without deleting playlists. The three
  **swap** buttons exchange the specified slots, including an empty slot.
  **append A to showing** appends a copy of every entry in A to the showing
  playlist. It is available whenever A is populated; if showing is empty it
  creates an `unnamed` playlist. The selected tab does not change, and the
  playlist tab reflects the updated contents.
  Changing or clearing the showing slot does not stop playback or change the
  playing-playlist slot. Explicitly playing a different playlist starts that
  playlist. The showing values in this tab and the playlist tab stay synchronized.
- **file browse**: a scrollable file and directory picker. Home lists media
  directories, the application's working directory, and the user's home
  directory. Select an entry, then use **select** to enter a directory,
  **open media** to play a media file, or **open playlist** to select a
  `.playlist.json` file. Double-clicking an entry performs the same action.
  **add to showing playlist**, **add to A playlist**, and **add to B playlist**
  add a selected media file or directory contents to that slot. If the slot is
  empty, an `unnamed` playlist is created. With no selection, they add the open
  directory. **recursive** also includes media in subdirectories. These actions
  are unavailable at home, for a selected playlist, and for `..`.
  `..` enters the parent only when that parent is inside a media directory;
  **home** returns to the initial list.
  Each interface keeps its own browse location when switching tabs.
  The search line below the browse buttons searches the current list, or all
  descendants of the current location with **search recursive**. **next** and
  **prev** move through results; **wrap** continues at the opposite end. A
  recursive search never leaves its starting root; at **home**, a selected
  directory is the search root, otherwise every home directory is searched and
  each file is reported once. Search results are selected
  in place, navigating to their containing directory when needed.
  The playlist and playlists tabs provide the same local search, next, prev,
  and wrap controls for their visible lists, without recursive search.
- **record**: select **input** or **monitor** as the shared recording source,
  then record, pause, resume, or stop. Stopping encodes the completed recording
  as `recording_N.mp3` in `./media/recordings/` using MP3 V0 VBR. The lowest unused integer is
  selected and reserved under an interprocess lock; temporary capture files are
  not shown in the file browser. **done recording** opens the completed file
  in the player tab.
- **xplayer**: select external player 1 or 2. No player is selected by default,
  and availability remains unknown until external-player checks are run.
  All external-player clicks hold the left button for at least 10 ms without
  moving the pointer. Linux clicks use X-server timestamps, translated window
  and root coordinates, and current modifier/button state, with server
  synchronization before the hold and after release. Windows clicks use client
  coordinates and current modifier/button state; Windows assigns message timestamps.
  XPlayer 1 first uses its normal-window recognizer, then falls back to a
  search-overlay recognizer that checks the bright search field and dimmed
  player controls. Its tracked state is `unknown`, `base`, `search_overlay`,
  `album`, `single`, `compilation`, `ep`, or `public_playlist`. Album, single,
  compilation, EP, and Public Playlist panels are outlined in violet in the feedback image.
  Operations on any panel use the bright header back button until the normal
  base panel returns.
  The recognized state appears below the feedback image. The record button
  after stop pauses the track, checks whether elapsed time is already `0:00`,
  and rewinds only when needed. It presses Previous, waits three
  seconds, then refreshes feedback and captures a new image for elapsed-time
  OCR. Playback started by Previous is paused before the position check.
  If the timestamp remains nonzero after Previous, it recovers from the
  external player's paused-position error by pressing Play, verifying playback,
  pausing and verifying the paused state, and pressing Previous again.
  Recovery is bounded and recording proceeds only after a fresh capture
  confirms the timestamp has reached `0:00`.
  An unreadable elapsed time is retried without rewinding; recording does not
  start unless the track is confirmed paused at `0:00`. It then selects monitor
  recording when available, starts playback if it is paused, waits for the
  elapsed time to cycle back to `0:00`, ensures playback is paused, and then
  stops recording.
  Playback is also paused if the recording cycle is interrupted.
  During playback, elapsed time is OCR-read from the footer's time label,
  excluding the adjacent progress bar and transport controls, every 100 ms
  plus the OCR execution time; zero is accepted only after a positive elapsed
  time was observed.
  Completed xplayer recordings show their full path and waveforms of their first
  and last five seconds. Switching away from xplayer in any interface or
  attempting another xplayer recording clears these displays in every interface.
  **trim play** plays both displayed sections through the shared player, including
  any overlap twice. Red lines mark leading or trailing silence of at least
  10 ms below -40 dBFS, capped at the displayed duration. **left trim 1** and
  **right trim 1** remove that edge silence by replacing the recording under
  the same name; neither can remove the entire file. The waveforms and markers
  are recalculated after trimming. **left trim 2** searches past the leading
  silence and audio for the next silence longer than 10 ms, marking its end
  with a red line and removing everything before it. **right trim 2** mirrors
  this from the end, marking the beginning of that silence and removing
  everything after it. Both searches are limited to the displayed five seconds,
  including clipping a silence's far boundary to the display edge. Trim 2
  buttons are disabled when no qualifying silence is found or the trim would
  remove the entire recording. All trim actions replace the file under the
  same name and rebuild the waveforms and both sets of markers.
  A submitted search waits for the overlay, OCRs the right-side result labels
  from top to bottom, and selects the first result labeled `Track`. If XPlayer
  1 is playing, Slopstream pauses it before typing. When the
  resulting album, single, compilation, or EP pane is verified by its matching
  marker, the interface search line is cleared. If no track is listed,
  Slopstream closes the overlay and clears the interface search line.
  Before an operation, Slopstream checks that state and dismisses the search
  overlay before running the requested operation in the base state. While an
  operation temporarily moves focus, the interface shows a rotating pointer
  beside its normal spinner, then restores focus and pointer position. Both
  desktop and web interfaces use these checks.
  Once selected, the external window preview and play/pause state refresh about
  once per second. If the window closes, the player is unselected and shown as
  unavailable. XPlayer 1 window locations are tracked using these local names:
  **header** is above the top dark separator; **footer** is below the lower
  dark separator; **library** is left of the first vertical separator;
  **main** is between that separator and the right separator; and
  **now_playing** is to the right of the second separator. The **search**
  section is the header control identified by its magnifying-glass icon and
  text-entry area. These boundaries are stored as relative
  `(left, top, right, bottom)` boxes, with `right` and `bottom` exclusive.
  Missing sections, such as now-playing when nothing is loaded, are omitted.
  Below the transport controls, the **search** field is enabled when the
  selected player has a detected search box. Press Enter to replace the
  external player's existing search text; the external player does not receive
  Enter and does not submit the search. On Electron/Chromium players, focus is
  transferred to the player only for the typing operation and then restored
  immediately. The mouse pointer is never moved.

### Playlist files

Playlists are stored in `./data/` by default, but an existing playlist can be
opened and edited wherever it has been moved. The playlist list discovers
files in `./data/`; slot selections last only for the current application run.
All playlist filenames end in `.playlist.json`: user-created playlists use
`u.` and internal playlists use `i.` as a prefix.

A generated filename contains the playlist name with each character that is
not a letter or number replaced by `_`, followed by `.` and a collision
number starting at `0`. For example, `My First Playlist` becomes
`u.My_First_Playlist.0.playlist.json`; if that exists, the next number is used.
Renaming updates the name and generates a new filename in the same directory,
preserving an `i.` prefix for internal playlists and otherwise using `u.`.
Another running instance that has the old path selected must reopen the renamed
file; its refresh reports an error rather than following the renamed path.

Each UTF-8 JSON playlist is an object containing a `name` and an ordered
`files` array of media paths, for example:

```json
{
  "name": "My First Playlist",
  "files": ["/music/first.mp3", "/music/second.mp4"]
}
```

Object key order is not significant. Files are appended in the order added;
other object fields are preserved. Playlist reads and updates use a per-file
advisory sidecar lock (`<playlist filename>.lock`) and atomic replacement;
all playlist access takes the directory's `playlists.lock` before opening a
per-file lock. Deletion and renaming remove obsolete per-file locks after
closing them, while still holding the directory lock. The shared `playlists.lock`
remains in place. Other programs accessing playlists must use the same locking
order.

The web services listen on all network interfaces. Authentication enforcement
is off by default. Anyone authorized to access the web interface can browse
directories readable by the slopstream process and open media files, including
files outside the media directories. HTTP provides no confidentiality or
protection against modification even when authentication is enabled. Use
`--no-http`, `--no-http --no-https`, or network access controls as appropriate.

The image fills the space left in the panel, shrinking with the window and
never growing past its own size. The application status line shows which
interfaces are open, application-wide messages (such as no media found), the
reason when slopstream exits, and a browser's own news (disconnected, closed,
copy failed). A green three-arrow spinner beside the application name appears
while playlist durations or the active tab's search are being calculated.
Both interfaces use dark mode: blue text on a black background, with the
shared colors in `COLORS` in `src/slopstream_common.py`.

- The desktop **web address** uses one of this computer's external IP addresses
  (IPv4 if there is one, otherwise IPv6); the web interface uses the address
  and protocol used to open it. Clicking it opens a new web interface in a
  browser tab; existing ones stay as they are. When web services are disabled,
  no address is shown.
- **copy** puts the web address on every clipboard. The desktop fills all
  three X11 selections (CLIPBOARD, PRIMARY, SECONDARY), or the one system
  clipboard elsewhere. A browser fills what a web page may reach: its
  clipboard, plus the PRIMARY selection on Linux. Pages served over plain
  http to another machine use the older copy command, since browsers keep
  the newer clipboard API to https and localhost.
- **quit** closes only that interface: the desktop window (browsers stay
  connected) or that one browser (other browsers and the desktop stay). The
  interface-loss rules above still apply. The browser tab or window closes
  when the browser permits `window.close()`; otherwise the closed message
  remains and the page can be reloaded to reconnect.
- **quit all** closes every interface and exits cleanly, and web browsers
  likewise attempt to close their tabs or windows.

## Web API

- `GET /api/status` - current status as JSON
- `GET /api/events` - status changes as Server-Sent Events; an `event: close`
  message means slopstream is exiting and the browser should not reconnect
- `POST /api/play`, `POST /api/pause`, `POST /api/back_10_seconds`,
  `POST /api/forward_10_seconds`, `POST /api/stop`, `POST /api/restart`,
  `POST /api/prev`, `POST /api/next`
- `POST /api/seek_media`, `POST /api/seek_playlist` - seek to
  `position_seconds` using the current `media_id`; playlist seeks also require
  `playback_request_id`. Stale requests and unavailable playlist durations
  are rejected by the control layer.
- `POST /api/loop_song`, `POST /api/loop_playlist`, `POST /api/random_play`
  toggle the shared playback modes
- `POST /api/select_record_input`, `POST /api/select_record_monitor` select
  the shared recording source
- `POST /api/record`, `POST /api/pause_recording`, `POST /api/stop_recording`
  control recording
- `POST /api/done_recording` opens a successfully completed recording in the
  player
- `POST /api/clear_xplayer_recording` clears the shared xplayer recorded path
  and waveforms, including any pending result
- `POST /api/xplayer_trim_play`, `POST /api/xplayer_left_trim_1`,
  `POST /api/xplayer_left_trim_2`, `POST /api/xplayer_right_trim_2`, and
  `POST /api/xplayer_right_trim_1` preview or trim the xplayer recording
- `POST /api/quit_all` - close every interface and exit
- `GET /api/browse` - browse home; `?path=<absolute directory>` lists a directory
- `GET /api/browse_search` - search browse entries with `path`, `terms`, and
  boolean `recursive` query parameters; the omitted path searches home
- `POST /api/open_media`, `POST /api/open_playlist` - select a file using a
  JSON body containing an absolute `path`
- `POST /api/create_playlist` - create from JSON `{"location": "...", "selected": "..."}`
  (either value may be `null`). Responds after creation, or times out after
  30 seconds; a timed-out creation may still complete.
- `POST /api/rename_playlist` - rename a playlist currently in a slot using
  JSON `{"path": "...", "name": "..."}`
- `POST /api/play_playlist`, `POST /api/remove_playlist` - queue playback or
  deletion of an available playlist using JSON `{"path": "..."}`
- `POST /api/set_playlist_slot` - assign an available playlist to a slot using
  JSON `{"slot": "current", "path": "..."}`; slot may also be `a` or `b`
- `POST /api/play_playlist_entry`, `POST /api/remove_playlist_entry`,
  `POST /api/randomize_playlist`, `POST /api/randomize_playlist_new` - act
  on the showing playlist, supplying its path and status revision; the entry
  actions also require an index. Stale revisions are rejected.
- `POST /api/add_to_playlist`, `POST /api/add_to_playlist_a`,
  `POST /api/add_to_playlist_b` - add the current media to the chosen slot
- `POST /api/add_from_browse` - add a selected browse source to a slot using
  JSON `{"location": "...", "selected": "...", "recursive": false,
  "target": "current"}`; target may also be `a` or `b`
- `POST /api/clear_current_playlist_slot`, `POST /api/clear_a_playlist_slot`,
  `POST /api/clear_b_playlist_slot` - empty a playlist slot without deleting
  the playlist
- `POST /api/swap_current_and_a`, `POST /api/swap_current_and_b`,
  `POST /api/swap_a_and_b` - exchange two playlist slots
- `POST /api/append_a_to_showing` - append the contents of playlist slot A
  to the showing playlist
- `POST /api/refresh_playlists` - refresh the available playlist names
- `GET /slopstream.jpeg` - the application image
- `GET /media/<media id>/<file name>` - the current media file (byte ranges supported)

## Design

The main threads are `DesktopUI` (main thread), one `WebUI` per enabled
protocol, `DNSService`, `ControlCenter`
(command and control) and `MediaPlayer`. Commands flow
UI -> `ControlCenter` -> `MediaPlayer` -> media type backend (`AudioBackend`,
`VideoBackend`), all implementing `MediaPlayerInterface`. Status flows back up
the same chain to every interface. The backend owns the playback clock; the
desktop `ffplay` process and the browsers follow it.

### Source layout

`./slopstream.py` is a small launcher that runs `src/slopstream.py`, the main
application. The source is in `src/`, one module per thread or job:

| Module | Contents |
| --- | --- |
| `slopstream.py` | main application: command line, startup and shutdown |
| `slopstream_version.py` | `__version__`, the single version source |
| `slopstream_common.py` | shared names, constants, `PlayerStatus`, application image lookup |
| `slopstream_browse.py` | filesystem listings and file-type classification |
| `slopstream_config.py` | data directory, locked configuration creation and loading |
| `slopstream.jpeg` | the application image, shown by every interface |
| `slopstream_media.py` | media directories and media file discovery |
| `slopstream_backend.py` | `MediaPlayerInterface` and the media type backends |
| `slopstream_player.py` | `MediaPlayer` thread |
| `slopstream_playlist.py` | locked playlist creation, reading and updates |
| `slopstream_control.py` | `ControlCenter` thread |
| `slopstream_desktop.py` | `DesktopUI` (Tk, main thread) |
| `slopstream_dns.py` | non-recursive DNS responder and service thread |
| `slopstream_volume.py` | desktop system-volume control, selects the module for the running OS |
| `slopstream_volume_linux.py` | PulseAudio (`pactl`) volume control |
| `slopstream_volume_windows.py` | Core Audio (`pycaw`) volume control |
| `slopstream_tls.py` | one self-signed multi-address certificate and HTTPS context |
| `slopstream_web.py` | HTTP and HTTPS servers, event streams, media, web address |
| `slopstream_web_page.py` | the web page (HTML, CSS, JavaScript) |
| `utils_os.py` | OS detection, selects the platform helper module below |
| `utils_linux.py` | Linux file locks, process pause, Tk wake pipe |
| `utils_windows.py` | Windows file locks, Tk wake socket |

### Object interfaces

**`PlayerStatus`** (`slopstream_common`) is the immutable snapshot that travels
up the chain. Its fields are `state` (`no media`, `stopped`, `playing`,
`paused`), `media_name`, `media_path`, `media_id`, `playback_request_id`
(used to identify playlist playback requests), `message`,
`position_seconds`, `position_monotonic_seconds`, `duration_seconds`,
`web_url`, `app_status` (the application status line), `playlist_path`,
`playlist_name`, `playlist_files` (ordered full paths), `playlist_revision`
(an opaque snapshot identifier), `playlist_playback_detached`,
`playlist_timeline_visible`, `playlist_position_base_seconds`,
`playlist_duration_seconds`, `loop_song`,
`loop_playlist`, `random_play`, `playlist_a`,
`playlist_b` (each a `(path, name)` pair or `None`) and `playlists`. `message`
belongs to the player; the control center stamps the application and playlist fields.
`to_dict()` returns everything an interface renders, including the tabs and
their messages, so every interface shows the same thing; the web interface
sends it as JSON. It includes `playlist_position_seconds`, or `null` when the
elapsed playlist position cannot be determined.

**`MediaPlayerInterface`** (`slopstream_backend`) is the player interface
shared by the generic player and every media type backend:

| Method | Action |
| --- | --- |
| `open(path)` | open a media file, stopped at its start |
| `play()` | play from the current position |
| `pause()` | pause while playing; otherwise no change |
| `stop()` | stop and rewind to the start |
| `seek_relative_seconds(offset_seconds)` | move the current position, clamped to known bounds |
| `record(output_path)` | record; not supported yet (`UnsupportedActionError`) |
| `set_desktop_output(enabled)` | play on the desktop speakers and screen or not |
| `close()` | release every resource held |

**`MediaBackend`** (`slopstream_backend`) implements `MediaPlayerInterface` for
one media type and runs only on the player thread. `AudioBackend` and
`VideoBackend` customize it with `player_arguments(path)`. It reports status
and posts work to the player thread through `BackendEvents` (`report(...)`,
`post(function)`), and tells the player when media ends through
`seconds_until_end()` and `reached_end()`.

**`MediaPlayer(on_status, width_pixels, height_pixels, backend_factory)`**
(`slopstream_player`) implements `MediaPlayerInterface` on its own thread. Its
methods only queue commands, so any thread may call them; it picks the backend
for each media file and calls `on_status(PlayerStatus)` for every change. It
also has `start()`, `shutdown()` and `status()`.

**`ControlCenter(player_factory, web_enabled, no_interface_timeout_seconds, playlist_store)`**
(`slopstream_control`) is the command and control thread. Its methods only
queue work, so every interface thread may call them.

| Group | Methods |
| --- | --- |
| player actions | `play()`, `pause()`, `back_10_seconds()`, `forward_10_seconds()`, `stop()`, `open_media(path)`, `open_and_play(path)`, `media_finished(media_id)`, `perform(action)` (controls and toggles by name) |
| playlist actions | `open_playlist(path)`, `play_playlist(path)`, `remove_playlist(path)`, `create_playlist(source, on_complete=None)`, `rename_playlist(path, name)`, `add_to_playlist()`, `add_to_playlist_a()`, `add_to_playlist_b()`, `clear_current_playlist_slot()`, `clear_a_playlist_slot()`, `clear_b_playlist_slot()`, `swap_current_and_a()`, `swap_current_and_b()`, `swap_a_and_b()`, `play_playlist_entry(path, revision, index)`, `remove_playlist_entry(path, revision, index)`, `randomize_playlist(path, revision, new_list)`, `refresh_playlists()` |
| interface actions | `quit_all(source)`, `request_exit(reason)` |
| interface presence | `desktop_opened()`, `desktop_closed()`, `web_client_connected()`, `web_client_disconnected()` |
| status up | `status()`, `add_listener(listener)`, `remove_listener(listener)`, `report(message)`, `set_web_url(url)` |
| lifecycle | `start()`, `shutdown()`, `wait_for_exit()`, `exit_requested()`, `add_exit_listener(listener)` |

`report(message)` puts a message on the application status line of every
interface. Status listeners and exit listeners are called on the control
thread and must not block.
The optional `create_playlist` completion callback also runs on the control
thread and receives an empty string on success or an error message on failure.

**`DesktopUI(control, width_pixels, height_pixels)`** (`slopstream_desktop`)
must be created and run on the main thread. `run()` shows the window until it
closes (quit, window close, or exit); `request_quit()` closes it from any
thread.

**`WebUI(control, port, *, data_dir=DATA_DIR, http_enabled=False, https_enabled=True)`**
(`slopstream_web`) serves the web interface on all network interfaces. HTTPS
uses the identity stored in `data_dir`; HTTP uses the next port. `start()`
begins serving and `shutdown()` closes every browser event stream and stops.
`urls` lists enabled addresses; `url` and `port` refer to HTTPS when enabled,
otherwise HTTP. The desktop uses `url`, while browsers use their own origin.

## Version and packaging

The version (initially `1.0.0.0`) has a single source: `__version__` in
`src/slopstream_version.py`. `pyproject.toml` reads it at build time. The
package installs the application image in `<prefix>/share/slopstream/`.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip wheel --no-deps -w dist .     # builds slopstream-<version>-py3-none-any.whl
pip install .                     # installs the `slopstream` command
slopstream --version
```

## Tests

```bash
timeout 120 python3 -m unittest discover -s tests -v
```

On Windows:

```
.venv\Scripts\python.exe -m unittest discover -s tests -v
```

On Windows the desktop tests run without `DISPLAY`. The Linux `pactl` volume
tests skip themselves, as do the symlink tests unless symlink creation is
allowed (Developer Mode).
