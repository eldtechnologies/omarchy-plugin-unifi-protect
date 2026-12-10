# Changelog

All notable changes to this plugin. The version is set in `manifest.json`;
`eld-unifi-protect --version` reads it from there.

## 0.7.4 — 2026-12-10

Faster, lighter on the desktop, and the same guarantees as 0.7.3. A review
of the performance work found places where it had loosened them; those are
put back here. The helper's fixes have unit tests; the panel's and the
wall's were checked by running them headless against a stand-in helper.

### Changed

- **The helper starts in about half the time.** `bin/eld-unifi-protect` is
  now a small launcher run as `python3 -IS`; the code is in
  `bin/eld_unifi_protect_core.py` beside it, compiled once by the
  installer, and the parts of the standard library only some commands need
  are loaded by those commands.
- **Fewer connections to the console.** A request that only reads reuses
  a connection to the same console that has been idle for under 25
  seconds (a sign-in or a change always gets its own), and the TLS
  settings are made once per process for each kind of connection. The
  certificate's fingerprint is still checked on every new connection.
- **Lighter on the shell.** The panel keeps camera tiles in place across
  refreshes instead of rebuilding them, draws only the alerts in view,
  decodes pictures only for tiles that show, and runs nothing for the grid
  while it is not showing. The wall and timeline pause their clocks and
  hidden streams while the session is locked or a camera is enlarged, and
  redraw the timeline only when something moved a pixel.
- **The wall asks for its cameras' addresses together:** one helper run
  per console and quality, not one per tile, looking up only that
  console's key. Each camera's answer comes as soon as its console gives
  it, so a console slow to answer holds back only its own cameras, and a
  run ends itself within 25 seconds.
- The alert listener is restarted with a growing wait when it ends,
  instead of every five seconds.

### Security

- **A second try is given what is left of the request's time**, not the
  whole again: a console that fails a reused connection late can no longer
  stretch a request past its time (90 seconds for the camera API). With
  under two seconds left there is no second try.
- **The wall connects straight away only to addresses the helper vouches
  for:** each answer says whether its address is on the relay the helper
  found running as the last thing before answering, and when it looked;
  the window's half minute of trust counts from then. One that is not is
  asked about again, never connected to on trust.
- **The timeline's helper always ends when told to stop.** Its way out
  no longer takes a lock that the work it interrupted may be holding.
- **The panel reads camera state only by way of the state file,** with
  its size limit, not from what the helper prints.
- **An older config never replaces a newer one** in the timeline's helper,
  so a login just removed is not used again.
- **A camera picture padded with zeros is checked at C speed**: at most
  64 KiB of zero padding is allowed after the picture's end.
- **"Watch live" from a notification** waits at most ten seconds for the
  shell to take it.
- A console removed from the setup takes its alerts and pictures along
  within seconds, not at the next event.
- The wall's enlarged camera starts again after flipping to another camera
  while an answer was on its way, and tiles keep retrying when the helper
  cannot be started (as while the plugin is being updated), as does the
  alert listener.

## 0.7.3 — 2026-12-06

A security review of the whole plugin, after the marketplace's review of
0.7.2, and a second review of these changes themselves. Everything here
came out of the two.

### Security

- **The timeline's queue is itself bounded.** 0.7.2 counted requests
  beside a queue that had no limit, and a clip dropped as superseded gave
  its place back while still sitting in that queue. Each console now has
  its own workers and its own queue for each kind of request, and that
  queue is the thing counted: a request is refused when it is full, and a
  superseded clip is taken out of it.
- **A clip nobody will watch is stopped, also once its export has begun**
  (from the moment the request is sent), when its camera's playhead has
  gone to another stretch. A clip to play gets time in step with its
  length: five times it, two minutes at least and a quarter of an hour at
  most, where it had the quarter of an hour whatever it was. (A save
  keeps six times its length, between a quarter of an hour and an hour.)
  That time is for the whole of it: a sign-in on the way and a second
  try are given what is left, not the whole again, and a sign-in is not
  begun with under twenty seconds left.
  A save can be cancelled from the timeline (click "Saving…"), and one
  console's save no longer waits for another's.
