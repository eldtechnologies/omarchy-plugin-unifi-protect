# Security policy

## Reporting a vulnerability

Please report vulnerabilities privately through
[GitHub private vulnerability reporting](https://github.com/eldtechnologies/omarchy-plugin-unifi-protect/security/advisories/new),
not in a public issue.

Include the affected version or commit, what an attacker could do, and the
smallest reproduction you can. Leave out anything private: API keys, console
addresses, camera names or IDs, stream URLs, and camera images.

We aim to acknowledge reports within a week. Fixes go to `main` and ship in
the next release.

## Supported versions

Only the latest release and `main` receive security fixes.

## Trust boundary

Omarchy plugins run as unsandboxed code inside the desktop shell, so review
the source before installing. In short, this plugin:

- talks only to the UniFi consoles you configure, over HTTPS with a pinned
  certificate;
- keeps API keys, and the optional recordings login, in your keyring (or a
  file only you can read when no keyring is available). When you type one
  into the panel, the shell only passes it to the helper on stdin and clears
  the field; it never stores, logs or puts it on a command line;
- keeps fetched recordings in memory only (the runtime directory, mode
  0700), deleted at logout, when the console is removed, and at reboot.
  Pictures and clips are written there only while an eighth of that
  directory (which your whole session shares) stays free, at least 64 MB
  and at most 512 MB.
  A recording reaches disk only where you ask: `clip -o`, and `S` in the
  timeline, which saves a clip to `UniFi Protect` in your videos folder
  (a file only you can read). Every such destination must be a folder of
  your own that nobody else can write in, reached through folders nobody
  else can rename things in; a link on the way is followed only if it is
  yours or root's. Saved clips are yours: logout, removing a console and
  uninstalling never delete them. The config and state folders, which
  the helper reads back and trusts, must be yours and writable by nobody
  else; the folders above them (your home) are not checked;
- carries video over TLS through a local relay that listens on 127.0.0.1
  only, serves only your own user, requires a per-session token, never
  hands players the console's stream alias, and refuses to redirect them
  anywhere else;
- treats everything a console sends as untrusted: sizes, times and shapes
  are checked, text is shown as plain text and stripped of terminal escape
  sequences. A clip must have the shape of an MP4 from its first byte to
  its last before it is kept or played, and the players the plugin starts
  read it as a movie or not at all (mpv is told to; the panel's player is
  FFmpeg). A clip saved to disk must also open as a movie in FFmpeg
  first. That is as far as it goes: what another player later makes of a
  saved file is that player's doing;
- **decodes a console's media inside the shell process in four places**:
  the panel's live view (the camera's video stream), the panel's recordings
  view (an event's clip, an MP4 file the console sent), every picture in
  the panel (snapshots, thumbnails, alert pictures; JPEG), and the alert
  picture in a notification, which Omarchy's own notification code shows.
  A fault in Qt's or FFmpeg's decoders there would take the bar and the
  lock screen with it. Only sequential JPEGs of a bounded size and shape,
  with all components in one scan, are let through: those decode to a
  small size with little memory beyond the result; the panel decodes them within a fixed number of pixels and
  never enlarges them, and the camera grid holds pictures only for tiles
  in view. The camera wall and the timeline run in a process of their
  own, and the pop-out players are mpv;
- stops live view when the session locks, within a few seconds (Hyprland
  is asked every three while something plays; without `hyprctl` nothing
  is stopped): the panel leaves it, the wall and the timeline stop their
  streams and mute. The pop-out players are mpv windows of their own and
  keep playing;
- keeps camera and console names, event times, stream URLs and secrets out
  of command lines, which other local users can read: they travel on stdin,
  in the environment (private to you), or to the notification service over
  D-Bus. Command lines carry only ids: a console's short id with Protect's
  camera id. A console added from this version on gets an id that says
  nothing; one added earlier keeps the id made from its name or address
  then (remove it and add it again for a new one). Two exceptions: opening
  Protect in the browser hands the console's address to `xdg-open`, and a
  camera's name is on the command line if you type it there yourself;
- installs no service, runs no code at install time, and never uses `sudo`;
  `uninstall.sh` stops what it started and, with `--purge`, signs out its
  recordings sessions (and says when a console did not confirm it).

Outside its own files: desktop notifications are marked transient, but a
notification history (Omarchy's included) may keep a copy of the latest
ones with their picture; and RTSPS streams the plugin switched on in Protect
stay on until you turn them off there.

See "How it works" in the [README](README.md) for the details.