- **One slow console no longer holds up the others:** timeline requests,
  snapshot rounds and the wall's start-up each run console by console,
  and a console's cameras are only begun within a time. The timeline
  asks for its lanes per console and not again while the last answer is
  awaited, and the lanes are answered within a time whatever the console
  does. A request the helper has not answered in its time is given up on
  and cancelled there: taken out of its queue, or stopped in its work
  (waiting for a clip's or a save's lock, connecting, or reading from
  the console; a sign-in under way is let finish first, a minute at the
  most, and a clip that has its file by then is kept).
  Clips being fetched have a budget per console within the whole, so one
  console sending much and slowly uses up its own part only.
- **Pictures cannot be made to cost gigabytes.** A narrow picture (say
  32 x 4000) passed the size check and was then scaled up to the tile's
  width in the shell, keeping its shape: hundreds of megabytes from a few
  hundred bytes. Pictures narrower than 1:5, or under 64 pixels a side,
  are refused, and so is every kind of JPEG but the sequential ones
  cameras send, with all components in one scan (other kinds make the
  decoder hold the whole picture whatever size it is shown at). The panel, wall and timeline
  decode every picture within a fixed box and never enlarge it, and the
  camera grid's tiles hold no picture while scrolled out of view.
- **A clip must have the shape of a movie, and is played only as one.**
  A file that only began like an MP4 was accepted, and mpv, deciding for
  itself what a file is, would open such a file as an archive and play
  what a playlist inside it named. A clip is now kept only if it is MP4
  boxes from end to end with a movie box among them; mpv is told to read
  clips with FFmpeg's demuxers only; and a clip written where other
  players may open it (a save, or `-o`) must first open as a movie with a
  video stream in FFmpeg (`ffprobe`, which saving now needs).
- **Every place a file is written at your request follows the rules for
  saved clips:** `clip -o` and `snapshot -o` go to a folder of your own
  that nobody else can write in, and that folder has to exist. Nothing is
  made or looked up on the way to a folder before the folder above has
  been checked; a link there is followed only if it is yours or root's,
  and the path told is the real one. (`-o` into `/tmp` or another shared
  folder is now refused.) A saved clip does not replace a file that is
  there, also when another window saved the same moment meanwhile (the
  file is given its name only if nothing has it; on a drive without hard
  links, such as FAT, the name is looked for first and then taken).
- **A camera named on a command line** must be a configured console's id
  and what a camera id can be before it reaches a request or a file name
  (`snapshot "nvr_../x"` wrote outside the snapshots folder).
- **The runtime directory keeps room for the rest of the session.**
  Pictures and clips are written there only while an eighth of it stays
  free (at least 64 MB, at most 512 MB), asked of the filesystem at each
  write, so it holds across helper processes and for files still
  arriving. Room for a panel clip is made before it is fetched; one clip
  is at most 300 MB; timeline stills have a budget together. `doctor`
  says when there is no room.
- **A sign-in that gave no session is held back,** whatever the reason,
  for every helper: a wrong password or a two-factor account until you
  sign in again, any other answer for ten minutes, a console that did not
  answer for one. Before, only a wrong password and rate limiting were
  remembered, and an open timeline sent the password again each minute.
  The failure is kept by the process and, if the runtime directory is
  full, on disk instead.
- **The panel reads no file whole,** nor does the helper its own JSON
  files. The helper's state files are read by the panel only up to a
  limit (their size is asked first), within five seconds; what a command
  prints for the panel has an end (4 MiB), and so has each answer to the
  timeline (2 MiB).
- **Every tool the helper runs for its result** (ImageMagick, ffmpeg,
  ffprobe, secret-tool, hyprctl) runs within a time that also covers what
  it starts, with a cap on output kept. A request's budget of 90 seconds
  now holds across its retries, connecting included, where a second try
  could run it to 130.
- **Live view stops when the session locks,** in the panel, the wall and
  the timeline, within a few seconds (Hyprland is asked every three).
  The pop-out players are mpv windows of their own and are not stopped.
- **A player is not left knocking on a relay that is gone,** whose port
  another user could then listen on: the pop-out player is ended within
  a few seconds of its relay stopping, and the wall and timeline connect
  to an address only within half a minute of the helper having seen to
  the relay behind it (by the helper's own time, also for the addresses
  a window opens with); later than that (after a failure, after the
  session was locked, for a tile made later) they ask the helper first.
- **New consoles get an id that says nothing** (ids are in command
  lines), and the panel's setup sends the console's address and
  certificate fingerprint on stdin. The buttons of at most eight
  notifications are listened for at once; further ones are shown without
  the button.
- `SECURITY.md` now names every place a console's media is decoded inside
  the shell process: the live view, the recordings view, pictures, and
  the alert picture in Omarchy's own notification.

### Changed

- A videos folder, or a `UniFi Protect` folder in it, that is your own
  link is followed, and the real folder is what you are told. (0.7.1
  refused a `UniFi Protect` that was a link.)
- Saving a clip and `clip -o` need `ffprobe` (part of ffmpeg).

## 0.7.2 — 2026-12-05

### Security

- **Saved clips, the place you are told:** the message after a save names
  a path, and that path must keep meaning the file that was written. Every
  folder on the way to the clips folder is now checked, from the root
  down, and opened without following links: each must be yours or root's,
  and not one where a group or anybody could rename what is in it. The
  path shown is the real one, also when your videos folder is a link.
- **Timeline requests waiting are bounded:** with a console slow to
  export, moving about the timeline no longer piles up requests without
  end. Clips the playhead has moved past are dropped from the queue at
  once, the helper holds a limited number of requests of each kind and
  answers one too many straight away, and the window keeps a limited
  number unanswered.
- **Demo mode's picture and clip commands have a time limit,** and only
  the first kilobytes of what they say on failure are kept, so a stalled
  one cannot hold up saving.

## 0.7.1 — 2026-12-04

### Fixed

- **Clear in the alert log did nothing when the session's runtime
  directory was full** (something else had filled `/run/user/…`, which
  is memory every program in the session shares). Clear now removes the
  cleared alerts' snapshots first to make room, and if it still cannot
  be done the alert log says why instead of staying silent. Any command
  that runs out of room there now says so in one line.

### Security

- **Saved clips, a private folder:** the `UniFi Protect` folder in your
  videos folder must now be writable by you alone. One a group may
  write in is refused, as one open to everyone already was, and so is
  a videos folder where a group could rename it away. If a save is
  refused, `chmod go-w` on the folder puts it right.
- **Saved clips, the file that was received:** the folder is opened
  once and everything is written through that open folder, not by its
  name, so it cannot be swapped for another between the check and the
  writing. The finished file is given its name through its open
  descriptor, and the name is then checked to be that very file; where
  a filesystem has no hard links it is renamed, with the same check
  before and after. Timeline and recordings clips are written the same
  way.

## 0.7.0 — 2026-12-02

### Added

- **Save a clip from the timeline:** `S` saves a stretch of the enlarged
  (or selected) camera's recording as an MP4 in `UniFi Protect` inside
  your videos folder. Dragging along the timeline, or `I` and `O`, marks
  its start and end, up to ten minutes, and a Save clip button appears;
  without marks it is the half minute around the playhead.

### Changed

- **Timeline playback no longer blinks between minutes:** the next
  minute's clip is loaded ahead and takes over without a gap, also right
  behind "now".
- **An enlarged timeline camera starts at once:** it shows the
  low-quality clip first and changes to the full-quality one when that
  arrives, instead of waiting seconds for a minute of 4K.

- **Omarchy 4.5 and later (Qt 6.12):** the shell's colours and sizes are
  named through `Commons`, since Qt 6.12 has a `Color` type of its own
  that shadows the shell's. On a vertical bar the widget shows only its
  icon when not set up.

### Security

From a security review of the whole plugin before this release.

- **Stream relay:** a console could hide a redirect inside a response
  that the relay and the video player read differently, and so send the
  player out of the encrypted tunnel to an address of its choosing.
  Responses with header names that are not plain words are now refused,
  and URLs are looked for the way the player reads them.
- **Pictures:** a console could send a small JPEG declaring an enormous
  picture (a quarter of a gigabyte once decoded, per tile) and exhaust
  the desktop shell's memory. Snapshots, thumbnails and stills above
  8192 pixels a side or 40 megapixels are refused.
- **Camera settings:** a console could disarm, unhide or unfavourite
  another console's camera by claiming its MAC address. The settings now
  stay with the camera that had them, and the panel says when two
  consoles report the same camera.
- **Alerts:** a console answering snapshots slowly could delay other
  consoles' notifications by minutes, and a flood of events from one
  could make the listener drop another's. A notification now waits four
  seconds for its picture at most, and each console has its own share of
  threads and of remembered events.
- **Timeline memory:** clips being fetched share a budget (300 MB) and
  each is limited to 200 MB, so a console sending endless video cannot
  fill the runtime directory, which the whole desktop session uses.
- **Saved clips:** the folder must be your own and not a link, and not
  open for everyone to write in or rename away; files are created
  anew, never through a link; a save cut off by closing the
  window no longer leaves its half-written file behind.
- **Smaller limits:** one time budget per API request across its
  retries, smaller caps on JSON answers, a length limit on stream URLs,
  a cap on relay connections waiting to be checked, and a timeline left
  open no longer keeps using a console's login after the console is
  removed.

## 0.6.1 — 2026-11-18

### Security

- **The panel's text fields no longer read your clipboard unasked.** With
  Qt before 6.12.1, every writable text field reads the whole clipboard
  each time it changes, so a very large or stalled selection in another
  app could freeze the shell. The setup and sign-in fields are now
  writable only while their form is on screen and they have the keyboard
  or the pointer. Reported in the marketplace review. (#41)

## 0.6.0 — 2026-11-18

### Added

- **Timeline:** the camera grid above a timeline of the last 24 hours, in
  a window of its own (**Timeline** in the panel, `T`, or
  `eld-unifi-protect timeline`). Drag the timeline and every camera shown
  goes to that moment: still frames while dragging, then the recordings
  from there, in step. Each camera's lane shows where footage exists,
  where there is none, and what was detected; `,` and `.` jump between
  detections, `+`/`-` zoom between 1, 6 and 24 hours and the wheel down
  to minutes.
  `T` in a camera's recordings opens it at that moment. It needs the
  recordings sign-in; the wall is unchanged and needs none.

### Changed

- **Panel header:** **Add console** is behind a settings cog, and
  **Protect** is a link marked as opening the browser rather than a
  button.

## 0.5.0 — 2026-11-04

### Added

- **Camera wall layouts:** `auto`, a single `row` or `column`, fixed grids
  (`3x3`, `2x4`, `1x1`, ... up to 6x6) and `1+5` / `1+7` with one large
  camera. Pick one with the `wallLayout` setting or `eld-unifi-protect wall
  --layout`; on the wall, `G` cycles the presets. Grids and `1+N` page
  through extra cameras (`PgDn`/`PgUp`), streaming only the page shown.
  (#36)

### Changed

- **The `auto` wall layout suits portrait monitors:** it uses fewer
  columns there (one for up to six cameras on 9:16). Landscape screens get
  the same grids as before. (#36)
- **With a camera enlarged on the wall,** `1`–`9` still pick cameras in
  order; in the grid they now pick the tiles on the page shown. (#36)

### Security

- **Console connections require TLS 1.2 or newer themselves,** rather
  than relying on Python's defaults. No change in behaviour: Python 3.10
  and later already refused older versions. (#37)

## 0.4.2 — 2026-10-13

Security-focused hardening release (#30, #31).

### Security

- **Private details stay out of command lines,** which every local user can
  read. Notifications no longer run `notify-send` with the camera, console
  and time for as long as they are shown; the helper sends them to the
  notification service over D-Bus itself, and accepts "Watch live" only
  from that service. mpv gets its title and video on stdin; the panel
  passes event times in the environment and the console name typed at
  setup on stdin. What command lines still carry are ids (a console's short
  id, made from its name, and Protect's camera ids) and, during setup, a
  console's address.
- **Stream relay.** Players' URLs no longer contain the camera's Protect
  stream alias, only a random route id the relay maps back privately, and
  the relay serves only your own user, so a URL seen elsewhere (in the
  system journal, say) is useless to anyone else. It never lets a console
  redirect a player out of the encrypted tunnel (it passes only
  well-formed, non-redirect responses naming itself), holds no API keys,
  picks up removed consoles and new certificates within seconds, gets a
  fresh token every start, never exits right after a URL is handed out,
  and limits connections that have not shown the token.
- **Consoles are untrusted:** responses, event-stream messages, snapshots,
  thumbnails and event lists are size- and time-limited; times, shapes and
  addresses are checked; text is shown as plain text (a camera name written
  as HTML could make the wall load an image from anywhere) and stripped of
  terminal escape sequences. Snapshots and thumbnails share memory
  budgets. A console can no longer pose as, hide or change the settings of
  another console's camera (when two consoles report one camera online,
  both are shown, the settings saved for that camera no longer apply to
  either until you set them again, and `cameras` warns), and
  a console's alerts can no longer be dated so they are never cleared; a
  flood of alerts is capped at ten new ones per camera per minute.
- **Setup:** a changed console certificate must be confirmed explicitly and
  the API key typed again (`trust-cert` is for a fingerprint checked on the
  console itself, and `--pin` replaces `--yes`); addresses are checked
  before they reach a command line or DNS, so a pasted key goes nowhere.
- **Recordings sign-in:** a rejected password is never retried, even after
  a reboot, until you sign in again (UniFi OS locks accounts after
  repeated failures); a new login is tried in memory and kept, as one
  step, only once it works; `logout`, `remove`, a new login and
  `uninstall.sh --purge` sign the old session out on the console, and say
  so when the console does not confirm it.
- **Files and processes:** files are created with their final permissions
  (cameras.json is now 0600; `clip -o` writes 0600 and never through a
  link); shared files are changed under a lock across processes; the wall
  toggle only ever signals the wall it started; demo mode no longer touches
  your settings or alert log; `uninstall.sh` takes the plugin out of the
  shell first, stops what it started (new `stop` command), lists the
  streams it switched on in Protect (new `enabled-streams`), and reports
  keyring entries a locked keyring kept.
- **CI** actions are pinned to commits and kept current by Dependabot.

### Fixed

- The camera wall recovers when its streams drop: a retry with the same URL
  used to freeze on the last frame instead of reconnecting, and after
  repeated failures it now asks for a fresh URL, backing off up to a minute.
- `snapshot -o` accepts a bare file name.
- `alert --clear` now empties the log right away while the listener runs.

### Upgrading

Versions up to 0.4.1 put each camera's Protect stream alias in the player
URL, and the panel's video player writes that URL to the system journal,
where other accounts in the `adm`, `wheel` or `systemd-journal` groups can
read it, across reboots. The alias alone lets anyone on your network watch
that camera. If other people have accounts on your computer, get new aliases
by turning each camera's RTSPS stream off and on again in Protect (camera →
Settings → Advanced), and optionally trim old journal entries with
`journalctl --vacuum-time`.

## 0.4.1 — 2026-10-12

### Security

- Alert event IDs from a console's event stream are checked before they name
  the alert's snapshot file, and alert snapshots are only ever read or written
  inside the plugin's alert folder. Before, a console sending an ID with a
  path in it could overwrite a JPEG file elsewhere in your home directory.
  Reported in the marketplace review. (#28)

## 0.4.0 — 2026-10-12

### Added

- **Recordings.** `R` (or **Recordings**) in a camera's live view lists what
  it detected in the last 24 hours, with thumbnails, and plays the newest at
  once. Enter plays another, Space pauses, ←/→ and the progress bar seek, and
  a REC badge shows the time on screen. `P` opens the clip in mpv. Clicking
  an alert in the alert log plays its recording. (#23)
- Recordings need a local UniFi account per console, signed in from the panel
  or with `eld-unifi-protect login`; the password goes to the keyring. New
  commands `login`, `logout`, `recordings` and `clip` (`--play`, `-o`), and a
  `recordings` IPC call. (#23)

### Changed

- **Sound when one camera is shown.** The live view, an enlarged wall camera
  and the pop-out player now start with sound; the grid and wall tiles stay
  silent. `M` mutes and carries over while flipping cameras. New `sound`
  setting (default `true`) to start muted instead. (#22)
- README: a recordings screenshot, and every screenshot retaken. (#25)

### Fixed

- Sound in the panel and the wall follows the system's default output.
  Before, it stayed on whatever was the default when the shell started, so a
  headset connected later heard nothing. (#24)
- Flipping quickly between cameras in the live view could show "could not
  open the stream" until the next camera started playing. (#23)

## 0.3.0 — 2026-10-11

### Added

- **Camera alerts.** Arm a camera (the bell on its tile, or
  `eld-unifi-protect alert`) and the plugin listens to that console's event
  stream for a person, a vehicle or a doorbell ring (also animal, package,
  motion). One connection per console, over the same pinned TLS as
  everything else. (#16)
- **The bar icon pulses** in the urgent colour until you open the panel;
  the tile that alerted gets a border and a badge ("Person · 2 min ago").
  `alertStatus` IPC for scripts. (#17)
- **Desktop notifications** with a snapshot from the moment and a "Watch
  live" button; at most one per camera per minute; on by default. (#18)
- **Alert log** in the panel: what was seen, where, when and for how long,
  with snapshots; unseen alerts marked; Clear. (#19)
- **Demo mode** (`eld-unifi-protect demo on`): made-up consoles and
  cameras for screenshots, development and trying the plugin without
  UniFi hardware. **Screenshots** in the README, from the real UI on
  AI-generated demo images. (#20)

### Fixed

- Tiles could stay on "Loading" on first run, until the panel was
  reopened. (#20)
- The LIVE badge covered the camera's burned-in timestamp. (#20)
- Opening live view from the alert log left the log's buttons in the
  header. (#20)

## 0.2.0 — 2026-10-11

### Fixed

- **Stream relay hangs and rare crashes.** Each relay session used one TLS
  connection from two threads, which OpenSSL forbids; about one session in
  seven could hang, and the relay occasionally crashed. The relay now runs
  on a single asyncio event loop. (#11)
- The runtime directory could be created readable by other users (0755).
  (#3)

### Security

- The relay token no longer appears on mpv's command line, where any local
  user could read it. (#2)
- A private runtime directory is required; the `/tmp` fallback is gone.
  (#3)
- Names and camera IDs from consoles are treated as untrusted: control
  characters are stripped, and an ID that could escape the snapshot folder
  is refused. (#7)
- API keys are stored in the desktop keyring when one is available;
  `eld-unifi-protect migrate-keys` moves existing keys there. (#4)
- Private vulnerability reporting and a `SECURITY.md`. (#10)

### Added

- **Camera wall as a maximized window** (the new default) that keeps
  workspace switching and the bar; the full-screen overlay remains as
  `wallMode: overlay`. (#1)
- **Setup inside the panel**: address, certificate check and API key,
  without a terminal. (#13)
- **Favourite camera**, picture **framing** (fill or fit) and snapshot
  **refresh** presets. (#12)
- **Read-only mode**: `eld-unifi-protect read-only on` never changes
  anything on the consoles. (#9)
- Pop-out player: scroll to zoom, Ctrl+arrows to pan, automatic reconnect.
  (#5)
- The panel shows the plugin version, linking to its release notes. (#14)
- Tests, including an end-to-end relay test, and CI on every pull request.
  (#10)

### Changed

- Incomplete snapshots are rejected instead of shown half-drawn. (#6)
- API-key guidance no longer claims that Site Manager keys are rejected.
  (#8)

## 0.1.0 — 2026-10-10

First release.

- Bar widget with a camera-health colour and a stale-reading dot.
- Panel with a grid of auto-refreshing snapshots, keyboard navigation, and
  live video in the panel (QtMultimedia, low-latency mode).
- Pop-out player in mpv.
- Fullscreen camera wall in its own process: enlarge a camera, flip between
  cameras, sound toggle, automatic reconnect.
- Several consoles (for example a gateway and an NVR), each with its own API
  key; cameras that moved between consoles are matched by MAC address.
- Hide individual cameras, or every offline camera.
- `eld-unifi-protect` CLI: setup, consoles, remove, cameras, hide, unhide,
  hide-offline, wall, live, stream, snapshot, relay, trust-cert, doctor.
- TLS certificate pinning for the API; the API key never enters the shell.
- Encrypted video: a local relay carries every stream to the console over
  TLS with the pinned certificate; players only ever talk to 127.0.0.1.
- GPU video decoding in the mpv pop-out (`--hwdec=auto-safe`); wall tiles
  skip audio decoding.
- Rate-limit handling (HTTP 429 retry) and cached stream URLs.
