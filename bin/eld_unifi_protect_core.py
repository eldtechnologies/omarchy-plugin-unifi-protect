#!/usr/bin/env python3
"""UniFi Protect helper for the Omarchy shell.

The shell never speaks HTTP or holds the API key. This CLI does both, writes
camera state and snapshots to disk for the panel to watch, and resolves
RTSPS stream URLs on demand.

Uses the official Protect Integration API (/proxy/protect/integration/v1)
authenticated with a console API key (X-API-KEY).
"""

import argparse
import base64
import collections
import errno
import fcntl
import hashlib
import heapq
import http.client
import json
import math
import os
import queue
import re
import secrets
import signal
import socket
import ssl
import stat
import struct
import subprocess
import sys
import threading
import time
import urllib.parse


class _LazyModule:
    """Defer heavy stdlib imports (notably asyncio ~89 ms) until first use."""
    __slots__ = ("_name", "_mod")

    def __init__(self, name):
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_mod", None)

    def _load(self):
        mod = object.__getattribute__(self, "_mod")
        if mod is None:
            import importlib
            mod = importlib.import_module(object.__getattribute__(self, "_name"))
            object.__setattr__(self, "_mod", mod)
        return mod

    def __getattr__(self, attr):
        return getattr(self._load(), attr)

    def __setattr__(self, attr, value):
        setattr(self._load(), attr, value)

    def __delattr__(self, attr):
        delattr(self._load(), attr)


asyncio = _LazyModule("asyncio")
getpass = _LazyModule("getpass")
hmac = _LazyModule("hmac")
ipaddress = _LazyModule("ipaddress")
random = _LazyModule("random")
shutil = _LazyModule("shutil")
traceback = _LazyModule("traceback")
unicodedata = _LazyModule("unicodedata")
_concurrent_futures = _LazyModule("concurrent.futures")


def ThreadPoolExecutor(*args, **kwargs):
    return _concurrent_futures.ThreadPoolExecutor(*args, **kwargs)


def as_completed(*args, **kwargs):
    return _concurrent_futures.as_completed(*args, **kwargs)

API_BASE = "/proxy/protect/integration/v1"

HOME = os.path.expanduser("~")
CONFIG_DIR = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(HOME, ".config"), "eld-unifi-protect")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STATE_DIR = os.path.join(os.environ.get("XDG_STATE_HOME") or os.path.join(HOME, ".local", "state"), "eld-unifi-protect")
STATE_PATH = os.path.join(STATE_DIR, "state.json")
# Snapshots are disposable and rewritten every few seconds: keep them in
# tmpfs so they never wear the disk or survive a reboot.
# Snapshots, stream URLs and the relay's token live here. It must be the
# per-user, owner-only runtime directory: never a shared fallback such as
# /tmp, where another user could plant files or symlinks ahead of us.
# check_runtime_dir() enforces that before any command runs.
RUNTIME_BASE = os.environ.get("XDG_RUNTIME_DIR") or ""
RUNTIME_DIR = os.path.join(RUNTIME_BASE, "eld-unifi-protect") if RUNTIME_BASE else ""
SNAP_DIR = os.path.join(RUNTIME_DIR, "snapshots")
SNAP_INDEX = os.path.join(SNAP_DIR, "index.json")

QUALITIES = ("high", "medium", "low")

_CORE_REAL = os.path.realpath(__file__)
SCRIPT_PATH = os.path.join(os.path.dirname(_CORE_REAL), "eld-unifi-protect")
PLUGIN_DIR = os.path.dirname(os.path.dirname(_CORE_REAL))

# Camera wall layouts. wall/shell.qml, Panel.qml and BarWidget.qml check
# the same names (a test keeps them in step). "auto" sizes a grid to the
# camera count (on a portrait monitor, to its shape too); "row" and
# "column" are single strips; "CxR" is a fixed grid of C columns and R
# rows; "1+5" and "1+7" put one large camera in a corner with the rest
# around it. Fixed grids and 1+N page when there are more cameras than
# tiles.
WALL_LAYOUT = re.compile(r"auto|row|column|[1-6]x[1-6]|1\+[57]")


def wall_layout(value):
    """argparse type for --layout: one of the names above."""
    value = value.strip().lower()
    if not WALL_LAYOUT.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"{value!r} is not a layout: use auto, row, column, a grid such as 3x3 or 2x4 "
            "(1 to 6 each way), 1+5 or 1+7")
    return value


def plugin_version():
    """The version lives in manifest.json alone, so the two never drift."""
    manifest = os.path.join(PLUGIN_DIR, "manifest.json")
    try:
        with open(manifest) as handle:
            return load_json(handle).get("version", "unknown")
    except (OSError, ValueError):
        return "unknown"


class ProtectError(Exception):
    pass


class NotFound(ProtectError):
    """The console answered 404."""


class ClipTooLarge(ProtectError):
    """A console sent more of a clip than there is room for."""


class NoFootage(ProtectError):
    """The console holds no recording for the time asked for."""


class LoginRejected(ProtectError):
    """The console turned the recordings login down; it needs re-entering."""


# ---- files ---------------------------------------------------------------


# Pictures and clips are kept in the runtime directory, which is memory the
# whole session shares, the lock screen too, and by default a tenth of the
# machine's. Whatever each cache allows itself, nothing of that kind is
# written unless this much of the directory's filesystem stays free after
# it: an eighth of it, within these bounds. It is asked of the filesystem at
# each write, so it holds across helper processes, for every cache together,
# and for files still arriving.
RUNTIME_RESERVE_MIN = 64 * 1024 * 1024
RUNTIME_RESERVE_MAX = 512 * 1024 * 1024


def runtime_room(size):
    """Raise unless size more bytes of pictures or video may go in the runtime directory."""
    info = os.statvfs(RUNTIME_DIR if os.path.isdir(RUNTIME_DIR) else RUNTIME_BASE)
    if not info.f_blocks:   # no size to take a share of (a tmpfs without a limit)
        return
    reserve = min(RUNTIME_RESERVE_MAX, max(RUNTIME_RESERVE_MIN, info.f_blocks * info.f_frsize // 8))
    if info.f_bavail * info.f_frsize - size < reserve:
        raise ProtectError("the session's runtime folder is nearly full: no more pictures or video are kept "
                           f"there until there is room (see what fills it: du -sh {RUNTIME_BASE}/*)")


def write_atomic(path, data, mode=0o600, cache=False):
    """Write a new private file and put it in place.

    cache: a picture kept in the runtime directory, written only while
    there is room for it there (runtime_room).
    """
    if cache:
        runtime_room(len(data))
    directory = os.path.dirname(path)
    if directory:   # a bare file name is in the current directory
        os.makedirs(directory, mode=0o700, exist_ok=True)
    # Unique per call, not per process: the wall resolves streams from
    # several threads, and a shared temp name let one thread rename the
    # other's file away.
    tmp = f"{path}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    # Created with its final mode, never through a link: no moment where a
    # file holding keys is readable by others, whatever the umask.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), mode)    # whatever the umask took off
            handle.write(data if isinstance(data, bytes) else data.encode())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


TOOL_SAID_BYTES = 64 * 1024     # kept of what another program prints


class ToolTimeout(Exception):
    """A program this helper ran did not finish in its time."""


def run_tool(command, timeout, secret=None, keep=TOOL_SAID_BYTES, pass_fds=()):
    """Run another program and wait for it: within a time, keeping only so much.

    Returns (exit code, what it printed, what it said on stderr), the last
    two as bytes of at most keep each; ToolTimeout when its time is up,
    OSError when it cannot be started.

    Every program this helper waits for is run here. It gets a session of
    its own, and when it ends or its time is up that whole session is
    killed: the deadline covers what it started, too. Its output is read
    as it comes and dropped past keep. secret goes to its stdin (never a
    command line), which is otherwise closed. Should something it started
    have got away with a pipe still open (a session of its own), the
    reading thread is waited for two seconds and then left behind.
    """
    process = subprocess.Popen(command, stdin=subprocess.PIPE if secret is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, pass_fds=pass_fds,
                               start_new_session=True)
    said = (bytearray(), bytearray())

    def listen(stream, into):
        try:
            while True:
                chunk = stream.read1(4096)
                if not chunk:
                    return
                into.extend(chunk[:keep - len(into)])
        except (OSError, ValueError):
            pass

    listeners = [threading.Thread(target=listen, args=pair, daemon=True)
                 for pair in zip((process.stdout, process.stderr), said)]
    for listener in listeners:
        listener.start()
    expired, deadline, pause = False, time.monotonic() + timeout, 0.001
    try:
        if secret is not None:
            # A program that has gone already: an error here, never a
            # signal (main() leaves SIGPIPE ignored, as Python sets it).
            try:
                process.stdin.write(secret if isinstance(secret, bytes) else secret.encode())
            except OSError:
                pass
            finally:
                try:
                    process.stdin.close()
                except OSError:
                    pass
        # Waited for without taking its exit status yet: its pid, and so
        # its session's, stays its own until the session has been killed.
        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT | os.WNOHANG) is None:
            if time.monotonic() >= deadline:
                expired = True
                break
            time.sleep(pause)
            pause = min(pause * 2, 0.05)
    finally:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except OSError:
            pass
        code = process.wait()
        patience = time.monotonic() + 2     # for both together
        for listener, stream in zip(listeners, (process.stdout, process.stderr)):
            listener.join(max(0.0, patience - time.monotonic()))
            if not listener.is_alive():
                stream.close()
    if expired:
        raise ToolTimeout()
    return code, bytes(said[0]), bytes(said[1])


OWN_FILE_MAX = 16 * 1024 * 1024     # the largest of the helper's own JSON files is far below


def load_json(handle):
    """json.load for the helper's own files: one past OWN_FILE_MAX is not read whole."""
    text = handle.read(OWN_FILE_MAX + 1)
    if len(text) > OWN_FILE_MAX:
        raise json.JSONDecodeError("the file is too long", "", 0)
    return json.loads(text)


def write_json(path, value):
    # allow_nan=False: NaN and Infinity are not JSON, and the panel's parser
    # rejects the whole file over one of them.
    write_atomic(path, json.dumps(value, indent=2, allow_nan=False) + "\n")


def slugify(text):
    slug = "".join(ch if ch.isalnum() else "-" for ch in text.lower()).strip("-")
    while "--" in slug:
        slug = slug.replace("--", "-")
    return slug or "console"


# ---- API key storage ---------------------------------------------------------
#
# Keys go to the desktop keyring (Secret Service, via secret-tool) when one is
# available: encrypted at rest and locked with the session. config.json then
# only records "keyStore": "keyring" for that console. Without a keyring, the
# key stays in config.json, which is readable only by the user.
#
# The key always travels to and from secret-tool on stdin/stdout, never as a
# command-line argument, which any local user could read.

KEYRING_SERVICE = "eld-unifi-protect"
_key_cache = {}


class KeyringUnavailable(Exception):
    pass


def _secret_tool(args, secret=None):
    tool = shutil.which("secret-tool")
    if not tool:
        raise KeyringUnavailable("secret-tool is not installed (package libsecret)")
    try:
        code, out, err = run_tool([tool, *args], 10, secret=secret)
    except ToolTimeout:
        raise KeyringUnavailable("the keyring did not answer; is it locked?")
    except OSError as error:
        raise KeyringUnavailable(f"secret-tool could not be run: {error.strerror or error}")
    result = subprocess.CompletedProcess(args, code, out.decode(errors="replace"), err.decode(errors="replace"))
    # Exit 1 with nothing on stderr means "no such item"; anything on stderr
    # means the Secret Service itself could not be reached.
    if result.returncode != 0 and result.stderr.strip():
        raise KeyringUnavailable(result.stderr.strip().splitlines()[-1])
    return result


def keyring_available():
    try:
        _secret_tool(["lookup", "service", KEYRING_SERVICE, "console", "__probe__"])
        return True
    except KeyringUnavailable:
        return False


def keyring_store(console_id, label, key):
    result = _secret_tool(["store", f"--label={label}", "service", KEYRING_SERVICE,
                           "console", console_id], secret=key)
    if result.returncode != 0:
        raise KeyringUnavailable("the keyring refused to store the key")
    _key_cache[console_id] = key


def keyring_lookup(console_id):
    if console_id not in _key_cache:
        result = _secret_tool(["lookup", "service", KEYRING_SERVICE, "console", console_id])
        _key_cache[console_id] = result.stdout if result.returncode == 0 else ""
    return _key_cache[console_id]


def keyring_still_has(service, console_id):
    """True if the keyring still holds an item after a clear (a locked
    collection keeps its items and secret-tool says nothing)."""
    try:
        result = _secret_tool(["search", "--all", "service", service, "console", console_id])
    except KeyringUnavailable:
        return False
    return bool(result.stdout.strip())


def keyring_clear(console_id):
    _key_cache.pop(console_id, None)
    _secret_tool(["clear", "service", KEYRING_SERVICE, "console", console_id])
    if keyring_still_has(KEYRING_SERVICE, console_id):
        raise KeyringUnavailable("the keyring kept the API key (is it locked?)")


def resolve_keys(config, only=None):
    """Fill in apiKey for keyring consoles; record why when it cannot.

    only: the ids of the consoles wanted; the others' keys are not looked
    up (each lookup may wait up to ten seconds on a locked keyring).
    """
    for console in config["consoles"]:
        if console.get("keyStore") != "keyring":
            continue
        if only is not None and console["id"] not in only:
            console["apiKey"] = ""
            console["keyError"] = "not looked up"
            continue
        try:
            console["apiKey"] = keyring_lookup(console["id"])
            if not console["apiKey"]:
                console["keyError"] = ("API key missing from the keyring; "
                                       "run `eld-unifi-protect setup` for this console")
        except KeyringUnavailable as error:
            console["apiKey"] = ""
            console["keyError"] = f"cannot read the API key from the keyring: {error}"


def store_key(config, console, key):
    """Put a console's key in the keyring if possible, else in the file."""
    try:
        # secret-tool takes the label as an argument, visible to other users
        # while it runs: the console id (already the lookup key), no more.
        keyring_store(console["id"], f"UniFi Protect API key ({console['id']})", key)
        console["keyStore"] = "keyring"
        console["apiKey"] = key
        return "keyring"
    except KeyringUnavailable:
        console.pop("keyStore", None)
        console["apiKey"] = key
        return "file"


def load_config(keys=True, demo=True, api_keys=True, only=None):
    """Return {"consoles": [...], "timeoutSec": n}, or None when unconfigured.

    keys=False leaves every secret out (the relay needs only hosts and pins).
    api_keys=False keeps loginPassword (for recordings) while skipping API-key
    keyring lookups.

    Each UniFi console runs its own Protect with its own API key, so the
    config is a list. The original single-console shape is still read and
    converted on the next save.
    """
    if demo and demo_on():
        return demo_config()
    try:
        with open(CONFIG_PATH) as handle:
            config = load_json(handle)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as error:
        raise ProtectError(f"cannot read {CONFIG_PATH}: {error}")
    if "consoles" not in config and config.get("host"):
        config = {
            "consoles": [{
                "id": slugify(config["host"]),
                "name": config["host"],
                "host": config["host"],
                "apiKey": config.get("apiKey", ""),
                "certSha256": config.get("certSha256"),
            }],
            "timeoutSec": config.get("timeoutSec", 8),
        }
    config["consoles"] = [c for c in config.get("consoles", [])
                          if c.get("host") and (c.get("apiKey") or c.get("keyStore") == "keyring")]
    if not config["consoles"]:
        return None
    if not keys:
        for console in config["consoles"]:
            for field in ("apiKey", "loginPassword"):
                console.pop(field, None)
        return config
    if api_keys:
        resolve_keys(config, only)
    else:
        for console in config["consoles"]:
            console.pop("apiKey", None)
    return config


def save_config(config):
    """Write the config; keys held by the keyring are never written out."""
    if demo_on():
        raise ProtectError("demo mode is on; run `eld-unifi-protect demo off` first")
    stored = dict(config, consoles=[])
    for console in config["consoles"]:
        entry = {k: v for k, v in console.items() if k != "keyError"}
        if entry.get("keyStore") == "keyring":
            entry.pop("apiKey", None)
        stored["consoles"].append(entry)
    # Tighten the folder first, in case it was made by hand with looser rights.
    os.makedirs(CONFIG_DIR, mode=0o700, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
    write_json(CONFIG_PATH, stored)


def require_config(keys=True, api_keys=True, only=None):
    config = load_config(keys=keys, api_keys=api_keys, only=only)
    if config is None:
        raise ProtectError("not set up yet: run `eld-unifi-protect setup`")
    return config


def find_console(config, name):
    """Match a console by id, name or host; None picks the only one."""
    consoles = config["consoles"]
    if name is None:
        if len(consoles) == 1:
            return consoles[0]
        raise ProtectError("several consoles configured; name one: "
                           + ", ".join(c["name"] for c in consoles))
    wanted = name.lower()
    for console in consoles:
        if wanted in (console["id"], console["name"].lower(), console["host"].lower()):
            return console
    raise ProtectError(f"no console named {name!r}")


def resolve_camera(config, uid):
    """Split a "<console>_<camera>" uid into (Protect client, camera id)."""
    # Whatever names a camera on a command line ends up in a request's
    # path and in a file's name: the console part must be a configured
    # console's id (whatever letters an older version made it of), and
    # only what a camera id can be gets there as the camera's.
    console_id, sep, camera_id = uid.partition("_")
    if sep:
        for console in config["consoles"]:
            if console["id"] == console_id:
                if not CAMERA_ID.fullmatch(camera_id):
                    raise ProtectError("no such camera; see `eld-unifi-protect cameras`")
                return Protect(console, config), camera_id
    if not CAMERA_ID.fullmatch(uid):
        raise ProtectError("no such camera; see `eld-unifi-protect cameras`")
    # A bare camera id (older panels, scripts written by hand): find the
    # console that last listed it, preferring one where it is connected.
    listed = [c for c in previous_state().get("cameras", []) if c.get("id") == uid]
    listed.sort(key=lambda c: not c.get("online"))
    for camera in listed:
        for console in config["consoles"]:
            if console["id"] == camera.get("console"):
                return Protect(console, config), uid
    if len(config["consoles"]) == 1:
        return Protect(config["consoles"][0], config), uid
    raise ProtectError(f"no camera {uid!r} on any console; see `eld-unifi-protect cameras`")


# ---- TLS -----------------------------------------------------------------
#
# Consoles ship self-signed certificates. Rather than turning verification
# off, setup pins the SHA-256 of the certificate the console presents, and
# every connection checks the pin right after the handshake, before the API
# key or anything else is written to the socket.


_TLS_CONTEXTS = {}
_TLS_LOCK = threading.Lock()


def tls_context(pinned=False):
    """A client context that never speaks anything older than TLS 1.2.

    Python 3.10 and later already refuse TLS 1.0 and 1.1 by default; this
    sets that floor itself rather than rely on the interpreter's defaults
    (UniFi OS speaks 1.2 and 1.3). Every connection to a console starts
    from this; a test makes sure none builds its own context.

    Cached per mode so the system CA bundle is parsed at most once per
    process and OpenSSL can reuse TLS sessions across connections.
    """
    key = bool(pinned)
    context = _TLS_CONTEXTS.get(key)
    if context is not None:
        return context
    with _TLS_LOCK:
        context = _TLS_CONTEXTS.get(key)
        if context is None:
            context = ssl.create_default_context()
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            if key:
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            _TLS_CONTEXTS[key] = context
        return context


class _DeadlineWatchdog:
    """Single daemon thread enforcing per-request connection deadlines.

    Replaces creating a new threading.Timer OS thread for every HTTPS request.
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._heap = []
        self._seq = 0
        self._started = False

    def arm(self, conn, deadline):
        due = time.monotonic() + max(0.0, deadline)
        with self._cond:
            self._seq += 1
            token = self._seq
            conn._deadline_token = token
            heapq.heappush(self._heap, (due, token, conn))
            if not self._started:
                self._started = True
                t = threading.Thread(target=self._run, name="eld-deadline", daemon=True)
                t.start()
            elif self._heap[0][1] == token:
                self._cond.notify()

    def disarm(self, conn):
        with self._cond:
            conn._deadline_token = 0

    def _run(self):
        while True:
            expired = None
            with self._cond:
                while not self._heap:
                    self._cond.wait()
                due, token, conn = self._heap[0]
                if conn._deadline_token != token:
                    heapq.heappop(self._heap)
                    continue
                wait = due - time.monotonic()
                if wait > 0:
                    self._cond.wait(wait)
                    continue
                heapq.heappop(self._heap)
                if conn._deadline_token == token:
                    conn._deadline_token = 0
                    conn._expired = True
                    expired = conn
            if expired is not None:
                expired._shutdown_socket()


_WATCHDOG = _DeadlineWatchdog()


def split_host(host):
    host = host.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if host.startswith("["):
        name, _, port = host[1:].partition("]")
        return name, int(port.lstrip(":") or 443)
    if host.count(":") == 1:
        name, port = host.split(":")
        return name, int(port)
    return host, 443


def fetch_cert_fingerprint(host, timeout=8):
    name, port = split_host(host)
    context = tls_context(pinned=True)
    with socket.create_connection((name, port), timeout=timeout) as sock:
        with context.wrap_socket(sock, server_hostname=name) as tls:
            der = tls.getpeercert(binary_form=True)
    return hashlib.sha256(der).hexdigest()


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPS to a console: its pinned certificate, and a deadline.

    The socket timeout bounds each read only, so a console trickling a byte
    every few seconds could hold a request open for hours; after `deadline`
    seconds in total the connection is cut instead.
    """

    def __init__(self, host, port, pin, timeout, deadline=60):
        super().__init__(host, port, timeout=timeout, context=tls_context(pinned=bool(pin)))
        self._pin = pin
        self._raw = None
        self._expired = False
        self._deadline = deadline
        self._deadline_token = 0
        self._armed = False

    def arm(self, deadline):
        """Arm (or re-arm for keep-alive reuse) the total-request deadline."""
        self._deadline = deadline
        self._armed = True
        _WATCHDOG.arm(self, deadline)

    def disarm(self):
        """Cancel the active deadline without closing the underlying socket."""
        self._armed = False
        _WATCHDOG.disarm(self)

    def _shutdown_socket(self):
        # The raw socket: http.client hands it to the response and drops
        # its own reference while the body is still being read.
        # socket.socket.shutdown, not SSLSocket.shutdown: the latter drops the
        # TLS layer first, after which reads would take plaintext straight
        # from TCP. This way the next read fails inside TLS.
        if self._raw is not None:
            try:
                socket.socket.shutdown(self._raw, socket.SHUT_RDWR)
            except OSError:
                pass

    def _expire(self):
        # Before there is a socket, it is remembered: connect() then fails.
        self._expired = True
        self._shutdown_socket()

    def cut(self):
        """End it now, from another thread: the read under way fails."""
        self._expire()

    def finish(self):
        """Done with the request and its response: stop the clock, close."""
        self.disarm()
        self.close()

    def connect(self):
        if not self._armed:
            self.arm(self._deadline)
        if self._expired:
            raise TimeoutError("the time for this request is up")
        super().connect()
        self._raw = self.sock
        if self._expired:   # it ran out, or the request was stopped, while connecting
            self.sock.close()
            raise TimeoutError("the time for this request is up")
        if self._pin:
            der = self.sock.getpeercert(binary_form=True)
            if hashlib.sha256(der).hexdigest() != self._pin:
                self.sock.close()
                raise ProtectError(
                    "console certificate changed; if you expect that, run `eld-unifi-protect setup` and enter this console's address (it asks for the key again)"
                )


# A GET that failed on a kept-alive connection (the console closed it while
# idle) is tried once more on a fresh one, with what is left of its time;
# with less than this left it is not tried again.
RETRY_NEEDS = 2.0


class _ConnPool:
    """Thread-safe bounded keep-alive pool of PinnedHTTPSConnections for one host."""

    IDLE_TTL = 25.0

    def __init__(self, host, port, pin, maxsize=6):
        self.host = host
        self.port = port
        self.pin = pin
        self._q = queue.LifoQueue(maxsize=maxsize)

    def acquire(self, timeout, deadline, reusable=True):
        if not reusable:
            return PinnedHTTPSConnection(self.host, self.port, self.pin, timeout, deadline), False
        now = time.monotonic()
        while True:
            try:
                stored_at, conn = self._q.get_nowait()
            except queue.Empty:
                return PinnedHTTPSConnection(self.host, self.port, self.pin, timeout, deadline), False
            if now - stored_at > self.IDLE_TTL or conn.sock is None or conn._expired:
                conn.finish()
                continue
            conn.timeout = timeout
            try:
                conn.sock.settimeout(timeout)
            except OSError:
                conn.finish()
                continue
            conn.arm(deadline)
            return conn, True

    def release(self, conn, response=None):
        conn.disarm()
        reusable = (
            conn.sock is not None
            and not conn._expired
            and (response is None or (not response.will_close and response.isclosed()))
        )
        if reusable:
            try:
                self._q.put_nowait((time.monotonic(), conn))
                return
            except queue.Full:
                pass
        conn.finish()

    def close(self):
        while True:
            try:
                _, conn = self._q.get_nowait()
            except queue.Empty:
                return
            conn.finish()


# ---- API -----------------------------------------------------------------


STREAM_CACHE = os.path.join(RUNTIME_DIR, "streams.json")
STREAM_CACHE_LOCK = threading.Lock()


def load_stream_cache():
    try:
        with open(STREAM_CACHE) as handle:
            return load_json(handle)
    except (OSError, ValueError):
        return {}


# ---- stream relay ----------------------------------------------------------
#
# Protect serves camera video as RTSPS on port 7441 behind its self-signed
# certificate. FFmpeg 9 (inside both QtMultimedia and mpv) refuses unverified
# TLS, and neither player can be handed the certificate we pinned. So players
# connect to this relay over loopback, and the relay carries the stream to the
# console over TLS, checking the same pinned certificate as the API does:
#
#   player --plain RTSP, 127.0.0.1 only--> relay --TLS, pinned--> console:7441
#
# Nothing unencrypted leaves the machine. The relay forces RTSP-over-TCP
# (interleaved), so media never travels as separate UDP outside the tunnel,
# and every URL carries a random token so other local users cannot use it.
#
# Nor does a loopback URL carry Protect's stream alias, which is all anyone
# needs to watch a camera: it names a random route id, which only the relay
# maps back to the alias (relay-routes.json, private). Whatever answers on a
# relay port that has gone away learns nothing it could use.

# Versioned names: a relay from before route ids (0.4.1 and older) keeps its
# own files and serves its last players until it idles out, rather than
# being killed while they still hold URLs with aliases in them.
RELAY_INFO = os.path.join(RUNTIME_DIR, "relay2.json")
RELAY_LOCK = os.path.join(RUNTIME_DIR, "relay2.lock")     # held by the running relay
RELAY_GUARD = os.path.join(RUNTIME_DIR, "relay2-guard.lock")  # vouching vs. idle exit
RELAY_ROUTES = os.path.join(RUNTIME_DIR, "relay2-routes.json")
RELAY_IDLE_EXIT = 60
RTSP_MAX_HEADERS = 64
RTSP_MAX_BODY = 64 * 1024         # a player's request bodies are tiny
RTSP_MAX_UPSTREAM_BODY = 1 << 20  # SDP and the like from the console
RELAY_AUTH_TIMEOUT = 10           # seconds for a new connection to show its token
RELAY_MAX_PENDING = 16            # connections that have not shown it yet
RELAY_MAX_UNCHECKED = 32         # connections not yet known to be this user's
STREAM_PORT = 7441


def read_relay_info():
    try:
        with open(RELAY_INFO) as handle:
            return load_json(handle)
    except (OSError, ValueError):
        return {}


def relay_lock_held():
    """True when a relay holds the relay lock.

    Only this user can open the lock (the runtime directory is 0700), so its
    holder is this user's relay. Whether something accepts connections on
    the port is no proof: once a relay exits, any local user can bind it.
    """
    try:
        fd = os.open(RELAY_LOCK, os.O_RDONLY)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def relay_alive(info):
    """True when info describes the relay that is running right now.

    The relay deletes relay.json when it starts and stops, and records its
    pid with that process's start time, so a stale file cannot pass even if
    the pid has been reused.
    """
    try:
        return bool(info.get("port") and info.get("token") and relay_lock_held()
                    and process_start_time(int(info["pid"])) == info.get("started"))
    except (OSError, ValueError, TypeError, KeyError):
        return False


RELAY_START_LOCK = threading.Lock()


class relay_guard:
    """Serialises vouching for the relay with the relay's own idle exit.

    Held while a helper checks the relay, renews its lease and registers a
    route, and by the relay while it decides to exit. So a relay that was
    just vouched for always lives at least RELAY_IDLE_EXIT more seconds.
    """

    def __enter__(self):
        os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
        self.fd = os.open(RELAY_GUARD, os.O_RDWR | os.O_CREAT, 0o600)
        # Bounded: a helper stopped inside the guard (Ctrl+Z) must not hang
        # every other one.
        for _ in range(200):
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                time.sleep(0.05)
        os.close(self.fd)
        raise ProtectError("the stream relay is busy; try again")

    def __exit__(self, *exc):
        os.close(self.fd)


def renew_relay_lease():
    """The relay stays up at least RELAY_IDLE_EXIT seconds after this."""
    try:
        os.utime(RELAY_INFO)
    except OSError:
        pass


def _ensure_relay():
    info = read_relay_info()
    if relay_alive(info):
        renew_relay_lease()
        return info
    subprocess.Popen(
        [sys.executable, "-I", SCRIPT_PATH, "relay"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.monotonic() + 5
    pause = 0.005
    while time.monotonic() < deadline:
        time.sleep(pause)
        pause = min(0.05, pause * 2)
        fresh = read_relay_info()
        if relay_alive(fresh):
            return fresh
    raise ProtectError("the stream relay did not start; run `eld-unifi-protect relay` to see why")


ENABLED_STREAMS_PATH = os.path.join(STATE_DIR, "enabled-streams.json")
ENABLED_STREAMS_LOCK = threading.RLock()


def record_enabled_streams(console_id, camera_id, qualities):
    """Remember streams this plugin switched on in Protect, so `doctor` and
    uninstalling can say which to turn off again."""
    try:
        with file_lock(os.path.join(RUNTIME_DIR, "enabled-streams.lock"), ENABLED_STREAMS_LOCK):
            try:
                with open(ENABLED_STREAMS_PATH) as handle:
                    data = load_json(handle)
            except (OSError, ValueError):
                data = {}
            if not isinstance(data, dict):
                data = {}
            key = f"{console_id}_{camera_id}"
            data[key] = sorted(set(data.get(key, [])) | set(qualities))
            os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
            write_json(ENABLED_STREAMS_PATH, data)
    except (OSError, ProtectError):
        pass


def cmd_enabled_streams(args):
    """List the RTSPS streams this plugin switched on in Protect."""
    try:
        with open(ENABLED_STREAMS_PATH) as handle:
            data = load_json(handle)
    except (OSError, ValueError):
        data = {}
    names = {c.get("uid"): f"{c.get('name')} ({c.get('consoleName')})"
             for c in previous_state().get("cameras", [])}
    if not data:
        print("No streams are recorded as switched on by the plugin (it records them since\n"
              "0.4.2; check camera → Settings → Advanced in Protect for older ones).")
        return
    print("Streams this plugin switched on in Protect (camera → Settings → Advanced to turn off):")
    for uid, qualities in sorted(data.items()):
        print(f"  {names.get(uid, uid)}: {', '.join(qualities)}")


def forget_alerts(console_id):
    """Drop a console's alerts and their pictures; the listener, if running,
    does the same once it sees the config change (within seconds)."""
    with open(EVENTS_LOCK, "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        alerts = [a for a in load_alerts() if not str(a.get("uid", "")).startswith(console_id + "_")]
        write_json(ALERTS_PATH, {"updatedAt": time.time(), "alerts": alerts, "consoles": {}})
        prune_alert_images({a.get("image") for a in alerts})


def forget_streams(console):
    """Drop a console's cached stream URLs (they hold its aliases) and routes."""
    with STREAM_CACHE_LOCK:
        cache = load_stream_cache()
        kept = {k: v for k, v in cache.items() if not k.startswith(console["host"] + "/")}
        if kept != cache:
            write_json(STREAM_CACHE, kept)
    try:
        with relay_guard():
            routes = load_relay_routes()
            kept = {k: v for k, v in routes.items()
                    if not (isinstance(v, dict) and v.get("console") == console["id"])}
            if kept != routes:
                write_json(RELAY_ROUTES, kept)
    except ProtectError:
        pass


def load_relay_routes():
    try:
        with open(RELAY_ROUTES) as handle:
            routes = load_json(handle)
        return routes if isinstance(routes, dict) else {}
    except (OSError, ValueError):
        return {}


def register_relay_route(console_id, path):
    """A route id for one console stream path; call under relay_guard()."""
    routes = load_relay_routes()
    for route, target in routes.items():
        if target == {"console": console_id, "path": path}:
            return route
    route = secrets.token_urlsafe(12)
    routes[route] = {"console": console_id, "path": path}
    write_json(RELAY_ROUTES, routes)
    return route


def stream_path(rtsps_url):
    """The path of one of Protect's RTSPS URLs, or None if it is not one."""
    # A console names its streams: a short URL, or it is not one of them
    # (they are cached, and their paths kept by the relay).
    if not isinstance(rtsps_url, str) or len(rtsps_url) > 512:
        return None
    try:
        path = urllib.parse.urlsplit(rtsps_url).path
    except (ValueError, TypeError, AttributeError):
        return None
    return path if re.fullmatch(r"(/[A-Za-z0-9_.~-]+)+", path or "") else None


def relay_url(console_id, rtsps_url):
    """The loopback URL a player opens for one of Protect's RTSPS URLs."""
    path = stream_path(rtsps_url)
    if path is None:
        raise ProtectError("console sent an unexpected stream URL")
    with RELAY_START_LOCK, relay_guard():
        info = _ensure_relay()
        route = register_relay_route(console_id, path)
    return f"rtsp://127.0.0.1:{info['port']}/{info['token']}/{console_id}/{route}"


def read_exact(reader, count):
    data = reader.read(count)
    return data if len(data) == count else None


def read_rtsp(reader):
    """One RTSP message or interleaved frame, or None at end of stream.

    Returns ("frame", raw_bytes) for $-framed media, which is passed through
    untouched, or ("text", start_line, headers, body) for requests and
    responses, which may need their URLs rewritten.
    """
    first = reader.read(1)
    if not first:
        return None
    if first == b"$":
        header = read_exact(reader, 3)
        if header is None:
            return None
        payload = read_exact(reader, int.from_bytes(header[1:3], "big"))
        if payload is None:
            return None
        return ("frame", first + header + payload)
    line = first + reader.readline(8192)
    start = line.decode("latin-1").rstrip("\r\n")
    headers = []
    while True:
        line = reader.readline(8192)
        if not line:
            return None
        line = line.decode("latin-1").rstrip("\r\n")
        if not line:
            break
        name, _, value = line.partition(":")
        headers.append((name.strip(), value.strip()))
        if len(headers) > RTSP_MAX_HEADERS:
            return None
    length = 0
    for name, value in headers:
        if name.lower() == "content-length":
            length = int(value or 0)
    if length < 0 or length > RTSP_MAX_UPSTREAM_BODY:
        return None
    body = read_exact(reader, length) if length else b""
    if body is None:
        return None
    return ("text", start, headers, body)


def header_value(headers, wanted):
    for name, value in headers:
        if name.lower() == wanted:
            return value
    return ""


def encode_rtsp(start, headers, body):
    lines = [start]
    for name, value in headers:
        if name.lower() != "content-length":
            lines.append(f"{name}: {value}")
    if body:
        lines.append(f"Content-Length: {len(body)}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body


def loopback_peer_uid(peer, local):
    """The uid that owns the other end of a loopback TCP connection.

    Looked up in /proc/net/tcp by the connection's two endpoints. The relay
    serves only its own user: a URL that leaked (say, to a journal another
    account can read) is useless from any other account.
    """
    def endpoint(address):
        host, port = address[:2]
        return f"{socket.inet_aton(host)[::-1].hex().upper()}:{port:04X}"
    wanted = f" {endpoint(peer)} {endpoint(local)} "
    try:
        with open("/proc/net/tcp") as handle:
            table = handle.read()
        at = table.find(wanted)
        if at >= 0:
            line = table[table.rfind("\n", 0, at) + 1:table.find("\n", at)]
            return int(line.split()[7])
    except (OSError, ValueError, IndexError):
        pass
    return None


_RTSP_HEADER_END = re.compile(rb"\r?\n\r?\n")


def rtsp_line_ok(line):
    """No bare CR or NUL: the far side may split lines differently."""
    return "\r" not in line and "\0" not in line


async def read_rtsp_async(reader, max_body=RTSP_MAX_BODY):
    """read_rtsp() for an asyncio StreamReader; None at end of stream.

    Also None for anything oversized: too many headers or too long a body.
    """
    try:
        first = await reader.readexactly(1)
        if first == b"$":
            header = await reader.readexactly(3)
            payload = await reader.readexactly(int.from_bytes(header[1:3], "big"))
            return ("frame", first + header + payload)
        start = (first + await reader.readuntil(b"\n")).decode("latin-1").rstrip("\r\n")
        if not rtsp_line_ok(start):
            return None
        headers = []
        while True:
            line = (await reader.readuntil(b"\n")).decode("latin-1").rstrip("\r\n")
            if not line:
                break
            if not rtsp_line_ok(line):
                return None
            name, _, value = line.partition(":")
            headers.append((name.strip(), value.strip()))
            if len(headers) > RTSP_MAX_HEADERS:
                return None
        length = int(header_value(headers, "content-length") or 0)
        if length < 0 or length > max_body:
            return None
        body = await reader.readexactly(length) if length else b""
        return ("text", start, headers, body)
    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, ValueError):
        return None


class RelaySession:
    """One player connection, tunnelled to one console over pinned TLS.

    Both directions run as coroutines on the relay's single event loop.
    That is a correctness requirement, not a style choice: OpenSSL forbids
    using one TLS connection from two threads at once, and the earlier
    thread-per-direction design read and wrote it concurrently, which could
    hang or crash the relay.
    """

    def __init__(self, relay, reader, writer):
        self.relay = relay
        self.client_reader = reader
        self.client_writer = writer
        self.upstream_reader = None
        self.upstream_writer = None
        self.pump = None
        self.console = None
        self.local_base = ""
        self.remote_base = ""
        self.authenticated = False
        self.route_path = ""     # "/<route id>", what the player sees
        self.alias_path = ""     # "/<Protect alias>", what the console sees

    async def reply(self, code, reason, cseq):
        self.client_writer.write(f"RTSP/1.0 {code} {reason}\r\nCSeq: {cseq}\r\n\r\n".encode())
        await self.client_writer.drain()

    def route(self, url):
        """Check the token and route; return the console the URL names.

        The route id must be one the helper registered for that console,
        and a session keeps the route it started with.
        """
        try:
            parts = urllib.parse.urlsplit(url).path.split("/")
        except ValueError:
            return None
        if len(parts) < 4 or not hmac.compare_digest(parts[1].encode("latin-1", "replace"),
                                                     self.relay.token.encode()):
            return None
        console = self.relay.consoles.get(parts[2])
        target = self.relay.lookup_route(parts[3])
        if console is None or target is None or target.get("console") != console["id"]:
            return None
        if self.route_path and self.route_path != "/" + parts[3]:
            return None
        self.route_path, self.alias_path = "/" + parts[3], target["path"]
        return console

    async def connect(self, console):
        name, _ = split_host(console["host"])
        context = tls_context(pinned=True)
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(name, STREAM_PORT, ssl=context, server_hostname=name,
                                    limit=512 * 1024), 8)
        sock = writer.get_extra_info("socket")
        if sock is not None:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
        if hashlib.sha256(der).hexdigest() != console.get("certSha256"):
            writer.close()
            raise ProtectError(f"{console['name']}: stream certificate does not match the pinned one")
        self.console = console
        self.upstream_reader, self.upstream_writer = reader, writer
        self.set_bases(console, name)
        self.pump = asyncio.create_task(self.pump_upstream())

    def set_bases(self, console, name):
        """Set up URL rewriting between the relay and one console."""
        host = f"[{name}]" if ":" in name else name
        self.local_base = f"rtsp://127.0.0.1:{self.relay.port}/{self.relay.token}/{console['id']}"
        self.remote_base = f"rtsps://{host}:{STREAM_PORT}"
        # Absolute URLs in responses (Content-Base, RTP-Info) name the
        # console; they must point back at the relay or the player would
        # bypass it on the next request.
        self.remote_pattern = re.compile(
            r"(?:rtsp[su]?|satip)://(?:" + re.escape(host) + r"|[^/\s;,\"?#]+)(?::\d+)?"
            r"(?=[/?#\s;,\"]|$)", re.I)

    def to_upstream(self, text):
        text = text.replace(self.local_base, self.remote_base)
        return text.replace(self.route_path, self.alias_path) if self.route_path else text

    def to_client(self, text):
        # The alias stays between the relay and the console: responses name
        # the route id instead, wherever the alias appears (absolute URLs,
        # path-only control URLs, error bodies). Both are random strings.
        text = self.remote_pattern.sub(self.local_base, text)
        if not self.alias_path:
            return text
        text = text.replace(self.alias_path, self.route_path)
        return text.replace(self.alias_path.rsplit("/", 1)[-1], self.route_path.rsplit("/", 1)[-1])

    async def run(self):
        try:
            while True:
                if self.authenticated:
                    message = await read_rtsp_async(self.client_reader)
                else:
                    # Show the token promptly, in a request, or go away.
                    message = await asyncio.wait_for(
                        read_rtsp_async(self.client_reader), RELAY_AUTH_TIMEOUT)
                    if message is not None and message[0] == "frame":
                        return
                if message is None:
                    return
                if message[0] == "frame":
                    # RTCP receiver reports from the player.
                    if self.upstream_writer:
                        self.upstream_writer.write(message[1])
                        await self.upstream_writer.drain()
                    continue
                _, start, headers, body = message
                method, _, rest = start.partition(" ")
                url, _, version = rest.partition(" ")
                cseq = header_value(headers, "cseq")
                console = self.route(url) if url != "*" else self.console
                if console is None:
                    await self.reply(404, "Not Found", cseq)
                    return
                if self.console is not None and console["id"] != self.console["id"]:
                    await self.reply(400, "Bad Request", cseq)
                    return
                if not self.authenticated:
                    self.authenticated = True
                    self.relay.pending.pop(self, None)
                transport = header_value(headers, "transport")
                if method == "SETUP" and "/TCP" not in transport.upper():
                    # Refuse UDP: FFmpeg then retries over TCP, which keeps
                    # every media packet inside the TLS tunnel.
                    await self.reply(461, "Unsupported Transport", cseq)
                    continue
                if self.upstream_writer is None:
                    try:
                        await self.connect(console)
                    except (OSError, ProtectError, asyncio.TimeoutError):
                        await self.reply(502, "Bad Gateway", cseq)
                        return
                start = f"{method} {self.to_upstream(url)} {version}"
                headers = [(n, self.to_upstream(v)) for n, v in headers]
                self.upstream_writer.write(encode_rtsp(start, headers, body))
                await self.upstream_writer.drain()
        except (OSError, asyncio.TimeoutError, ValueError, UnicodeError):
            pass
        finally:
            self.relay.pending.pop(self, None)
            self.close()

    async def pump_upstream(self):
        """Forward RTSP responses and interleaved RTP frames from console to player.

        Batches consecutive complete `$`-framed RTP packets from each 64 KiB read
        into a single write/drain to avoid per-packet copies and event-loop churn
        on multi-camera walls.
        """
        buf = bytearray()
        reader = self.upstream_reader
        writer = self.client_writer
        try:
            while True:
                if not buf:
                    chunk = await reader.read(65536)
                    if not chunk:
                        return
                    buf.extend(chunk)

                # Fast path: scan all complete consecutive `$` interleaved frames.
                if buf[0] == 0x24:
                    pos = 0
                    end = len(buf)
                    while pos + 4 <= end and buf[pos] == 0x24:
                        flen = 4 + ((buf[pos + 2] << 8) | buf[pos + 3])
                        if pos + flen > end:
                            break
                        pos += flen
                    if pos > 0:
                        if pos == end:
                            # Hand off the whole bytearray and rebind `buf` so we never
                            # resize a buffer with a live memoryview export in transport.
                            out = buf
                            buf = bytearray()
                        else:
                            out = bytes(memoryview(buf)[:pos])
                            del buf[:pos]
                        writer.write(out)
                        await writer.drain()
                        continue
                    # Need more bytes to finish the leading `$` frame.
                    chunk = await reader.read(65536)
                    if not chunk:
                        return
                    buf.extend(chunk)
                    continue

                # Text RTSP response: accumulate until the earliest empty-line boundary.
                while True:
                    match = _RTSP_HEADER_END.search(buf)
                    if match is not None:
                        sep, sep_end = match.start(), match.end()
                        break
                    if len(buf) > 65536:
                        return
                    chunk = await reader.read(65536)
                    if not chunk:
                        return
                    buf.extend(chunk)

                head_raw = bytes(buf[:sep]).decode("latin-1")
                del buf[:sep_end]
                lines = head_raw.split("\n")
                start = lines[0].rstrip("\r")
                if not rtsp_line_ok(start):
                    return
                headers = []
                for raw_line in lines[1:]:
                    line = raw_line.rstrip("\r")
                    if not rtsp_line_ok(line):
                        return
                    name, _, value = line.partition(":")
                    headers.append((name.strip(), value.strip()))
                    if len(headers) > RTSP_MAX_HEADERS:
                        return
                try:
                    length = int(header_value(headers, "content-length") or 0)
                except ValueError:
                    return
                if length < 0 or length > RTSP_MAX_UPSTREAM_BODY:
                    return
                while len(buf) < length:
                    chunk = await reader.read(max(65536, length - len(buf)))
                    if not chunk:
                        return
                    buf.extend(chunk)
                body = bytes(buf[:length]) if length else b""
                if length:
                    del buf[:length]

                headers = [(n, self.to_client(v)) for n, v in headers
                           if n.strip().lower() not in self.DROPPED_HEADERS]
                if body:
                    body = self.to_client(body.decode("latin-1")).encode("latin-1")
                if not self.keeps_player_here(start, headers, body):
                    cseq = header_value(headers, "cseq")
                    start, headers, body = "RTSP/1.0 502 Bad Gateway", [("CSeq", cseq)], b""
                writer.write(encode_rtsp(start, headers, body))
                await writer.drain()
        except OSError:
            pass
        finally:
            self.close()

    # A response must look exactly like this, or the player gets a 502: no
    # odd spacing, signs or leading zeros FFmpeg would still read as 3xx.
    STATUS_LINE = re.compile(r"RTSP/1\.0 ([1-9][0-9][0-9]) [\x20-\x7e]*")
    # Any RTSP-ish scheme as FFmpeg would read it ("rtsp:host" too).
    SCHEME = re.compile(r"(?:rtsp[hsu]?|satip)\s*:", re.I)
    DROPPED_HEADERS = {"location", "content-location"}
    # A header's name as every RTSP reader agrees on it. FFmpeg takes a
    # line starting with "$" for an interleaved packet and skips ahead by
    # the length in it, past the lines after it: the relay and the player
    # must never see a message end in different places.
    HEADER_NAME = re.compile(r"[A-Za-z0-9-]+")

    def keeps_player_here(self, start, headers, body):
        """True unless a console response could send the player elsewhere.

        Only well-formed, non-redirect responses pass, and every RTSP URL
        in them must already point at this relay.
        """
        status = self.STATUS_LINE.fullmatch(start)
        if not status or status.group(1)[0] == "3":
            return False
        if not all(self.HEADER_NAME.fullmatch(name) for name, _ in headers):
            return False
        # FFmpeg drops every CR in a line it reads: "rt\rsp://" is a URL to it.
        text_body = body.decode("latin-1").replace("\r", "").replace("\0", "")
        for text in [v for _, v in headers] + [text_body]:
            for match in self.SCHEME.finditer(text):
                if not text.startswith(self.local_base, match.start()):
                    return False
        return True

    def close(self):
        """Idempotent: either direction ending closes the whole session."""
        if self.pump is not None and self.pump is not asyncio.current_task():
            self.pump.cancel()
        for writer in (self.client_writer, self.upstream_writer):
            if writer is not None and not writer.is_closing():
                writer.close()


def relay_consoles():
    """Hosts and pins of the configured consoles; never their keys."""
    config = load_config(keys=False) or {"consoles": []}
    return {c["id"]: {k: c.get(k) for k in ("id", "name", "host", "certSha256")}
            for c in config["consoles"]}


class Relay:
    def __init__(self, config=None, lock_inode=None):
        self.consoles = ({c["id"]: c for c in config["consoles"]} if config is not None
                         else relay_consoles())
        self.peer_checks = asyncio.Semaphore(4)
        self.unchecked = 0      # connections waiting to be known as this user's
        self.config_stamp = self.config_mtime()
        self.lock_inode = lock_inode
        self.sessions = set()
        # A fresh token and port every start: a token seen by anything that
        # squatted an old port is worthless to the new relay.
        self.token = secrets.token_urlsafe(18)
        self.routes = {}
        self.server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.server.bind(("127.0.0.1", 0))
        self.port = self.server.getsockname()[1]
        self.server.listen(32)
        self.active = 0
        self.pending = {}        # sessions that have not shown the token yet, oldest first
        self.last_activity = time.monotonic()

    @staticmethod
    def config_mtime():
        try:
            return os.stat(CONFIG_PATH).st_mtime_ns
        except OSError:
            return None

    def reload_consoles(self):
        """Pick up removed consoles and new certificate pins.

        Sessions to a console that is gone, or whose pin changed, end.
        """
        stamp = self.config_mtime()
        if stamp == self.config_stamp:
            return
        self.config_stamp = stamp
        fresh = relay_consoles()
        for session in list(self.sessions):
            old = session.console
            new = fresh.get(old["id"]) if old is not None else None
            if old is not None and (new is None or new.get("certSha256") != old.get("certSha256")
                                    or new.get("host") != old.get("host")):
                session.close()
        self.consoles = fresh
        self.routes = {}       # re-read: a removed console's routes are gone

    def lookup_route(self, route):
        if route not in self.routes:
            self.routes = load_relay_routes()
        target = self.routes.get(route)
        return target if isinstance(target, dict) and isinstance(target.get("path"), str) else None

    def serve(self):
        """Run the relay's event loop; blocks until the relay exits."""
        asyncio.run(self._serve())

    async def _serve(self):
        write_json(RELAY_INFO, {"pid": os.getpid(), "started": process_start_time(os.getpid()),
                                "port": self.port, "token": self.token})
        server = await asyncio.start_server(self.handle, sock=self.server)
        reaper = asyncio.create_task(self.reap_when_idle())
        async with server:
            await server.serve_forever()
        reaper.cancel()

    async def handle(self, reader, writer):
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        # This user's players only, whatever URL the caller has.
        peer, local = writer.get_extra_info("peername"), writer.get_extra_info("sockname")
        # Off the event loop, a few at a time: a long /proc/net/tcp must not
        # stall the streams already playing.
        # Any local user can connect, and each connection holds a file
        # descriptor until it is checked: only so many wait for that.
        if self.unchecked >= RELAY_MAX_UNCHECKED:
            writer.close()
            return
        self.unchecked += 1
        try:
            async with self.peer_checks:
                uid = await asyncio.to_thread(loopback_peer_uid, peer, local) if peer else None
        finally:
            self.unchecked -= 1
        if uid != os.getuid():
            writer.close()
            return
        self.reload_consoles()
        session = RelaySession(self, reader, writer)
        self.sessions.add(session)
        if len(self.pending) >= RELAY_MAX_PENDING:
            # Make room by dropping the oldest: a real player shows its token
            # within milliseconds, so idle connections can never crowd it out.
            oldest = next(iter(self.pending))
            del self.pending[oldest]
            oldest.client_writer.close()
        self.pending[session] = None
        self.active += 1
        try:
            await session.run()
        finally:
            self.sessions.discard(session)
            self.active -= 1
            self.last_activity = time.monotonic()

    async def reap_when_idle(self):
        while True:
            await asyncio.sleep(5)
            # Removed consoles and new certificates take effect within 5 s,
            # for streams already playing too.
            try:
                self.reload_consoles()
            except ProtectError:
                pass
            # Uninstalled, or replaced by a newer relay: these files are not
            # ours any more, so leave them alone and go.
            try:
                if self.lock_inode is not None and os.stat(RELAY_LOCK).st_ino != self.lock_inode:
                    os._exit(0)
            except OSError:
                os._exit(0)
            if self.active == 0 and time.monotonic() - self.last_activity > RELAY_IDLE_EXIT:
                try:
                    self.exit_if_unwanted()
                except OSError:
                    os._exit(0)

    def exit_if_unwanted(self):
        """Exit, unless a helper vouched for this relay within the idle time.

        Decided under the guard lock, which helpers hold while they vouch,
        so a relay never exits between being vouched for and being used.
        """
        fd = os.open(RELAY_GUARD, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return  # a helper is busy with the relay; ask again next time
        try:
            if time.time() - os.stat(RELAY_INFO).st_mtime < RELAY_IDLE_EXIT:
                os.close(fd)
                return
        except OSError:
            pass
        # Leave nothing that names a port or route this relay no longer
        # serves; the locks go with the process.
        for path in (RELAY_INFO, RELAY_ROUTES):
            try:
                os.remove(path)
            except OSError:
                pass
        os._exit(0)


def cmd_relay(args):
    """Run the stream relay. Started on demand; exits after a minute idle."""
    # At its default SIGPIPE would kill the relay the moment any player
    # hangs up. Ignored (as Python leaves it, said here all the same),
    # a write to a closed socket raises, and only that session ends.
    signal.signal(signal.SIGPIPE, signal.SIG_IGN)
    os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
    lock = open(RELAY_LOCK, "a")
    # A helper checking for a relay holds a shared lock for an instant;
    # only a relay holds it for long.
    for _ in range(40):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if relay_alive(read_relay_info()):
                return  # another relay is already running
            time.sleep(0.05)
    else:
        return
    # Until this relay writes its own, relay.json and the routes belong to a
    # dead one.
    for path in (RELAY_INFO, RELAY_ROUTES):
        try:
            os.remove(path)
        except OSError:
            pass
    if load_config(keys=False) is None:
        raise ProtectError("not set up yet: run `eld-unifi-protect setup`")
    Relay(lock_inode=os.fstat(lock.fileno()).st_ino).serve()


def is_complete_jpeg(data):
    """True for a whole JPEG: start-of-image first, end-of-image last.

    Some cameras pad the file after the end marker, so trailing zero bytes
    are allowed: up to JPEG_MAX_PADDING of them, looked at at C speed (a
    body of nothing but zero padding is refused at once). jpeg_size_ok then
    walks the markers in Python; its time is bounded by what each caller
    lets in (a picture at most 4 MiB, a still 1 MiB, a thumbnail 256 KiB).
    """
    if not data or len(data) < 4 or data[0] != 0xFF or data[1] != 0xD8:
        return False
    window = bytes(memoryview(data)[-(JPEG_MAX_PADDING + 2):])
    tail = window.rstrip(b"\0")
    end = len(data) - (len(window) - len(tail))     # where the padding begins
    return (end >= 4 and len(tail) >= 2 and tail[-2] == 0xFF and tail[-1] == 0xD9
            and jpeg_size_ok(data))


JPEG_MAX_PADDING = 64 * 1024


JPEG_MAX_SIDE = 8192            # pixels; the largest cameras are about 4000 across
JPEG_MAX_PIXELS = 40_000_000
JPEG_MIN_SIDE = 64              # a thumbnail is 320 across
JPEG_MAX_ASPECT = 5             # the longer side over the shorter; a panorama is under 4


def jpeg_size_ok(data):
    """False for a JPEG that says it is larger than any camera's picture.

    A file's size says nothing of what it costs to show: a quarter of a
    megabyte can declare 959 x 65500 pixels, a quarter of a gigabyte once
    decoded, in the desktop shell, for every tile. The size is read the
    way a decoder finds it: marker by marker, up to the first scan.

    Nor is a small picture a cheap one. The shell decodes a picture at its
    tile's width and keeps its shape, so a sliver 32 x 4000 is enlarged
    thirty times each way: half a gigabyte from a few hundred bytes. The
    shape is bounded as well as the size: no side under JPEG_MIN_SIDE, and
    neither more than JPEG_MAX_ASPECT times the other. (The shell also
    decodes within a fixed box and never enlarges; the notification
    service, which shows an alert's picture, is not ours to change.)

    And the kind is bounded: baseline or extended sequential only, one
    or three components, all of them in the first scan, which is what
    cameras send. Decoding such a picture to a small size takes little
    memory beyond the result; the other kinds (progressive, arithmetic,
    a component to a scan) take memory for the whole picture whatever
    the size it is shown at.
    """
    at, end = 2, len(data)
    components = None       # of the frame, once its header has been read and found fit
    while at < end:
        at = data.find(b"\xff", at)
        if at < 0:
            break
        while at < end and data[at] == 0xFF:    # fill bytes before a marker
            at += 1
        if at >= end:
            break
        marker = data[at]
        at += 1
        if marker == 0x00 or marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue                            # stuffing, or a marker without a length
        if marker == 0xD9:
            break                               # the end
        if at + 2 > end:
            return False
        length = int.from_bytes(data[at:at + 2], "big")
        if length < 2:
            return False
        if marker == 0xDA:
            # The first scan, and it must carry every component: a
            # picture sent a component at a time is held whole by the
            # decoder too, sequential or not.
            return components is not None and at + 3 <= end and data[at + 2] == components
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if length < 8 or at + 8 > end:
                return False
            # Sequential, as cameras make them, in grey or colour. A
            # progressive or arithmetic-coded picture makes the decoder
            # hold the whole of it at once whatever size it is shown at
            # (hundreds of megabytes for a file of a few hundred KB), and
            # four components (CMYK) cost more again.
            if marker not in (0xC0, 0xC1) or data[at + 7] not in (1, 3):
                return False
            height = int.from_bytes(data[at + 3:at + 5], "big")
            width = int.from_bytes(data[at + 5:at + 7], "big")
            # A height of 0 leaves it to a later marker: not from a camera.
            if components is not None or not (
                    JPEG_MIN_SIDE <= width <= JPEG_MAX_SIDE and JPEG_MIN_SIDE <= height <= JPEG_MAX_SIDE
                    and width * height <= JPEG_MAX_PIXELS
                    and max(width, height) <= JPEG_MAX_ASPECT * min(width, height)):
                return False
            components = data[at + 7]
        at += length
    # No frame, or no scan: nothing a decoder would make a picture of.
    return False


# ---- alerts --------------------------------------------------------------
#
# Protect publishes events (motion, smart detections, doorbell rings) on a
# WebSocket of the Integration API. The `events` listener holds one such
# connection per console that has an armed camera, over the same pinned TLS
# as every other request, and records matching events in alerts.json for
# the bar and panel. It only listens: detection itself is configured in
# Protect, per camera.

ALERT_TRIGGERS = ("person", "vehicle", "animal", "package", "ring", "motion")
DEFAULT_TRIGGERS = ["person", "vehicle", "ring"]
SMART_EVENT_TYPES = ("smartDetectZone", "smartDetectLine", "smartDetectLoiter")
EVENTS_WS_PATH = API_BASE + "/subscribe/events"
ALERTS_PATH = os.path.join(RUNTIME_DIR, "alerts.json")
ALERTS_ACK_PATH = os.path.join(RUNTIME_DIR, "alerts-ack.json")
EVENTS_LOCK = os.path.join(RUNTIME_DIR, "events.lock")
ALERTS_KEEP = 50
ALERT_IMAGES_DIR = os.path.join(RUNTIME_DIR, "alerts")
# Event IDs come from the console; anything else never names a file.
EVENT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
ALERT_IMAGE = re.compile(r"[A-Za-z0-9_-]{1,64}\.jpg")
NOTIFY_EVERY = 60   # seconds; at most one notification per camera per minute
NOTIFICATIONS_AWAITED = 8   # whose "Watch live" button is listened for, each on a bus connection
CAPTURE_EVERY = 5   # seconds; at most one alert snapshot per camera
CAPTURE_WAIT = 4    # seconds a notification waits for its picture
CAPTURES_AT_ONCE = 2    # per console; a few more may wait their turn
CAPTURES_WAITING = 4
EVENTS_REMEMBERED = 1000    # per console
PLUGIN_ID = "com.eldtechnologies.unifi-protect"
ALERTS_MAX_AGE = 24 * 3600
ALERTS_PER_MINUTE = 10      # new alerts per camera
ALERT_SKEW = 300            # seconds a console's clock may run ahead
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def smart_types(event):
    """An event's smartDetectTypes, only if it really is a list of strings."""
    seen = event.get("smartDetectTypes")
    return [t for t in seen if isinstance(t, str)] if isinstance(seen, list) else []


def alert_kind(event, triggers):
    """The armed trigger an event matches, or None."""
    kind = event.get("type")
    if kind == "ring":
        return "ring" if "ring" in triggers else None
    if kind == "motion":
        return "motion" if "motion" in triggers else None
    if kind in SMART_EVENT_TYPES:
        for detected in smart_types(event):
            if detected in triggers:
                return detected
    return None


def event_time(value):
    """Protect timestamps are epoch milliseconds; return epoch seconds.

    None for anything that is not a plausible time (NaN, Infinity, or outside
    2000-2100): a console's numbers end up in alerts.json and in strftime.
    """
    if isinstance(value, bool):
        return None
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(value):
        return None
    value = value / 1000 if value > 1e11 else value
    return value if 946684800 <= value <= 4102444800 else None


def ws_frame(opcode, payload=b""):
    """One client-to-server frame. Clients must mask what they send."""
    mask = os.urandom(4)
    length = len(payload)
    if length < 126:
        header = bytes([0x80 | opcode, 0x80 | length])
    elif length < 65536:
        header = bytes([0x80 | opcode, 0x80 | 126]) + length.to_bytes(2, "big")
    else:
        header = bytes([0x80 | opcode, 0x80 | 127]) + length.to_bytes(8, "big")
    return header + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(payload))


async def ws_open(console, path, timeout=10):
    """Open a WebSocket to a console over pinned TLS, authenticated by API key."""
    if not console.get("apiKey"):
        raise ProtectError(console.get("keyError", "no API key configured"))
    name, port = split_host(console["host"])
    context = tls_context(pinned=True)
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(name, port, ssl=context, server_hostname=name), timeout)
    der = writer.get_extra_info("ssl_object").getpeercert(binary_form=True)
    if hashlib.sha256(der).hexdigest() != console.get("certSha256"):
        writer.close()
        raise ProtectError("console certificate changed; if you expect that, run `eld-unifi-protect setup` and enter this console's address (it asks for the key again)")
    key = base64.b64encode(os.urandom(16)).decode()
    writer.write((f"GET {path} HTTP/1.1\r\nHost: {name}\r\nUpgrade: websocket\r\n"
                  f"Connection: Upgrade\r\nSec-WebSocket-Key: {key}\r\n"
                  f"Sec-WebSocket-Version: 13\r\nX-API-KEY: {console['apiKey']}\r\n\r\n").encode())
    await writer.drain()
    head = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout)).decode("latin-1")
    lines = head.split("\r\n")
    status = lines[0].split(" ")
    if len(status) < 2 or status[1] != "101":
        writer.close()
        if len(status) > 1 and status[1] in ("401", "403"):
            raise ProtectError("console rejected the API key for events")
        raise ProtectError(f"event stream refused: {clean_text(lines[0], '', 120)}")
    expected = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
    accept = next((l.split(":", 1)[1].strip() for l in lines[1:]
                   if l.lower().startswith("sec-websocket-accept:")), "")
    if accept != expected:
        writer.close()
        raise ProtectError("event stream handshake failed")
    return reader, writer


async def ws_messages(reader, writer, idle=60):
    """Yield text messages; answer pings; stop on close.

    If nothing arrives for `idle` seconds, ping once; a second silent
    period means the connection is dead and raises TimeoutError.
    """
    fragments = bytearray()
    pinged = False
    while True:
        try:
            head = await asyncio.wait_for(reader.readexactly(2), idle)
        except asyncio.TimeoutError:
            if pinged:
                raise
            writer.write(ws_frame(0x9, b"keepalive"))
            await writer.drain()
            pinged = True
            continue
        pinged = False
        fin, opcode = head[0] & 0x80, head[0] & 0x0F
        masked, length = head[1] & 0x80, head[1] & 0x7F
        # Once a frame has begun, the rest must follow promptly: a console
        # that stalls mid-frame would otherwise freeze alerts unnoticed.
        if length == 126:
            length = int.from_bytes(await asyncio.wait_for(reader.readexactly(2), idle), "big")
        elif length == 127:
            length = int.from_bytes(await asyncio.wait_for(reader.readexactly(8), idle), "big")
        if length > 1 << 20:
            raise ProtectError("event message too large")
        if opcode & 0x8 and length > 125:
            raise ProtectError("event stream sent an oversized control frame")
        if opcode in (0x0, 0x1) and len(fragments) + length > 1 << 20:
            # Fragments add up: cap the whole message, not just each frame.
            raise ProtectError("event message too large")
        if masked:
            # Servers never mask (RFC 6455); unmasking in Python is slow.
            raise ProtectError("event stream sent a masked frame")
        payload = await asyncio.wait_for(reader.readexactly(length), idle)
        if opcode == 0x9:
            writer.write(ws_frame(0xA, payload))
            await writer.drain()
        elif opcode == 0x8:
            return
        elif opcode in (0x0, 0x1):
            if fin and not fragments:
                yield payload.decode("utf-8", "replace")
            else:
                fragments += payload
                if fin:
                    text, fragments = fragments.decode("utf-8", "replace"), bytearray()
                    yield text


def armed_cameras(config, prefs):
    """console id -> {camera id: camera summary} for armed cameras.

    Read from the last camera list, so the listener needs no extra API
    calls; arming a camera polls first, so the list is current.
    """
    armed = {}
    for camera in previous_state().get("cameras", []):
        triggers = prefs["alerts"].get(camera_key(camera))
        if triggers:
            armed.setdefault(camera["console"], {})[camera["id"]] = dict(camera, alerts=triggers)
    known = {c["id"] for c in config["consoles"]}
    return {k: v for k, v in armed.items() if k in known}


def boot_id():
    try:
        with open("/proc/sys/kernel/random/boot_id") as handle:
            return handle.read().strip()
    except OSError:
        return ""


BOOT_ID = boot_id()


def seq_of(record, field):
    """A monotonic stamp, only if finite and from this boot (the runtime
    directory should not survive a reboot, but nothing must break if it does)."""
    value = record.get(field)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return value if record.get("boot", BOOT_ID) == BOOT_ID else None


def cleared_by(alert, ack):
    """Whether Clear came after this alert opened.

    Compared on the boot's monotonic clock when both carry it (the runtime
    directory, like that clock, starts afresh at boot), so a wall-clock step
    can neither hide new alerts nor keep cleared ones; older entries without
    it compare wall-clock times.
    """
    alert_seq, cleared_seq = seq_of(alert, "seq"), seq_of(ack, "clearedSeq")
    if alert_seq is not None and cleared_seq is not None:
        return alert_seq <= cleared_seq
    return (alert.get("start") or 0) <= (ack.get("clearedAt") or 0)


ACK_THREAD_LOCK = threading.RLock()


def ack_lock():
    """Shared by everything that rewrites alerts-ack.json."""
    return file_lock(os.path.join(RUNTIME_DIR, "alerts-ack.lock"), ACK_THREAD_LOCK)


def read_ack():
    """When alerts were last seen and cleared (wall clock, plus the monotonic
    clock for ordering: see cleared_by)."""
    try:
        with open(ALERTS_ACK_PATH) as handle:
            ack = load_json(handle)
    except (OSError, ValueError):
        return {}
    return ack if isinstance(ack, dict) else {}


def alert_image_path(name):
    """An alert snapshot's path, only ever inside ALERT_IMAGES_DIR; else ""."""
    return os.path.join(ALERT_IMAGES_DIR, name) if ALERT_IMAGE.fullmatch(str(name or "")) else ""


def prune_alert_images(keep):
    """Delete alert snapshots no longer referenced by the log."""
    try:
        entries = list(os.scandir(ALERT_IMAGES_DIR))
    except OSError:
        return
    for entry in entries:
        if entry.name not in keep:
            try:
                os.remove(entry.path)
            except OSError:
                pass


def load_alerts():
    try:
        with open(ALERTS_PATH) as handle:
            alerts = load_json(handle).get("alerts", [])
    except (OSError, ValueError, AttributeError):
        return []
    # Only alerts with a valid event ID, and an image only if its name is safe.
    # Times are checked again too: an older version could save NaN or
    # Infinity, which no JSON writer or strftime takes.
    kept = []
    for alert in alerts if isinstance(alerts, list) else []:
        if not isinstance(alert, dict) or not EVENT_ID.fullmatch(str(alert.get("id") or "")):
            continue
        start = event_time(alert.get("start"))
        if start is None:
            continue
        # Order against Clear and "seen" uses each alert's monotonic seq.
        alert = dict(alert, start=start, end=event_time(alert.get("end")))
        if seq_of(alert, "seq") is None:
            alert.pop("seq", None)
            alert.pop("boot", None)
            # Without seq, wall times decide: none may sit in the future,
            # where Clear could never reach it.
            now = time.time()
            alert["start"] = min(alert["start"], now)
            if alert["end"] is not None:
                alert["end"] = min(alert["end"], now)
        if alert.get("image") and not alert_image_path(alert["image"]):
            alert["image"] = None
        kept.append(alert)
    return kept


# ---- desktop notifications over D-Bus ------------------------------------
#
# notify-send would put the camera, the console and the time in its command
# line, and with --wait it stays running until the notification goes away;
# every local user can read command lines through /proc. So the helper
# speaks the session bus itself: just enough D-Bus to call Notify and hear
# which action was chosen, and nothing private ever reaches an argv.

NOTIFY_NAME = "org.freedesktop.Notifications"
NOTIFY_PATH = "/org/freedesktop/Notifications"
DBUS_MAX_MESSAGE = 1 << 20


def session_bus_path():
    """The session bus socket path, or None when there is no session bus."""
    address = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or ""
    for part in address.split(";"):
        kind, _, rest = part.partition(":")
        if kind != "unix":
            continue
        params = dict(item.split("=", 1) for item in rest.split(",") if "=" in item)
        if params.get("path"):
            return urllib.parse.unquote(params["path"])
        if params.get("abstract"):
            return "\0" + urllib.parse.unquote(params["abstract"])
    fallback = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "", "bus")
    return fallback if os.environ.get("XDG_RUNTIME_DIR") and os.path.exists(fallback) else None


class DBusWriter:
    """Little-endian D-Bus marshalling for the few types Notify needs."""

    def __init__(self):
        self.buf = bytearray()

    def pad(self, n):
        self.buf += b"\0" * (-len(self.buf) % n)

    def byte(self, value):
        self.buf.append(value)

    def uint32(self, value):
        self.pad(4)
        self.buf += struct.pack("<I", value)

    def int32(self, value):
        self.pad(4)
        self.buf += struct.pack("<i", value)

    def string(self, value):
        data = value.encode()
        if b"\0" in data:
            raise ValueError("NUL in D-Bus string")
        self.uint32(len(data))
        self.buf += data + b"\0"

    def signature(self, value):
        data = value.encode()
        self.byte(len(data))
        self.buf += data + b"\0"

    def array(self, align, write_items):
        self.uint32(0)
        at = len(self.buf) - 4
        self.pad(align)
        start = len(self.buf)
        write_items()
        struct.pack_into("<I", self.buf, at, len(self.buf) - start)

    def variant(self, code, value):
        self.signature(code)
        {"s": self.string, "o": self.string, "u": self.uint32, "y": self.byte,
         "g": self.signature, "b": lambda v: self.uint32(1 if v else 0)}[code](value)


def dbus_message(kind, serial, fields, signature="", body=b""):
    """One message: kind 1 is a method call, 2 a reply, 4 a signal."""
    out = DBusWriter()
    out.buf += b"l" + bytes([kind, 0, 1])
    out.uint32(len(body))
    out.uint32(serial)
    if signature:
        fields = fields + [(8, "g", signature)]

    def write_fields():
        for code, kind_code, value in fields:
            out.pad(8)
            out.byte(code)
            out.variant(kind_code, value)
    out.array(8, write_fields)
    out.pad(8)
    return bytes(out.buf) + body


def dbus_call(serial, destination, path, interface, member, signature="", body=b""):
    return dbus_message(1, serial, [(1, "o", path), (2, "s", interface), (3, "s", member),
                                    (6, "s", destination)], signature, body)


class DBusReader:
    def __init__(self, data, little=True):
        self.data, self.pos, self.end = data, 0, "<" if little else ">"

    def align(self, n):
        self.pos += -self.pos % n

    def take(self, n):
        if self.pos + n > len(self.data):
            raise ValueError("truncated D-Bus message")
        chunk = self.data[self.pos:self.pos + n]
        self.pos += n
        return chunk

    def byte(self):
        return self.take(1)[0]

    def uint32(self):
        self.align(4)
        return struct.unpack(self.end + "I", self.take(4))[0]

    def int32(self):
        self.align(4)
        return struct.unpack(self.end + "i", self.take(4))[0]

    def string(self):
        n = self.uint32()
        value = self.take(n + 1)[:-1]
        return value.decode(errors="replace")

    def signature(self):
        n = self.byte()
        return self.take(n + 1)[:-1].decode(errors="replace")

    def value(self, code):
        if code in "so":
            return self.string()
        if code == "g":
            return self.signature()
        if code == "u":
            return self.uint32()
        if code == "i":
            return self.int32()
        if code == "y":
            return self.byte()
        if code == "b":
            return bool(self.uint32())
        raise ValueError(f"unsupported D-Bus type {code!r}")

    def variant(self):
        code = self.signature()
        return self.value(code) if len(code) == 1 else None


def dbus_parse(data):
    """(kind, header fields, body values, raw body) of a whole message.

    Bodies are read only for the simple signatures the helper expects.
    """
    reader = DBusReader(data, little=data[:1] == b"l")
    reader.pos = 1
    kind = reader.byte()
    reader.take(2)
    body_length = reader.uint32()
    serial = reader.uint32()
    fields_length = reader.uint32()
    fields, end = {"serial": serial}, reader.pos + fields_length
    while reader.pos < end:
        reader.align(8)
        code = reader.byte()
        fields[code] = reader.variant()
    reader.align(8)
    raw = reader.take(body_length)
    body = DBusReader(raw, little=data[:1] == b"l")
    values = []
    signature = fields.get(8) or ""
    if signature and all(c in "suyibog" for c in signature):
        values = [body.value(c) for c in signature]
    return kind, fields, values, raw


async def dbus_read(reader):
    head = await reader.readexactly(16)
    little = head[:1] == b"l"
    body_length, _, fields_length = struct.unpack(("<" if little else ">") + "III", head[4:16])
    total = 16 + fields_length + (-fields_length % 8) + body_length
    if total > DBUS_MAX_MESSAGE:
        raise ProtectError("D-Bus message too large")
    return dbus_parse(head + await reader.readexactly(total - 16))


async def dbus_connect(path, timeout=5):
    """Open and authenticate a session bus connection (EXTERNAL, as this uid)."""
    # A leading NUL is an abstract socket; asyncio takes those as they are.
    reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path), timeout)
    try:
        writer.write(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        await writer.drain()
        answer = await asyncio.wait_for(reader.readline(), timeout)
        if not answer.startswith(b"OK "):
            raise ProtectError("the session bus refused the connection")
        writer.write(b"BEGIN\r\n")
    except BaseException:
        writer.close()
        raise
    return reader, writer


class DBusConnection:
    def __init__(self, reader, writer):
        self.reader, self.writer, self.serial = reader, writer, 0
        self.signals = []
        self.reply_sender = None

    async def call(self, destination, path, interface, member, signature="", body=b"", timeout=10,
                   sender=None):
        """Call a method; replies from anyone but the expected sender (the bus
        itself for its own methods) are ignored."""
        if sender is None and destination == "org.freedesktop.DBus":
            sender = "org.freedesktop.DBus"
        self.serial += 1
        serial = self.serial
        self.writer.write(dbus_call(serial, destination, path, interface, member, signature, body))
        await self.writer.drain()
        while True:
            kind, fields, values, _ = await asyncio.wait_for(dbus_read(self.reader), timeout)
            if kind in (2, 3) and fields.get(5) == serial and sender not in (None, fields.get(7)):
                continue    # a reply someone else sent in the service's place
            if kind in (2, 3) and fields.get(5) == serial:
                if kind == 3:
                    raise ProtectError(f"D-Bus error: {fields.get(4)}")
                self.reply_sender = fields.get(7)
                return values
            if kind == 4:
                self.signals.append((fields, values))

    async def signal(self):
        if self.signals:
            return self.signals.pop(0)
        while True:
            kind, fields, values, _ = await dbus_read(self.reader)
            if kind == 4:
                return fields, values

    def close(self):
        self.writer.close()


def plain_text(text):
    """Text for a notification, without what a service may read as markup."""
    return str(text).translate({ord("<"): " ", ord(">"): " ", ord("&"): "+"})


def notify_body(summary, body, image, actions, timeout_ms=-1):
    """The body of Notify(susssasa{sv}i)."""
    out = DBusWriter()
    out.string("UniFi Protect")
    out.uint32(0)
    out.string("")
    out.string(summary)
    out.string(body)

    def write_actions():
        for item in actions:
            out.string(item)
    out.array(4, write_actions)

    def write_hints():
        # transient: "show it, don't keep it" (what a history may honour).
        hints = [("urgency", "y", 1), ("transient", "b", True)]
        if image:
            hints.append(("image-path", "s", "file://" + image))
        for key, code, value in hints:
            out.pad(8)
            out.string(key)
            out.variant(code, value)
    out.array(8, write_hints)
    out.int32(timeout_ms)
    return bytes(out.buf)


async def send_desktop_notification(summary, body, image="", actions=(), wait=3600):
    """Show a notification; return the action chosen, or None when it closes."""
    path = session_bus_path()
    if not path:
        raise ProtectError("no session bus")
    bus = DBusConnection(*await dbus_connect(path))
    try:
        await bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello")
        match = DBusWriter()
        match.string(f"type='signal',sender='{NOTIFY_NAME}',interface='{NOTIFY_NAME}',path='{NOTIFY_PATH}'")
        await bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                       "AddMatch", "s", bytes(match.buf))
        # Who owns the notification service, as the bus itself says: only
        # that connection may answer Notify or report a chosen action.
        name = DBusWriter()
        name.string(NOTIFY_NAME)
        owner = await bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus",
                               "GetNameOwner", "s", bytes(name.buf), sender="org.freedesktop.DBus")
        if not owner:
            raise ProtectError("no notification service on the bus")
        server = owner[0]
        values = await bus.call(NOTIFY_NAME, NOTIFY_PATH, NOTIFY_NAME, "Notify", "susssasa{sv}i",
                                notify_body(summary, body, image, list(actions)), sender=server)
        notification = values[0] if values else None
        if not actions:
            return None

        async def chosen():
            while True:
                fields, values = await bus.signal()
                # Only the service that showed it speaks for the notification.
                if (fields.get(7) != server or fields.get(2) != NOTIFY_NAME
                        or fields.get(1) != NOTIFY_PATH or not values or values[0] != notification):
                    continue
                if fields.get(3) == "ActionInvoked" and len(values) > 1:
                    return values[1]
                if fields.get(3) == "NotificationClosed":
                    return None
        return await asyncio.wait_for(chosen(), wait)
    finally:
        bus.close()


class AlertListener:
    def __init__(self, follow_parent=False):
        self.parent = os.getppid() if follow_parent else None
        self.alerts = load_alerts()
        self.status = {}
        # Each keyed by (console id, event id): a console's events are its
        # own, whatever ids it gives them.
        self.event_cameras = {}      # -> camera id, for sparse updates
        self.event_starts = {}       # -> the event's start, likewise
        self.opened = {}             # events that already opened an alert
        self.capture_pools = {}      # console id -> its snapshot threads
        self.capturing = {}          # console id -> snapshots running or waiting
        self.armed = {}
        self.config = None
        self.prefs_stamp = None
        self.tasks = {}
        self.notify_enabled = True
        self.last_notified = {}      # camera uid -> time of its last notification
        self.listening = 0           # notifications whose button is being listened for
        self.notifying = set()       # their tasks, and the captures', until done
        self.last_captured = {}      # camera uid -> time of its last alert snapshot
        self.recent = {}             # camera uid -> times of its latest new alerts
        self.dirty = False           # alerts changed since the last save
        self.last_save = 0.0
        self._last_refresh = 0.0

        self.ack_stamp = None

    def refresh(self):
        """Re-read config and arming when cameras.json or config.json change."""
        stamp = []
        for path in (PREFS_PATH, CONFIG_PATH):
            try:
                stamp.append(os.stat(path).st_mtime_ns)
            except OSError:
                stamp.append(None)
        if stamp == self.prefs_stamp and self.config is not None:
            return
        self.prefs_stamp = stamp
        self.config = load_config() or {"consoles": []}
        # A console removed takes its alerts, status and pictures along at
        # the next save: made now, not when the next event comes.
        self.dirty = True
        prefs = load_prefs()
        self.armed = armed_cameras(self.config, prefs)
        self.notify_enabled = prefs["notify"]

    def save(self):
        if plugin_gone():
            return      # uninstalled: write nothing, not even a runtime dir
        now = time.time()
        ack = read_ack()
        # A console that was removed takes its alerts (and pictures) along.
        known = {c["id"] for c in (self.config or {}).get("consoles", [])} if self.config else None
        self.alerts = [a for a in self.alerts
                       if (a.get("start") or 0) > now - ALERTS_MAX_AGE and not cleared_by(a, ack)
                       and (known is None or str(a.get("uid", "")).split("_")[0] in known)][-ALERTS_KEEP:]
        self.dirty, self.last_save = False, time.monotonic()
        write_json(ALERTS_PATH, {"updatedAt": time.time(), "alerts": self.alerts,
                                 "consoles": self.status})
        prune_alert_images({a.get("image") for a in self.alerts})

    def handle(self, console_id, message):
        item = message.get("item") if isinstance(message, dict) else None
        if not isinstance(item, dict) or item.get("modelKey", "event") != "event" or not item.get("id"):
            return
        event_id = str(item["id"])
        if not EVENT_ID.fullmatch(event_id):
            return  # not a Protect ID; it would name the snapshot file
        key = (console_id, event_id)
        camera_id = item.get("device") or self.event_cameras.get(key)
        if not isinstance(camera_id, str) or not CAMERA_ID.fullmatch(camera_id):
            return
        now_mono = time.monotonic()
        if now_mono - self._last_refresh >= 1.0:
            self.refresh()
            self._last_refresh = now_mono
        camera = self.armed.get(console_id, {}).get(camera_id)
        if camera is None:
            # Not armed: nothing to remember either. An alert opened while
            # it was armed is still closed.
            self.close(console_id, event_id, item)
            return
        fresh = key not in self.event_cameras
        self.event_cameras[key] = camera_id
        if event_time(item.get("start")) is not None:
            # Updates may omit the start, like the device: remember it.
            self.event_starts[key] = event_time(item.get("start"))
        if fresh:
            # The oldest of this console's own go first: no console can make
            # the listener forget another's events. (Only when one is added:
            # most messages are updates of one remembered.)
            mine = [k for k in self.event_cameras if k[0] == console_id]
            for gone in mine[:max(0, len(mine) - EVENTS_REMEMBERED)]:
                self.event_cameras.pop(gone)
                self.event_starts.pop(gone, None)
        # Only this console's own alert: another's event of the same id is
        # another event.
        existing = self.find_alert(console_id, event_id)
        kind = alert_kind(item, camera["alerts"]) if camera else None
        changed = False
        now = time.time()
        kind_is_new = False
        # One alert per event, ever: a Clear must not be undone by the same
        # event's next update.
        if (kind and existing is None and key not in self.opened
                and self.allow_new_alert(camera["uid"], now)):
            self.opened[key] = True
            mine = [k for k in self.opened if k[0] == console_id]
            for gone in mine[:max(0, len(mine) - EVENTS_REMEMBERED)]:
                self.opened.pop(gone)
            kind_is_new = True
            # Smart detections often arrive as an empty "add" followed by an
            # "update" naming what was seen, so either can open an alert.
            # The console's clock decides the time, but never the future.
            existing = {
                "id": event_id, "uid": camera["uid"], "camera": camera["name"],
                "consoleName": camera["consoleName"], "kind": kind,
                "start": min(self.event_starts.get(key) or now, now), "end": None,
                # When it was opened, on the boot's monotonic clock: what
                # Clear and "seen" compare, so a clock step cannot reorder them.
                "seq": time.monotonic(), "boot": BOOT_ID,
            }
            self.alerts.append(existing)
            changed = True
            self.on_new_alert(console_id, camera, existing)
        if self.ended(existing, item, now):
            changed = True
        if changed:
            self.changed(kind_is_new)

    @staticmethod
    def ended(alert, item, now):
        """Note the event's end on its alert; True when that changed it."""
        if alert is None or not item.get("end") or alert.get("end"):
            return False
        end = event_time(item["end"])
        if end is None or end > now + ALERT_SKEW:
            return False
        alert["end"] = max(alert["start"], min(end, now))
        return True

    def find_alert(self, console_id, event_id):
        return next((a for a in self.alerts
                     if a["id"] == event_id and str(a.get("uid", "")).startswith(console_id + "_")), None)

    def close(self, console_id, event_id, item):
        existing = self.find_alert(console_id, event_id)
        if self.ended(existing, item, time.time()):
            self.changed(False)

    def changed(self, at_once):
        # A new alert is written at once (they are capped per camera);
        # other changes at most once a second, run() flushing the rest.
        if at_once or time.monotonic() - self.last_save >= 1:
            self.save()
        else:
            self.dirty = True

    def allow_new_alert(self, uid, now):
        """At most ALERTS_PER_MINUTE new alerts per camera: no console flood."""
        now = time.monotonic()      # a wall-clock step must not stall alerts
        recent = [t for t in self.recent.get(uid, []) if now - t < 60]
        if len(recent) >= ALERTS_PER_MINUTE:
            self.recent[uid] = recent
            return False
        self.recent[uid] = recent + [now]
        return True

    def on_new_alert(self, console_id, camera, alert):
        """Snapshot the moment for the alert log, then notify."""
        try:
            task = asyncio.get_running_loop().create_task(self.capture(console_id, camera, alert))
            self.notifying.add(task)    # held until done, as the notifications' are
            task.add_done_callback(self.notifying.discard)
        except RuntimeError:
            pass  # no event loop (called outside the listener)

    async def capture(self, console_id, camera, alert):
        if plugin_gone():
            return
        now = time.monotonic()     # throttles: a wall-clock step must not silence them
        console = next((c for c in self.config["consoles"] if c["id"] == console_id), None)
        last = self.last_captured.get(camera["uid"])
        if (console is not None and (last is None or now - last >= CAPTURE_EVERY)
                and self.capturing.get(console_id, 0) < CAPTURES_AT_ONCE + CAPTURES_WAITING):
            self.last_captured[camera["uid"]] = now
            # Counted here, not when the task first runs: several alerts
            # arrive before any of them does.
            self.capturing[console_id] = self.capturing.get(console_id, 0) + 1
            picture = asyncio.ensure_future(self.take_picture(console, camera, alert))
            self.notifying.add(picture)     # held until done, whatever becomes of this task
            picture.add_done_callback(self.notifying.discard)
            # The notification waits a moment for its picture, never
            # longer: a console slow with snapshots (they can take minutes
            # to fail) must not hold back the news, its own or another's.
            await asyncio.wait({picture}, timeout=CAPTURE_WAIT)
        self.notify(console_id, camera, alert)

    async def take_picture(self, console, camera, alert):
        """The camera's snapshot, kept as the alert's picture. Never raises.

        On the console's own few threads: one that answers slowly keeps
        only its own pictures waiting.
        """
        console_id = console["id"]
        pool = self.capture_pools.get(console_id)
        if pool is None:
            pool = self.capture_pools[console_id] = ThreadPoolExecutor(
                max_workers=CAPTURES_AT_ONCE, thread_name_prefix="alert-picture")
        try:
            def _grab_snap():
                client = Protect(console, self.config)
                try:
                    return client.snapshot(camera["id"])
                finally:
                    close = getattr(client, "close", None)
                    if close:
                        close()
            data = await asyncio.get_running_loop().run_in_executor(pool, _grab_snap)
            if plugin_gone():
                return
            name = f"{alert['id']}.jpg"
            path = alert_image_path(name)
            if not path:
                raise ProtectError("unsafe alert id")
            os.makedirs(ALERT_IMAGES_DIR, mode=0o700, exist_ok=True)
            write_atomic(path, data, cache=True)
            alert["image"] = name
            self.save()
        except (ProtectError, OSError, RuntimeError):
            pass    # RuntimeError: the listener is shutting down
        finally:
            self.capturing[console_id] -= 1

    def notify(self, console_id, camera, alert):
        """Desktop notification for a new alert, at most once a minute per camera."""
        if not self.notify_enabled or not session_bus_path():
            return
        now = time.monotonic()
        last = self.last_notified.get(camera["uid"])
        if last is not None and now - last < NOTIFY_EVERY:
            return
        self.last_notified[camera["uid"]] = now
        console = next((c for c in self.config["consoles"] if c["id"] == console_id), None)
        try:
            task = asyncio.get_running_loop().create_task(self.send_notification(console, camera, alert))
        except RuntimeError:
            return  # no event loop (called outside the listener)
        self.notifying.add(task)    # held until done: a task nothing refers to may be dropped
        task.add_done_callback(self.notifying.discard)

    async def send_notification(self, console, camera, alert):
        # The snapshot taken for the alert log is the notification's picture.
        image = alert_image_path(alert.get("image"))
        what = {"person": "Person", "vehicle": "Vehicle", "animal": "Animal",
                "package": "Package", "ring": "Doorbell", "motion": "Motion"}.get(alert["kind"], alert["kind"])
        # Names come from consoles: shown as plain words, whatever a
        # notification service makes of markup.
        name = plain_text(camera["name"])
        summary = f"Doorbell at {name}" if alert["kind"] == "ring" else f"{what} at {name}"
        body = f"{plain_text(camera['consoleName'])} · {time.strftime('%H:%M', time.localtime(alert['start']))}"
        # Each button listened for holds a connection to the bus for up to
        # an hour: only so many are. Past that a notification is shown all
        # the same, without the button.
        listen = self.listening < NOTIFICATIONS_AWAITED
        self.listening += listen
        # Straight to the notification service: nothing private in an argv.
        try:
            chosen = await send_desktop_notification(summary, body, image,
                                                     ["live", "Watch live"] if listen else [])
        except (OSError, ProtectError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
            return
        finally:
            self.listening -= listen
        if chosen == "live" and shutil.which("omarchy-shell"):
            # Open the panel on this camera's live view; a shell that does
            # not take it within a while (stuck itself) is not waited on.
            proc = await asyncio.create_subprocess_exec(
                "omarchy-shell", PLUGIN_ID, "live", camera["uid"],
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
            try:
                await asyncio.wait_for(proc.wait(), SHELL_CALL_SECONDS)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()

    async def watch_console(self, console_id):
        backoff = 2
        while True:
            console = next((c for c in self.config["consoles"] if c["id"] == console_id), None)
            if console is None:
                return
            try:
                reader, writer = await ws_open(console, EVENTS_WS_PATH)
                self.status[console_id] = {"connected": True, "error": None}
                self.save()
                backoff = 2
                try:
                    async for text in ws_messages(reader, writer):
                        try:
                            self.handle(console_id, json.loads(text))
                        except (ValueError, TypeError, AttributeError, KeyError, RecursionError):
                            continue   # a malformed message is skipped, never fatal
                finally:
                    writer.close()
                error = "event stream closed"
            except (OSError, ProtectError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                    asyncio.LimitOverrunError) as exc:
                error = str(exc) or type(exc).__name__
            self.status[console_id] = {"connected": False, "error": error}
            self.save()
            await asyncio.sleep(backoff)
            backoff = min(60, backoff * 2)

    async def run(self):
        while True:
            if self.parent is not None and os.getppid() != self.parent:
                return  # the shell that started us is gone
            if demo_on():
                return  # demo data must never be mixed with real events
            if plugin_gone():
                return  # the plugin was uninstalled
            now_mono = time.monotonic()
            if now_mono - self._last_refresh >= 1.0:
                self.refresh()
                self._last_refresh = now_mono
            if not self.armed:
                self.status = {}
                self.save()
                return  # nothing armed: nothing to listen for
            for console_id in self.armed:
                if console_id not in self.tasks or self.tasks[console_id].done():
                    self.tasks[console_id] = asyncio.create_task(self.watch_console(console_id))
            for console_id in list(self.tasks):
                if console_id not in self.armed:
                    self.tasks.pop(console_id).cancel()
                    self.status.pop(console_id, None)
                    pool = self.capture_pools.pop(console_id, None)
                    if pool is not None:
                        pool.shutdown(wait=False)
            # Flush throttled changes, apply `alert --clear` right away, and
            # expire aged-out alerts without rewriting alerts.json while idle.
            try:
                ack = os.stat(ALERTS_ACK_PATH).st_mtime_ns
            except OSError:
                ack = None
            has_expired = bool(self.alerts) and (time.time() - min(a.get("start", 0) for a in self.alerts) > ALERTS_MAX_AGE)
            if self.dirty or ack != self.ack_stamp or (has_expired and time.monotonic() - self.last_save > 60):
                self.ack_stamp = ack
                self.save()
            await asyncio.sleep(5)


SHELL_CALL_SECONDS = 10     # for `omarchy-shell` to take "open live view"


def plugin_gone():
    """The plugin was uninstalled under a still-running helper."""
    return not os.path.exists(SCRIPT_PATH)


def stop_process(pid, started, script_arg):
    """SIGTERM pid only if it is still the process we started (same start time
    and this helper's command); True if signalled."""
    try:
        with open(f"/proc/{int(pid)}/cmdline", "rb") as handle:
            argv = handle.read().split(b"\0")[:-1]
        if process_start_time(int(pid)) != int(started) or script_arg not in argv:
            return False
        os.kill(int(pid), signal.SIGTERM)
        return True
    except (OSError, ValueError, TypeError):
        return False


def cmd_stop(args):
    """Stop what runs in the background: the wall, the stream relay and the
    alert listener. --sign-out also ends every recordings session on its
    console. For uninstalling; the panel starts what it needs again."""
    stopped = []
    pid = running_wall()
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append("camera wall")
        except ProcessLookupError:
            pass
    pid = running_wall(TIMELINE_PID, TIMELINE_ARGV)
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
            stopped.append("timeline")
        except ProcessLookupError:
            pass
    shutil.rmtree(TIMELINE_DIR, ignore_errors=True)
    info = read_relay_info()
    if relay_alive(info) and stop_process(info["pid"], info["started"], b"relay"):
        stopped.append("stream relay")
    try:
        with open(EVENTS_LOCK) as handle:
            pid, started = handle.read().split()
        if stop_process(pid, started, b"events"):
            stopped.append("alert listener")
    except (OSError, ValueError):
        pass
    failed = []
    if args.sign_out:
        # Your real consoles, even while demo mode shows made-up ones.
        config = load_config(keys=False, demo=False) or {"consoles": []}
        for console in config["consoles"]:
            if console.get("loginUser"):
                # The login stays: so does a record that its password was rejected.
                if end_session(console, config, clear_rejected=False):
                    stopped.append(f"recordings session on {console['name']}")
                else:
                    failed.append(console["name"])
    print("stopped: " + (", ".join(stopped) if stopped else "nothing was running"))
    for name in failed:
        print(f"could not sign out of {name}'s recordings session; delete its local account "
              "on the console to be sure it ends", file=sys.stderr)


def cmd_events(args):
    """Listen for alerts on armed cameras until none are armed."""
    lock = open(EVENTS_LOCK, "a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # another listener is already running
    # Who holds it, for `stop`: pid and start time, as for the wall.
    lock.truncate(0)
    lock.write(f"{os.getpid()} {process_start_time(os.getpid())}\n")
    lock.flush()
    try:
        asyncio.run(AlertListener(follow_parent=args.follow_parent).run())
    except KeyboardInterrupt:
        pass


def cmd_alert(args):
    prefs = load_prefs()
    if args.ack or args.clear:
        def record():
            with ack_lock():
                ack = read_ack()
                ack["ackedAt"], ack["ackedSeq"], ack["boot"] = time.time(), time.monotonic(), BOOT_ID
                if args.clear:
                    ack["clearedAt"], ack["clearedSeq"] = ack["ackedAt"], ack["ackedSeq"]
                write_json(ALERTS_ACK_PATH, ack)
        try:
            record()
        except OSError as error:
            if not args.clear or error.errno != errno.ENOSPC:
                raise
            # The runtime directory is full, which the whole session shares.
            # The snapshots of the alerts being cleared go anyway: without
            # them there is room to say so.
            prune_alert_images(set())
            record()
        if args.clear:
            # The listener drops cleared alerts on its next save. If it isn't
            # running, nothing else writes the log, so empty it here.
            with open(EVENTS_LOCK, "a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    return
                # The snapshots first: they make the room the log needs
                # when the runtime directory is full.
                prune_alert_images(set())
                write_json(ALERTS_PATH, {"updatedAt": time.time(), "alerts": [], "consoles": {}})
        return
    if args.notify:
        refuse_in_demo()
        prefs["notify"] = args.notify == "on"
        update_prefs(lambda p: p.update(notify=prefs["notify"]))
        reapply_prefs_to_state()   # the panel reads the setting from the state file
        print("alert notifications " + ("on" if prefs["notify"] else "off"))
        return
    if not args.camera:
        state = poll_cameras(require_config())
        armed = [c for c in state["cameras"] if c.get("alerts")]
        if not armed:
            print("no cameras armed; arm one with: eld-unifi-protect alert <camera>")
        for camera in armed:
            print(f"{camera['name']}  ·  {camera['consoleName']}: {', '.join(camera['alerts'])}")
        for alert in load_alerts()[-10:]:
            when = time.strftime("%H:%M:%S", time.localtime(alert["start"]))
            print(f"  {when}  {alert['kind']:8} {alert['camera']}")
        return
    refuse_in_demo()
    matches = find_known_cameras(args.camera)
    if len(matches) != 1:
        raise ProtectError(f"{args.camera!r} matches {len(matches)} cameras; use its id "
                           "from `eld-unifi-protect cameras`")
    camera = matches[0]
    if args.off:
        update_prefs(lambda p: p["alerts"].pop(camera_key(camera), None))
        print(f"alerts off: {camera['name']}")
    else:
        triggers = [t.strip() for t in (args.on or ",".join(DEFAULT_TRIGGERS)).split(",") if t.strip()]
        unknown = [t for t in triggers if t not in ALERT_TRIGGERS]
        if unknown:
            raise ProtectError(f"unknown trigger {unknown[0]!r}; choose from {', '.join(ALERT_TRIGGERS)}")
        update_prefs(lambda p: p["alerts"].__setitem__(camera_key(camera), triggers))
        print(f"alerts on: {camera['name']} ({', '.join(triggers)})")
    reapply_prefs_to_state()


# ---- demo mode -----------------------------------------------------------
#
# Made-up consoles and cameras for screenshots, development and trying the
# plugin without UniFi hardware. While the flag file exists, load_config()
# returns the demo consoles and Protect() returns DemoProtect, so the panel,
# wall, pop-out and alerts all run their normal code on demo data. Nothing
# real is changed: saving the config is refused while the demo is on, and
# the flag lives in the runtime directory, so a reboot always ends it.

DEMO_FLAG = os.path.join(RUNTIME_DIR, "demo.json")
DEMO_DIR = os.path.join(RUNTIME_DIR, "demo")
DEMO_SOURCE = os.path.join(PLUGIN_DIR, "docs", "demo")
DEMO_CONSOLES = [
    {"id": "gateway", "name": "Gateway", "host": "192.0.2.1"},
    {"id": "nvr", "name": "NVR", "host": "192.0.2.2"},
]
# (console, image slug, name, model); ids and MACs are derived from the slug.
DEMO_CAMERAS = [
    ("gateway", "driveway", "Driveway", "G5 Bullet"),
    ("gateway", "garage", "Garage", "G4 Instant"),
    ("nvr", "front-door", "Front Door", "G4 Doorbell Pro"),
    ("nvr", "garden", "Garden", "G5 Flex"),
    ("nvr", "gate", "Gate", "G6 Bullet"),
    ("nvr", "side-path", "Side Path", "G6 Instant"),
]
DEMO_ARMED = ("Front Door", "Driveway")
# Cameras that record detections only, to show gaps in the timeline.
DEMO_EVENTS_ONLY = ("garden", "side-path")
# (minutes ago, camera, kind, seconds long or None for ongoing)
DEMO_ALERTS = [(240, "Gate", "vehicle", 22), (95, "Garden", "animal", 41),
               (38, "Front Door", "ring", 9), (14, "Driveway", "vehicle", 17),
               (2, "Front Door", "person", None)]


def demo_on():
    return os.path.exists(DEMO_FLAG)


MEDIA_SAID_BYTES = 8 * 1024     # of what a media tool says when it fails
MEDIA_SECONDS = 120             # a demo picture or clip is made in a few


def run_media(command, what, timeout=MEDIA_SECONDS, pass_fds=()):
    """Run ImageMagick or ffmpeg for demo mode, within a time and a size.

    Its output is not wanted and what it says of a failure is kept only up
    to a few kilobytes; one that hangs is killed when its time is up, with
    whatever it started, so it does not hold up what waits for it.
    """
    try:
        code, _, said = run_tool(command, timeout, keep=MEDIA_SAID_BYTES, pass_fds=pass_fds)
    except ToolTimeout:
        raise ProtectError(f"{what} took too long and was stopped")
    except OSError as error:
        raise ProtectError(f"{what} failed: {error.strerror or error}")
    if code:
        raise ProtectError(f"{what} failed: {said.decode(errors='replace').strip()}")


def demo_camera_id(slug):
    return hashlib.sha1(slug.encode()).hexdigest()[:24]


def demo_config():
    consoles = [dict(c, apiKey="demo", certSha256="", demo=True) for c in DEMO_CONSOLES]
    return {"consoles": consoles, "timeoutSec": 8}


class DemoProtect:
    """Stands in for Protect while the demo is on: local files, no network."""

    def __init__(self, console):
        self.console = console
        self.host = console["host"]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def info(self):
        return {"applicationVersion": "demo"}

    def cameras(self):
        return [{"id": demo_camera_id(slug), "name": name, "type": f"UVC {model}",
                 "mac": hashlib.md5(slug.encode()).hexdigest()[:12], "state": "CONNECTED"}
                for console, slug, name, model in DEMO_CAMERAS if console == self.console["id"]]

    def snapshot(self, camera_id, high_quality=False):
        with open(os.path.join(DEMO_DIR, f"{camera_id}.jpg"), "rb") as handle:
            return handle.read()

    def stream_urls(self, camera_id, qualities):
        url = "file://" + os.path.join(DEMO_DIR, f"{camera_id}.mp4")
        return {q: url for q in qualities}

    def stream_url(self, camera_id, quality):
        return self.stream_urls(camera_id, [quality])[quality]


def demo_source_image(slug):
    for ext in ("jpg", "jpeg", "png", "webp"):
        path = os.path.join(DEMO_SOURCE, f"{slug}.{ext}")
        if os.path.isfile(path):
            return path
    return None


def build_demo_camera(slug, name):
    """Snapshot with a camera-style timestamp, and a looping 'live' clip."""
    magick, ffmpeg = shutil.which("magick"), shutil.which("ffmpeg")
    if not magick or not ffmpeg:
        raise ProtectError("demo mode needs ImageMagick (magick) and ffmpeg")
    camera_id = demo_camera_id(slug)
    snapshot = os.path.join(DEMO_DIR, f"{camera_id}.jpg")
    source = demo_source_image(slug)
    if source:
        # Demo images already carry a camera-style timestamp. Blur the top
        # left corner, where generated images tend to put a vendor logo:
        # the screenshots must not suggest an official product.
        render = [source, "-resize", "1920x1080^", "-gravity", "center", "-extent", "1920x1080",
                  "-gravity", "NorthWest", "-region", "300x130+0+0", "-blur", "0x22", "+region"]
    else:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S") + "  " + name
        render = ["-size", "1920x1080", "gradient:#33434c-#11181c", "-gravity", "center",
                  "-fill", "#ffffff30", "-pointsize", "96", "-annotate", "0", name,
                  # Inset enough to survive the clip's slow zoom.
                  "-gravity", "NorthWest", "-pointsize", "30",
                  "-fill", "#00000090", "-annotate", "+92+62", stamp,
                  "-fill", "white", "-annotate", "+90+60", stamp]
    run_media([magick, *render, "-quality", "88", snapshot], "the demo picture")
    # A slow drift, so the 'live' view visibly moves; 60 s, looped by players.
    run_media([ffmpeg, "-y", "-loglevel", "error", "-loop", "1", "-framerate", "15",
                    "-i", snapshot, "-t", "60", "-vf",
                    "scale=1920:1080,zoompan=z='1.04+0.03*sin(on/90)':"
                    "x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':d=1:s=1280x720:fps=15,"
                    # JPEG input is full-range; players expect standard
                    # (limited-range) yuv420p, or show nothing at all.
                    "scale=out_range=tv,format=yuv420p",
                    "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p",
               os.path.join(DEMO_DIR, f"{camera_id}.mp4")], "the demo clip")
    return camera_id


# What `demo on` moves aside and `demo off` puts back (in RUNTIME_DIR).
DEMO_SET_ASIDE = ("alerts.json", "alerts-ack.json", "alerts", "snapshots", "recordings", "clips")
DEMO_ASIDE = os.path.join(RUNTIME_DIR, "before-demo")


def cmd_demo(args):
    if args.mode == "status":
        print("demo mode " + ("on" if demo_on() else "off"))
        return
    if args.mode == "off":
        if not demo_on() and not os.path.isdir(DEMO_ASIDE):
            print("demo mode is already off")
            return
        for path in (DEMO_FLAG, ALERTS_PATH, ALERTS_ACK_PATH, SNAP_INDEX):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
        for folder in (DEMO_DIR, ALERT_IMAGES_DIR, SNAP_DIR, RECORDINGS_DIR, CLIPS_DIR, TIMELINE_DIR):
            shutil.rmtree(folder, ignore_errors=True)
        # Your own alert log and pictures, set aside by `demo on`, come back.
        for name in DEMO_SET_ASIDE:
            kept = os.path.join(DEMO_ASIDE, name)
            if os.path.exists(kept):
                os.replace(kept, os.path.join(RUNTIME_DIR, name))
        shutil.rmtree(DEMO_ASIDE, ignore_errors=True)
        poll_cameras()
        print("demo mode off; your consoles are back")
        return
    if not demo_on() and os.path.isdir(DEMO_ASIDE) and os.listdir(DEMO_ASIDE):
        raise ProtectError(f"{DEMO_ASIDE} still holds your data from an earlier demo; "
                           "run `eld-unifi-protect demo off` to put it back first")
    os.makedirs(DEMO_DIR, mode=0o700, exist_ok=True)
    print("rendering demo cameras…")
    with ThreadPoolExecutor(max_workers=3) as pool:
        ids = dict(zip([n for _, _, n, _ in DEMO_CAMERAS],
                       pool.map(lambda c: build_demo_camera(c[1], c[2]), DEMO_CAMERAS)))
    # Rendered: only now set your own alert log, snapshots and recordings
    # aside, untouched, so a failed render leaves them where they were.
    if not demo_on():
        os.makedirs(DEMO_ASIDE, mode=0o700, exist_ok=True)
        for name in DEMO_SET_ASIDE:
            path = os.path.join(RUNTIME_DIR, name)
            if os.path.exists(path):
                os.replace(path, os.path.join(DEMO_ASIDE, name))
    missing = [slug for _, slug, _, _ in DEMO_CAMERAS if not demo_source_image(slug)]
    write_json(DEMO_FLAG, {"since": time.time()})
    # A believable alert log, with snapshots, ending in an unseen alert.
    now = time.time()
    alerts = []
    os.makedirs(ALERT_IMAGES_DIR, mode=0o700, exist_ok=True)
    for i, (minutes, name, kind, length) in enumerate(DEMO_ALERTS):
        console = next(c for c, _, n, _ in DEMO_CAMERAS if n == name)
        image = f"demo-{i}.jpg"
        shutil.copyfile(os.path.join(DEMO_DIR, f"{ids[name]}.jpg"), os.path.join(ALERT_IMAGES_DIR, image))
        start = now - minutes * 60
        alerts.append({"id": f"demo-{i}", "uid": f"{console}_{ids[name]}", "camera": name,
                       "consoleName": "Gateway" if console == "gateway" else "NVR", "kind": kind,
                       "start": start, "end": start + length if length else None, "image": image})
    write_json(ALERTS_PATH, {"updatedAt": now, "alerts": alerts, "consoles": {}})
    write_json(ALERTS_ACK_PATH, {"ackedAt": now - 20 * 60})
    poll_cameras()
    print("demo mode on: 2 consoles, 6 cameras, an alert log. `eld-unifi-protect demo off` ends it.")
    if missing:
        print(f"no image yet for: {', '.join(missing)} (placeholders used; add them to {DEMO_SOURCE})")


def request_timeout(config):
    """Seconds one read from a console may take: the config's, within reason.

    Connecting and the TLS handshake are bounded by this alone, so it is
    kept well under every request's deadline.
    """
    try:
        value = float((config or {}).get("timeoutSec", 8))
    except (TypeError, ValueError):
        return 8.0
    return min(30.0, max(1.0, value)) if math.isfinite(value) else 8.0


# Parsed, JSON takes many times its bytes, and lists for several cameras
# and consoles arrive at once: only so many are parsed at a time, however
# many threads are fetching.
JSON_PARSES = threading.BoundedSemaphore(2)


def parse_json(data):
    with JSON_PARSES:
        return json.loads(data)


API_MAX_BYTES = 16 * 1024 * 1024   # a 4K snapshot is a few MB
# JSON costs many times its size once parsed (a list of empty objects,
# about 25 times): camera and event lists are far smaller than this.
JSON_MAX_BYTES = 6 * 1024 * 1024
API_BUDGET = 90     # seconds for one request, its retries and waits included
def read_body(response, limit):
    """A whole response body of at most limit bytes.

    Time is bounded by the connection's deadline (PinnedHTTPSConnection).
    """
    data = bytearray()
    try:
        while len(data) <= limit:
            chunk = response.read1(min(65536, limit + 1 - len(data)))
            if not chunk:
                break
            data += chunk
    except (OSError, http.client.HTTPException):
        raise ProtectError("the console stopped answering partway")
    if len(data) > limit:
        raise ProtectError("console sent too large a response")
    if response.length:   # Content-Length promised more than arrived
        raise ProtectError("console closed the connection mid-answer")
    return bytes(data)


class Protect:
    def __new__(cls, console, config=None):
        if console.get("demo"):
            return DemoProtect(console)
        return super().__new__(cls)

    def __init__(self, console, config=None):
        self.console = console
        self.host = console["host"]
        self.name, self.port = split_host(self.host)
        if not console.get("apiKey"):
            # Callers already prefix errors with the console's name.
            raise ProtectError(console.get("keyError", "no API key configured"))
        self.key = console["apiKey"]
        self.pin = console.get("certSha256")
        self.timeout = request_timeout(config)
        self._pool = _ConnPool(self.name, self.port, self.pin, maxsize=6)

    def close(self):
        self._pool.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def request(self, method, path, body=None, params=None, raw=False):
        # The Integration API rate-limits per key. A burst (opening the wall,
        # several cameras at once) gets 429s that clear within a second or
        # two, so wait as asked and try again rather than fail the camera.
        # All within one budget, by the clock: each try is given what is
        # left of it, so a console that answers every try as slowly as
        # allowed, then asks for another, holds a thread for API_BUDGET
        # seconds and no longer.
        started = time.monotonic()
        for attempt in range(4):
            left = API_BUDGET - (time.monotonic() - started)
            status, headers, data = self._send(method, path, body, params,
                                               deadline=max(1.0, min(60.0, left)))
            if status != 429 or attempt == 3:
                break
            try:
                delay = float(headers.get("Retry-After") or 0)
            except ValueError:
                delay = 0
            if not math.isfinite(delay) or delay <= 0:
                delay = 0.5 * 2 ** attempt
            delay = min(10.0, delay)
            if time.monotonic() - started + delay + 1 > API_BUDGET:
                break
            time.sleep(delay)
        if status in (401, 403):
            raise ProtectError("console rejected the API key (HTTP %d)" % status)
        if status == 404:
            raise ProtectError("not found: is UniFi Protect installed and up to date on this console?")
        if status == 429:
            raise ProtectError("console is rate limiting requests; try again in a moment")
        if status >= 400:
            detail = clean_text(data[:200].decode(errors="replace"), "", 200)
            raise ProtectError(f"HTTP {status} from console: {detail}")
        if raw:
            return data
        if len(data) > JSON_MAX_BYTES:
            raise ProtectError("console sent an implausibly long answer")
        try:
            return parse_json(data) if data else None
        except (ValueError, RecursionError):
            raise ProtectError("console sent something that is not JSON")

    def _send(self, method, path, body, params, deadline=60):
        url = API_BASE + path
        if params:
            url += "?" + urllib.parse.urlencode(params, doseq=True)
        headers = {"X-API-KEY": self.key, "Accept": "application/json"}
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        began = time.monotonic()
        for attempt in range(2):
            # One deadline for both tries, by the clock: a retry on a fresh
            # connection is given what is left, never the whole again.
            left = deadline - (time.monotonic() - began)
            if attempt and left < RETRY_NEEDS:
                raise ProtectError(f"cannot reach {self.host}: no answer in time")
            conn, reused = self._pool.acquire(self.timeout, left, reusable=(method == "GET"))
            response = None
            try:
                conn.request(method, url, body=payload, headers=headers)
                response = conn.getresponse()
                # A console could stream forever; nothing here is near this size.
                data = read_body(response, API_MAX_BYTES)
                self._pool.release(conn, response)
                return response.status, response.headers, data
            except ProtectError:
                conn.finish()
                raise
            except (OSError, http.client.HTTPException) as error:
                expired = conn._expired
                conn.finish()
                if reused and method == "GET" and attempt == 0 and not expired:
                    continue
                # Exception text can quote the console (a bad status line).
                raise ProtectError(f"cannot reach {self.host}: {clean_text(str(error), 'no answer', 200)}")

    def info(self):
        data = self.request("GET", "/meta/info")
        return data if isinstance(data, dict) else {}

    def cameras(self):
        data = self.request("GET", "/cameras") or []
        if not isinstance(data, list):
            raise ProtectError("console sent an unexpected camera list")
        return [camera for camera in data if isinstance(camera, dict)][:MAX_CAMERAS]

    def snapshot(self, camera_id, high_quality=False):
        data = self.request(
            "GET",
            f"/cameras/{camera_id}/snapshot",
            params={"highQuality": "true" if high_quality else "false"},
            raw=True,
        )
        if len(data) > SNAPSHOT_MAX_BYTES:
            raise ProtectError("console sent an implausibly large snapshot")
        if not is_complete_jpeg(data):
            # A cut-off transfer or an error page: keep the previous frame
            # on screen rather than a half-drawn one.
            raise ProtectError("console sent an incomplete snapshot")
        return data

    def stream_urls(self, camera_id, qualities):
        """Relay URLs for the given qualities, creating any that are missing.

        Creating a stream turns on RTSPS for that channel on the camera; it
        stays enabled, so this happens once per quality. Protect's URLs are
        stable, so they are cached for the session rather than fetched per
        view; the relay URL wrapping them is built fresh each time.
        """
        cache = load_stream_cache()
        cache_key = f"{self.host}/{camera_id}"
        known = cache.get(cache_key, {})
        if all(known.get(q) and stream_path(known[q]) for q in qualities):
            return {q: relay_url(self.console["id"], known[q]) for q in qualities}

        streams = self.request("GET", f"/cameras/{camera_id}/rtsps-stream") or {}
        if not isinstance(streams, dict):
            streams = {}
        missing = [q for q in qualities if not streams.get(q)]
        if missing and load_prefs()["readOnly"]:
            # Read-only: never switch streams on. Fall back to whichever
            # quality is already enabled, nearest to the one asked for.
            enabled = [q for q in QUALITIES if streams.get(q)]
            if not enabled:
                raise ProtectError(
                    "no stream is enabled for this camera. Turn on RTSPS in Protect "
                    "(camera → Settings → Advanced), or let the plugin do it: "
                    "eld-unifi-protect read-only off")
            for quality in missing:
                order = QUALITIES[QUALITIES.index(quality):] + QUALITIES[:QUALITIES.index(quality)][::-1]
                streams[quality] = streams[next(q for q in order if q in enabled)]
            missing = []
        if missing:
            created = self.request(
                "POST", f"/cameras/{camera_id}/rtsps-stream", body={"qualities": missing}
            ) or {}
            if isinstance(created, dict):
                streams.update({k: v for k, v in created.items() if v})
                record_enabled_streams(self.console["id"], camera_id, missing)
        urls = {}
        for quality in qualities:
            url = streams.get(quality)
            if not url or not isinstance(url, str) or stream_path(url) is None:
                # Never cached: a bad URL must not stick around.
                raise ProtectError(f"console did not return a usable {quality} stream for this camera")
            urls[quality] = url
        with STREAM_CACHE_LOCK:
            # Re-read under the lock so concurrent lookups add to the cache
            # instead of overwriting each other's entries.
            cache = load_stream_cache()
            cache.setdefault(cache_key, {}).update(urls)
            write_json(STREAM_CACHE, cache)
        return {q: relay_url(self.console["id"], u) for q, u in urls.items()}

    def stream_url(self, camera_id, quality):
        return self.stream_urls(camera_id, [quality])[quality]


# Text and IDs from a console are untrusted input. Names are printed to
# terminals and shown in the panel; IDs become file names and URL paths.
# No "_": uids are "<console>_<camera>", and a camera id with "_" in it
# could pose as another console's camera.
CAMERA_ID = re.compile(r"[A-Za-z0-9-]{1,64}")
MAX_CAMERAS = 256           # per console; more is not a real Protect setup
SNAPSHOT_MAX_BYTES = 4 * 1024 * 1024   # a 4K high-quality JPEG is a few MB
SNAPSHOT_BUDGET = 128 * 1024 * 1024    # all snapshots together (they live in RAM)


def clean_text(value, fallback="", limit=80):
    """Printable text only: drops control and format characters (including
    terminal escape sequences), collapses whitespace, caps the length."""
    text = "".join(ch if unicodedata.category(ch)[0] not in "CZ" else " "
                   for ch in str(value or ""))
    text = " ".join(text.split())[:limit]
    return text or fallback


def summarize_camera(camera, console):
    camera_id = str(camera.get("id") or "")
    if not CAMERA_ID.fullmatch(camera_id):
        return None  # not a Protect ID; never let it near a path or URL
    flags = camera.get("featureFlags")
    flags = flags if isinstance(flags, dict) else {}
    state = clean_text(camera.get("state"), "UNKNOWN", 32)
    model = clean_text(camera.get("type") or camera.get("modelKey"))
    return {
        "uid": console["id"] + "_" + camera_id,
        "id": camera_id,
        "console": console["id"],
        "consoleName": console["name"],
        "mac": re.sub(r"[^0-9a-f]", "", str(camera.get("mac") or "").lower())[:12],
        "name": clean_text(camera.get("name"), model or "Camera"),
        "model": model,
        "state": state,
        "online": state == "CONNECTED",
        "hasMic": bool(flags.get("hasMic")),
        "hasPackageCamera": bool(camera.get("hasPackageCamera")),
    }


# ---- recordings ------------------------------------------------------------
#
# The Integration API has no recordings: API keys can list cameras and play
# them live, nothing more. Recorded video comes from the endpoints Protect's
# own web app uses (/proxy/protect/api), which need a signed-in user instead
# of a key. The plugin signs in with a local UniFi account the user creates
# for it (ideally view-only), over the same pinned TLS as everything else.
# The password lives in the keyring like the API key, under its own service
# name, so a lookup for one can never return the other. These endpoints are
# not a published API and may change with a Protect update; everything else
# in the plugin keeps working if they do.

LOGIN_SERVICE = KEYRING_SERVICE + "-login"
PRIVATE_API = "/proxy/protect/api"
SESSIONS_PATH = os.path.join(RUNTIME_DIR, "sessions.json")
# Rejected recordings logins, kept across reboots until `login` replaces them.
REJECTED_PATH = os.path.join(STATE_DIR, "login-rejected.json")


def load_rejected():
    try:
        with open(REJECTED_PATH) as handle:
            data = load_json(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def set_rejected(console_id, entry):
    """Record (or with None, clear) a rejected login; call under sessions_lock."""
    data = load_rejected()
    if entry is None:
        if data.pop(console_id, None) is None:
            return
    else:
        data[console_id] = entry
    os.makedirs(STATE_DIR, mode=0o700, exist_ok=True)
    write_json(REJECTED_PATH, data)
SESSIONS_THREAD_LOCK = threading.RLock()


def sessions_lock():
    return file_lock(os.path.join(RUNTIME_DIR, "sessions.lock"), SESSIONS_THREAD_LOCK)
LOGIN_RETRY_AFTER = 600   # seconds before helpers try a rejected login again
LOGIN_UNANSWERED_WAIT = 60  # after a sign-in the console did not answer through
LOGIN_NEEDS = 20            # seconds a sign-in is given at the least; with fewer left it is not begun
RECORDINGS_DIR = os.path.join(RUNTIME_DIR, "recordings")
CLIPS_DIR = os.path.join(RUNTIME_DIR, "clips")
CLIP_PAD = 3                # seconds of context either side of an event
CLIP_MAX_SECONDS = 300      # longer events are cut to their first five minutes
CLIP_ONGOING_SECONDS = 60   # an event still in progress: its first minute so far
CLIPS_MAX_BYTES = 600 * 1024 * 1024   # clips live in RAM (the runtime dir)
# One clip: five minutes of 4K is about 250 MB. Half of what all may take,
# and room for it is made before it is fetched, so the clips kept and the
# one arriving stay within CLIPS_MAX_BYTES together.
CLIP_MAX_BYTES = 300 * 1024 * 1024
CLIPS_KEEP = 25
THUMBNAIL_MAX_BYTES = 256 * 1024
THUMBNAILS_BUDGET = 16 * 1024 * 1024   # per camera listing
RECORDINGS_KEEP_CAMERAS = 8   # cameras whose thumbnails stay in memory
CLIP_DEADLINE = 900        # seconds for any export kept in memory, at the most
CLIP_CHANNELS = {"high": 0, "medium": 1, "low": 2}
STILL_MAX_BYTES = 1024 * 1024       # a still is 640 across: tens of KB
# Protect's recording modes, as the timeline draws them.
RECORDING_MODES = {"always": "always", "never": "never", "detections": "events",
                   "motion": "events", "smartDetect": "events"}
RECORDING_KINDS = ("person", "vehicle", "animal", "package", "face", "licensePlate")


def login_password(console):
    """The console's login password, or "" when none is stored."""
    if console.get("loginStore") == "keyring":
        cache_key = (LOGIN_SERVICE, console["id"])
        if cache_key not in _key_cache:
            try:
                result = _secret_tool(["lookup", "service", LOGIN_SERVICE, "console", console["id"]])
            except KeyringUnavailable as error:
                raise ProtectError(f"cannot read the login password from the keyring: {error}")
            _key_cache[cache_key] = result.stdout if result.returncode == 0 else ""
        return _key_cache[cache_key]
    return console.get("loginPassword", "")


def has_login(console):
    return bool(console.get("demo") or console.get("loginUser"))


def store_login(console, user, password):
    """Keyring if possible, else the config file (mode 0600)."""
    console["loginUser"] = user
    try:
        result = _secret_tool(["store", f"--label=UniFi Protect login ({console['id']})",
                               "service", LOGIN_SERVICE, "console", console["id"]], secret=password)
        if result.returncode != 0:
            raise KeyringUnavailable("the keyring refused to store the password")
        _key_cache[(LOGIN_SERVICE, console["id"])] = password
        console["loginStore"] = "keyring"
        console.pop("loginPassword", None)
        return "keyring"
    except KeyringUnavailable:
        # A password stored earlier must not outlive the one that replaced it.
        _key_cache.pop((LOGIN_SERVICE, console["id"]), None)
        try:
            _secret_tool(["clear", "service", LOGIN_SERVICE, "console", console["id"]])
        except KeyringUnavailable:
            pass
        console.pop("loginStore", None)
        console["loginPassword"] = password
        return "file"


def restore_session(console_id, entry):
    """Put a console's sessions.json entry back as it was (or remove it)."""
    with sessions_lock():
        sessions = load_sessions()
        if entry is None:
            sessions.pop(console_id, None)
        else:
            sessions[console_id] = entry
        write_json(SESSIONS_PATH, sessions)


def logout_session(console, session, config=None):
    """Sign one session out on the console; True if the console confirmed."""
    try:
        client = ProtectSession(console, config, fresh=True)
        try:
            client.session = session
            return client.logout()
        finally:
            close = getattr(client, "close", None)
            if close:
                close()
    except ProtectError:
        return False


def end_session(console, config=None, clear_rejected=True):
    """Take a console's saved session away and sign it out on the console.

    Taken under the sessions lock, so a helper signing in at the same moment
    either has its session taken here or sees the login gone and signs
    itself out. Callers save the config (without the login) first. Returns
    True if there was no session, or the console confirmed the sign-out.
    """
    with sessions_lock():
        sessions = load_sessions()
        entry = sessions.pop(console["id"], None)
        if entry is not None:
            write_json(SESSIONS_PATH, sessions)
        if clear_rejected:
            set_rejected(console["id"], None)
    if not (isinstance(entry, dict) and entry.get("token")):
        return True
    return logout_session(console, entry, config) if has_login(console) else False


def clear_login(console, config=None):
    """Remove a console's login from it and the keyring; return what it was.

    The session is not touched: save the config, then end_session() the
    returned copy, so no helper can sign in again in between.
    """
    before = dict(console)
    if console.get("loginStore") == "keyring":
        _key_cache.pop((LOGIN_SERVICE, console["id"]), None)
        try:
            _secret_tool(["clear", "service", LOGIN_SERVICE, "console", console["id"]])
            if keyring_still_has(LOGIN_SERVICE, console["id"]):
                raise KeyringUnavailable("the keyring kept it (is it locked?)")
        except KeyringUnavailable as error:
            print(f"Could not remove the password from the keyring: {error}", file=sys.stderr)
    for field in ("loginUser", "loginStore", "loginPassword"):
        console.pop(field, None)
    return before


def load_sessions():
    try:
        with open(SESSIONS_PATH) as handle:
            sessions = load_json(handle)
        return sessions if isinstance(sessions, dict) else {}
    except (OSError, ValueError):
        return {}


def forget_session(console_id):
    with sessions_lock():
        sessions = load_sessions()
        if sessions.pop(console_id, None) is not None:
            write_json(SESSIONS_PATH, sessions)


def token_expiry(token):
    """When a UniFi OS session token (a JWT) runs out, by this machine's clock.

    The token's lifetime (exp - iat) counts from now, so a desktop clock that
    is off from the console's neither expires sessions early nor keeps dead
    ones. Without iat, exp itself; without either, an hour from now.
    """
    now = time.time()
    try:
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        if "iat" in claims:
            expires = now + float(claims["exp"]) - float(claims["iat"])
        else:
            expires = float(claims["exp"])
    except (IndexError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        return now + 3600
    # A console's numbers: nothing infinite, nothing beyond a week.
    if not math.isfinite(expires):
        return now + 3600
    return min(expires, now + 7 * 24 * 3600)


def event_kind(event):
    """What a Protect event saw, as one word for the timeline."""
    kind = event.get("type")
    if kind in SMART_EVENT_TYPES:
        seen = [t for t in smart_types(event) if t in RECORDING_KINDS]
        return seen[0] if seen else "motion"
    if kind == "ring":
        return "ring"
    if kind == "smartAudioDetect":
        return "audio"
    return "motion"


def clip_window(start, end, now=None):
    """The (start, end) seconds to export for an event: padded and capped.

    Event times come from the console's clock, so this machine's clock only
    bounds an event still in progress, and never ends a clip before it starts.
    """
    now = now or time.time()
    if not end:
        return start - CLIP_PAD, max(start + CLIP_PAD, min(now, start + CLIP_ONGOING_SECONDS))
    return start - CLIP_PAD, min(end, start + CLIP_MAX_SECONDS) + CLIP_PAD


def clip_deadline(seconds):
    """Seconds an export of a stretch that long may take, in step with it.

    Five times its length (a slow link to a remote site), at least two
    minutes and at most CLIP_DEADLINE: a console trickling a one-minute
    clip does not hold a worker for a quarter of an hour.
    """
    return int(min(CLIP_DEADLINE, max(120, seconds * 5)))


def mp4_boxes(file, size):
    """The kinds of the top-level boxes of an MP4 of size bytes, or None.

    None unless the file is boxes from its first byte to its last, each
    with a plain four-letter kind and a length that fits: what follows a
    movie, or is put in place of one, is not taken along.
    """
    at, kinds = 0, []
    while at < size:
        file.seek(at)
        head = file.read(16)
        if len(head) < 8:
            return None
        length, kind, least = int.from_bytes(head[:4], "big"), head[4:8], 8
        if length == 1:     # the length is the eight bytes after the kind
            if len(head) < 16:
                return None
            length, least = int.from_bytes(head[8:16], "big"), 16
        elif length == 0:   # to the end of the file
            length = size - at
        if length < least or at + length > size or not all(48 <= b < 123 or b == 32 for b in kind):
            return None
        kinds.append(kind)
        at += length
        if len(kinds) > 100000:
            return None
    return kinds


def ends_as_zip(file, size):
    """Whether the file ends the way a ZIP archive does.

    Readers of archives find a ZIP by the record at its end, wherever it
    starts: inside a box of an MP4 as well.
    """
    span = min(size, 22 + 65535)
    file.seek(size - span)
    tail = file.read(span)
    at = tail.find(b"PK\x05\x06")
    while at >= 0:
        if at + 22 <= span and at + 22 + int.from_bytes(tail[at + 20:at + 22], "little") == span:
            return True
        at = tail.find(b"PK\x05\x06", at + 1)
    return False


def is_mp4(file, size):
    """Whether what a console sent as a clip is an MP4, whole, and only that.

    The clip is handed to a player, and players decide for themselves what
    a file is: mpv opens one it does not know as a movie as an archive, and
    plays what a playlist inside names. So "it begins like an MP4" is not
    enough. The file must be MP4 boxes from end to end, the first of them
    ftyp, with the movie's own box (moov) among them, and must not end as
    a ZIP does.

    That is the shape only. What makes it safe to play is that the players
    this plugin starts read it as a movie or not at all: mpv is told so
    (--demuxer=lavf) and the panel's player is FFmpeg. A clip written
    where other players may find it is also opened by FFmpeg first
    (opens_as_movie).
    """
    if size < 1024:
        return False
    kinds = mp4_boxes(file, size)
    return bool(kinds) and kinds[0] == b"ftyp" and b"moov" in kinds and not ends_as_zip(file, size)


def need_ffprobe():
    """Before a save is begun: it would be refused at its end without ffprobe."""
    if not shutil.which("ffprobe"):
        raise ProtectError("a clip is checked with ffprobe before it is saved; install ffmpeg")


def opens_as_movie(file):
    """Whether FFmpeg, told it is an MP4, finds a video stream in the open file.

    For a clip that leaves the plugin's hands (saved to the videos folder,
    or written with -o), where any player may open it later and decide for
    itself what it is. The shape of the file (is_mp4) cannot settle that:
    a file can be MP4 boxes from end to end, hold no movie a player can
    read, and be an archive or a disc image as well, which a player then
    falls back to. One that FFmpeg reads as a movie is what such players
    take it for first. ffprobe does the reading, in a process of its own
    and within a time, on the descriptor (no name is looked up).
    """
    probe = shutil.which("ffprobe")
    if not probe:
        raise ProtectError("a clip is checked with ffprobe before it is saved; install ffmpeg")
    fd = file.fileno()
    try:
        code, out, _ = run_tool([probe, "-v", "error", "-protocol_whitelist", "file", "-f", "mov",
                                 "-select_streams", "v", "-show_entries", "stream=codec_type",
                                 "-of", "csv=p=0", f"/proc/self/fd/{fd}"], 30, keep=4096, pass_fds=[fd])
    except (ToolTimeout, OSError):
        return False
    return code == 0 and b"video" in out


class Stop:
    """Lets another thread end a request's work with a console: now, wherever it is.

    Every connection made for the request is shown to it (watch) before
    anything is sent, and all of them are cut when it is told to stop;
    the work also looks at `wanted` between its steps. `why` says whether
    the window cancelled it or its playhead moved on.
    """

    def __init__(self):
        self.wanted = False
        self.why = None
        self.conns = set()
        self.lock = threading.Lock()

    def watch(self, conn):
        with self.lock:
            self.conns.add(conn)
            wanted = self.wanted
        if wanted:
            conn.cut()

    def unwatch(self, conn):
        with self.lock:
            self.conns.discard(conn)

    def now(self, why="cancelled"):
        with self.lock:
            if not self.wanted:
                self.wanted, self.why = True, why
            conns = list(self.conns)
        for conn in conns:
            conn.cut()


# The Stop of the request a thread is working on, for the requests to a
# console made on the way (ProtectSession._send): set by the timeline
# server for its workers, and by an index for the threads it starts.
WORK = threading.local()


class Stopped(Exception):
    """Work for a console ended because nobody wants it any more."""


def clip_path(uid, start, end, quality):
    key = hashlib.sha256(f"{uid}|{start:.3f}|{end:.3f}|{quality}".encode()).hexdigest()[:24]
    return os.path.join(CLIPS_DIR, f"{key}.mp4")


def prune_clips(keep_path=None, room=0):
    """Oldest-used clips go first once there are too many or they take too much RAM.

    room: bytes to leave of CLIPS_MAX_BYTES, for a clip about to be fetched.
    """
    try:
        names = os.listdir(CLIPS_DIR)
    except FileNotFoundError:
        return
    # Downloads cut short leave a .part behind; one untouched for ten minutes
    # is not coming back.
    for name in names:
        path = os.path.join(CLIPS_DIR, name)
        try:
            if name.endswith(".part") and os.stat(path).st_mtime < time.time() - 600:
                os.remove(path)
        except FileNotFoundError:
            pass
    entries = [os.path.join(CLIPS_DIR, n) for n in names if n.endswith(".mp4")]
    entries.sort(key=lambda p: os.stat(p).st_mtime, reverse=True)
    total = 0
    for index, path in enumerate(entries):
        total += os.path.getsize(path)
        if path != keep_path and (index >= CLIPS_KEEP or total > CLIPS_MAX_BYTES - room):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


class ProtectSession:
    """Signed-in access to the recordings endpoints of one console."""

    def __new__(cls, console, config=None, fresh=False):
        if console.get("demo"):
            return DemoSession(console)
        return super().__new__(cls)

    def __init__(self, console, config=None, fresh=False):
        if not has_login(console):
            raise ProtectError("no login for recordings on this console; "
                               f"run `eld-unifi-protect login {console['id']}`")
        self.console = console
        self.host = console["host"]
        self.name, self.port = split_host(self.host)
        self.pin = console.get("certSha256")
        self.timeout = request_timeout(config)
        self._pool = _ConnPool(self.name, self.port, self.pin, maxsize=8)
        # A trial of new credentials (`login`) starts clean (no saved session,
        # no remembered failure) and writes nothing until `login` keeps it.
        self.persist = not fresh
        saved = None if fresh else load_sessions().get(console["id"])
        # Thumbnails are fetched four at a time through one session.
        self.lock = threading.Lock()
        # Once a sign-in fails, every later call fails with it, in this
        # process and, for LOGIN_RETRY_AFTER, in every other: UniFi OS
        # locks accounts out after a burst of failures. `login` clears it.
        self.login_error, self.login_rejected, self.session = None, False, None
        self.dead_tokens = set()     # sessions the console turned down
        rejected = None if fresh else load_rejected().get(console["id"])
        self.login_failed_at, self.login_wait = None, 0   # for a long-lived process (the timeline)
        if isinstance(rejected, dict) and "until" in rejected:
            # A failure that could not be written beside the sessions (the
            # runtime directory was full): kept here, for its while only.
            # Once that is over, or for another user, it is as if it were
            # not there: what follows is looked at as ever.
            until = rejected.get("until")
            held = (isinstance(until, (int, float)) and not isinstance(until, bool)
                    and rejected.get("user") == console.get("loginUser")
                    and 0 < until - time.time() <= LOGIN_RETRY_AFTER)
            held_error = str(rejected.get("error") or "sign-in failed") if held else None
            rejected = None
        else:
            held_error = None
        if held_error:
            self.login_error = held_error
        elif isinstance(rejected, dict) and rejected.get("user") == console.get("loginUser"):
            # A rejected password stays rejected, across reboots, until
            # `login` replaces it.
            self.login_error = str(rejected.get("error") or "the console rejected the login")
            self.login_rejected = True
        elif isinstance(saved, dict) and isinstance(saved.get("failed"), (int, float)):
            # Rate limiting and the like are retried after a while.
            wait = saved.get("wait")
            if isinstance(wait, bool) or not isinstance(wait, (int, float)) or not 0 < wait <= LOGIN_RETRY_AFTER:
                wait = LOGIN_RETRY_AFTER
            if 0 <= time.time() - saved["failed"] < wait:
                self.login_error = str(saved.get("error") or "sign-in failed")
        elif isinstance(saved, dict) and saved.get("token"):
            self.session = saved

    def close(self):
        self._pool.close()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def fail_login(self, message, rejected, wait=LOGIN_RETRY_AFTER):
        """Remember a failed sign-in for every helper process, then raise.

        Every sign-in that gave no session ends here, whatever the reason:
        the password is not sent again by this or any other helper until
        `login` (rejected) or for wait seconds (anything else).
        """
        self.login_error, self.login_rejected = message, bool(rejected)
        # Held by this process whatever becomes of the files below.
        self.login_failed_at, self.login_wait = time.monotonic(), wait
        if not self.persist:
            raise (LoginRejected if rejected else ProtectError)(message)
        try:
            with sessions_lock():
                if rejected:
                    set_rejected(self.console["id"], {"user": self.console.get("loginUser"),
                                                      "error": message, "at": time.time()})
                else:
                    try:
                        sessions = load_sessions()
                        sessions[self.console["id"]] = {"failed": time.time(), "error": message,
                                                        "rejected": rejected, "wait": wait}
                        write_json(SESSIONS_PATH, sessions)
                    except OSError:
                        # The runtime directory is full: on disk instead,
                        # so that other helpers hold back as well.
                        set_rejected(self.console["id"], {"user": self.console.get("loginUser"),
                                                          "error": message, "until": time.time() + wait})
        except (OSError, ProtectError):
            pass    # not written anywhere: this process still holds back
        raise (LoginRejected if rejected else ProtectError)(message)

    def _send(self, method, path, body=None, params=None, headers=None, timeout=None, deadline=60, stop=None):
        url = path + ("?" + urllib.parse.urlencode(params, doseq=True) if params else "")
        headers = dict(headers or {})
        payload = None
        if body is not None:
            payload = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if stop is None:
            stop = getattr(WORK, "stop", None)      # the request this thread works on
        began = time.monotonic()
        for attempt in range(2):
            # One deadline for both tries, by the clock: a retry on a fresh
            # connection is given what is left, never the whole again.
            left = deadline - (time.monotonic() - began)
            if attempt and left < RETRY_NEEDS:
                raise ProtectError(f"cannot reach {self.host}: no answer in time")
            conn, reused = self._pool.acquire(timeout or self.timeout, left, reusable=(method == "GET"))
            if stop:
                # Before anything is sent: a stop reaches the request while it
                # connects and while it waits for the console's first byte.
                stop.watch(conn)
                if stop.wanted:
                    stop.unwatch(conn)
                    conn.finish()
                    raise Stopped()
            try:
                conn.request(method, url, body=payload, headers=headers)
                return conn, conn.getresponse()
            except ProtectError:
                if stop:
                    stop.unwatch(conn)
                conn.finish()
                raise
            except (OSError, http.client.HTTPException) as error:
                expired = conn._expired
                if stop:
                    stop.unwatch(conn)
                conn.finish()
                if reused and method == "GET" and attempt == 0 and not expired and not (stop and stop.wanted):
                    continue
                # Exception text can quote the console (a bad status line).
                raise ProtectError(f"cannot reach {self.host}: {clean_text(str(error), 'no answer', 200)}")

    def login(self, within=60):
        """Sign in, in at most `within` seconds (of the request it is for)."""
        password = login_password(self.console)
        if not password:
            raise ProtectError("the login password is missing; run `eld-unifi-protect login` again")
        try:
            # Never stopped midway (stop=False): a sign-in cut short would
            # count as one that failed, and hold the next one back.
            conn, response = self._send("POST", "/api/auth/login", body={
                "username": self.console["loginUser"], "password": password,
                "rememberMe": False, "token": ""}, deadline=max(1.0, min(60.0, within)), stop=False)
            try:
                data = read_body(response, 64 * 1024)
                cookies = response.headers.get_all("Set-Cookie") or []
            finally:
                conn.finish()
        except ProtectError as error:
            # No answer, or half of one: the password may have gone out all
            # the same, so it is not sent again at once.
            self.fail_login(str(error), rejected=False, wait=LOGIN_UNANSWERED_WAIT)
        status = response.status
        if status == 429:
            self.fail_login("the console is limiting sign-ins after failed attempts; wait a few minutes",
                            rejected=False)
        if 400 <= status < 500:
            # The password or the account is what is wrong: asking again
            # the same way changes nothing, so it waits for `login`. Any
            # other answer (a console restarting says many things) waits
            # a while, below.
            if status == 499 or b"MFA" in data or b"2fa" in data.lower():
                self.fail_login("this account signs in with two-factor authentication; "
                                "use a local account (Restrict to local access only)", rejected=True)
            if status in (401, 403):
                self.fail_login("the console rejected the username or password", rejected=True)
        if status != 200:
            self.fail_login(f"sign-in failed: HTTP {status}", rejected=False)
        token = next((c.split(";", 1)[0].split("=", 1)[1] for c in cookies
                      if c.startswith("TOKEN=")), "")
        if not token:
            self.fail_login("the console signed in but sent no session cookie", rejected=False)
        if token_expiry(token) < time.time() + 120:
            # One that has all but run out would be replaced at the next
            # request, and the next: a sign-in each time.
            self.fail_login("the console gave a session that has already run out", rejected=False)
        self.session = {"token": token, "expires": token_expiry(token),
                        "user": self.console.get("loginUser"),
                        "csrf": response.headers.get("X-Updated-CSRF-Token")
                                or response.headers.get("X-CSRF-Token") or ""}
        if self.persist:
            # Still this console's login? `logout` may have run meanwhile; a
            # session it can no longer see must not outlive it.
            with sessions_lock():
                current = next((c for c in (load_config(keys=False) or {"consoles": []})["consoles"]
                                if c["id"] == self.console["id"]), None)
                kept = bool(current) and current.get("loginUser") == self.console.get("loginUser")
                saved = load_sessions().get(self.console["id"]) if kept else None
                # Another helper signed in meanwhile: keep its session (one
                # session per console), and sign this one out.
                theirs = (isinstance(saved, dict) and saved.get("token")
                          and saved.get("user") == self.console.get("loginUser")
                          and saved.get("token") not in self.dead_tokens
                          and saved.get("expires", 0) > time.time() + 60)
                if kept and not theirs:
                    restore_session(self.console["id"], self.session)
                    # Signed in: no failure of an earlier try stays on record.
                    try:
                        set_rejected(self.console["id"], None)
                    except OSError:
                        pass
            if not kept:
                self.logout()
                self.session = None
                raise ProtectError("the recordings login was removed meanwhile")
            if theirs:
                self.logout()
                self.session = saved

    def logout(self):
        """End the saved session on the console too; best effort."""
        """End the session on the console; True if the console confirmed it."""
        session = self.session
        if not session or not session.get("token"):
            return False
        headers = {"Cookie": f"TOKEN={session['token']}"}
        if session.get("csrf"):
            headers["X-CSRF-Token"] = session["csrf"]
        try:
            conn, response = self._send("POST", "/api/auth/logout", body={}, headers=headers, stop=False)
            conn.finish()
            return 200 <= response.status < 300
        except ProtectError:
            return False

    def open(self, path, params=None, timeout=None, deadline=60, stop=None):
        """GET a recordings endpoint; returns (conn, response) with status 200.

        Signs in when there is no session or it has run out, and once more if
        the console turns the saved one down. Never retries a failed sign-in:
        UniFi OS locks accounts out after a burst of those.

        deadline is for all of it, by the clock: a sign-in on the way and a
        second try are given what is left of it, not the whole again. A
        sign-in is not begun with less than LOGIN_NEEDS seconds left.
        """
        started = time.monotonic()

        def left():
            return max(1.0, deadline - (time.monotonic() - started))
        for attempt in range(2):
            with self.lock:
                if self.login_error:
                    raise (LoginRejected if self.login_rejected else ProtectError)(self.login_error)
                fresh = False
                if not self.session or self.session.get("expires", 0) < time.time() + 60:
                    if deadline - (time.monotonic() - started) < LOGIN_NEEDS:
                        # Too little of the request's time is left to sign
                        # in: the password is not sent only to be cut off,
                        # which would count as a sign-in that failed.
                        raise ProtectError("the console was too slow to answer; try again")
                    try:
                        self.login(within=left())
                    except ProtectError as error:
                        self.login_error = str(error)
                        self.login_rejected = self.login_rejected or isinstance(error, LoginRejected)
                        if self.login_failed_at is None:
                            self.login_failed_at, self.login_wait = time.monotonic(), LOGIN_UNANSWERED_WAIT
                        raise
                    fresh = True    # signed in for this very request
                session = self.session
            headers = {"Cookie": f"TOKEN={session['token']}", "Accept": "*/*"}
            if session.get("csrf"):
                headers["X-CSRF-Token"] = session["csrf"]
            active_stop = getattr(WORK, "stop", None) if stop is None else stop
            conn, response = self._send("GET", PRIVATE_API + path, params=params,
                                        headers=headers, timeout=timeout, deadline=left(), stop=stop)
            if response.status == 401 and attempt == 0 and not fresh:
                # A saved session the console no longer knows: once more,
                # signed in anew.
                if active_stop:
                    active_stop.unwatch(conn)
                conn.finish()
                self.dead_tokens.add(session.get("token"))   # never "theirs" again
                with self.lock:
                    # Another thread may have signed in again already.
                    if self.session is session:
                        self.session = None
                continue
            if response.status == 200:
                return conn, response
            try:
                detail = clean_text(read_body(response, 64 * 1024)[:200].decode(errors="replace"), "", 200)
            except (ProtectError, OSError, http.client.HTTPException):
                detail = ""
            if active_stop:
                active_stop.unwatch(conn)
            conn.finish()
            if response.status == 401:
                # The session it gave a moment ago, turned down: signing in
                # for every request would send the password without end.
                with self.lock:
                    if self.session is session:
                        self.session = None
                self.fail_login("the console turns down the session it has just given; "
                                "signing in again in a while", rejected=False)
            if response.status in (401, 403):
                raise ProtectError("this account may not view recordings; give it a Protect role "
                                   "that can (View Only or higher)")
            if response.status == 404:
                raise NotFound("not found: the recordings endpoint may have changed in this "
                               "Protect version")
            raise ProtectError(f"HTTP {response.status} from console: {detail}")
        raise ProtectError("the console keeps refusing the session")

    def get(self, path, params=None, limit=JSON_MAX_BYTES):
        stop = getattr(WORK, "stop", None)
        conn, response = self.open(path, params)
        ok = False
        try:
            data = read_body(response, limit)
            ok = True
            return data
        finally:
            if stop:
                stop.unwatch(conn)
            if ok and not (stop and stop.wanted):
                self._pool.release(conn, response)
            else:
                conn.finish()

    def events(self, camera_id, since, until, motion=False, limit=100):
        """Events newest first; camera_id None lists every camera's."""
        types = ["smartDetectZone", "smartDetectLine", "smartDetectLoiter", "ring"]
        if motion:
            types.append("motion")
        params = {"start": int(since * 1000), "end": int(until * 1000), "limit": limit,
                  "orderDirection": "DESC", "withoutDescriptions": "true", "types": types}
        if camera_id:
            params["cameras"] = camera_id
        try:
            # Sized to what was asked for: a hundred events are not megabytes.
            raw = parse_json(self.get("/events", params=params,
                                      limit=min(JSON_MAX_BYTES, 256 * 1024 + limit * 6 * 1024)))
        except (ValueError, RecursionError):
            raise ProtectError("console sent an unreadable event list")
        events = []
        for event in raw if isinstance(raw, list) else []:
            if not isinstance(event, dict):
                continue
            event_id = str(event.get("id") or "")
            start = event_time(event.get("start"))
            # The filter is applied here too: the console's own may change.
            if (not EVENT_ID.fullmatch(event_id) or start is None
                    or (camera_id and event.get("camera") not in (None, camera_id))
                    or event.get("type") not in types):
                continue
            events.append({"id": event_id, "kind": event_kind(event), "start": start,
                           "end": event_time(event.get("end")),
                           "score": event.get("score") if isinstance(event.get("score"), int) else None})
        return sorted(events, key=lambda e: e["start"], reverse=True)[:limit]

    def thumbnail(self, event_id):
        # A w=320 JPEG is tens of KB; nothing bigger is kept in memory.
        data = self.get(f"/events/{event_id}/thumbnail", params={"w": 320}, limit=THUMBNAIL_MAX_BYTES)
        if not is_complete_jpeg(data):
            raise ProtectError("console sent no thumbnail")
        return data

    def still(self, camera_id, at, quality):
        """One frame of the recording at a time (seconds), as a JPEG."""
        try:
            data = self.get(f"/cameras/{camera_id}/recording-snapshot", params={
                "ts": int(at * 1000), "w": 640, "channel": CLIP_CHANNELS[quality]},
                limit=STILL_MAX_BYTES)
        except NotFound:
            # What the console answers for a time it has no footage of.
            raise NoFootage("the console has no picture for that time")
        if not is_complete_jpeg(data):
            raise NoFootage("the console sent no picture for that time")
        return data

    def recording_modes(self):
        """How each camera records: {camera id: {"coverage", "from"}}.

        coverage is "always", "events" (around motion and detections only),
        "never" or "unknown" (a schedule, say); from is the oldest footage
        the console holds, in seconds, or None.
        """
        try:
            raw = parse_json(self.get("/cameras", limit=2 * JSON_MAX_BYTES))
        except (ValueError, RecursionError):
            raise ProtectError("console sent an unreadable camera list")
        modes = {}
        for camera in raw if isinstance(raw, list) else []:
            if not isinstance(camera, dict) or not CAMERA_ID.fullmatch(str(camera.get("id") or "")):
                continue
            settings = camera.get("recordingSettings")
            mode = settings.get("mode") if isinstance(settings, dict) else None
            mode = mode if isinstance(mode, str) else None
            stats = camera.get("stats")
            video = stats.get("video") if isinstance(stats, dict) else None
            oldest = event_time(video.get("recordingStart")) if isinstance(video, dict) else None
            modes[camera["id"]] = {"coverage": RECORDING_MODES.get(mode, "unknown"), "from": oldest}
        return modes

    def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
               dir_fd=None, stop=None, others=None):
        """Write the recording between two times (seconds) to path as MP4; returns the path it has.

        others: names to take should path be there by the end (NewFile).

        limit: the most bytes to write; the default is for clips kept in
        memory (the runtime dir). spend: called with each chunk's size
        before it is written, to raise when a shared budget runs out.
        deadline: seconds for the whole of it; by default in step with
        the stretch asked for (clip_deadline).
        dir_fd: the open folder path is in, to write there by that and
        not by the folder's name; without it the clip is kept in memory,
        and written only while the runtime directory has room.
        stop: a Stop, by which another thread ends the export (Stopped).
        """
        try:
            conn, response = self.open("/video/export", params={
                "camera": camera_id, "start": int(start * 1000), "end": int(end * 1000),
                "channel": CLIP_CHANNELS[quality]}, timeout=120,
                deadline=deadline or clip_deadline(end - start), stop=stop)
        except NotFound:
            # What the console answers for a time it has no footage of.
            raise NoFootage("the console has no video for that time; is the camera recording it?")
        except ProtectError:
            if stop is not None and stop.wanted:    # cut while connecting or waiting
                raise Stopped()
            raise
        written = 0
        room_credit = 0
        check_step = 1 << 20
        try:
            with NewFile(path, dir_fd, others) as new:
                out = new.file
                while True:
                    # What has arrived, not a full buffer: a console that
                    # trickles is noticed, and stopped, at each piece.
                    chunk = response.read1(256 * 1024)
                    if stop is not None and stop.wanted:
                        raise Stopped()
                    if not chunk:
                        break
                    n = len(chunk)
                    written += n
                    if written > (limit or CLIP_MAX_BYTES):
                        raise ClipTooLarge("the clip is too large to keep in memory; try a lower quality")
                    if spend:
                        spend(n)
                    if dir_fd is None:
                        if n > room_credit:
                            ask = max(n, check_step)
                            runtime_room(ask)
                            room_credit = ask
                        room_credit -= n
                    try:
                        out.write(chunk)
                    except OSError as error:
                        # Ours, not the console's: a full disk, say.
                        raise ProtectError(f"cannot write the clip: {error.strerror or error}")
                if response.length:
                    raise ProtectError("the console stopped sending the clip partway; try again")
                # Anything but a whole MP4 is an error page, or worse.
                out.flush()
                if not is_mp4(out, written):
                    raise NoFootage("the console sent no video for that time; "
                                    "is the camera recording it?")
                # Saved where any player may open it: a movie to FFmpeg, too.
                if dir_fd is not None and not opens_as_movie(out):
                    raise ProtectError("what the console sent is not a movie a player can read; not saved")
                # The last moment it can be called off: once it has its
                # name it is kept, and answered as saved.
                if stop is not None and stop.wanted:
                    raise Stopped()
                new.publish()
                return os.path.join(os.path.dirname(path), new.name) if dir_fd is not None else path
        except http.client.HTTPException:
            if stop is not None and stop.wanted:
                raise Stopped()
            raise ProtectError("the console stopped sending the clip partway; try again")
        except OSError as error:
            if stop is not None and stop.wanted:
                raise Stopped()
            if error.filename is None:   # the connection, not a file
                raise ProtectError("the console stopped sending the clip partway; try again")
            raise ProtectError(f"cannot save the clip: {error}")
        finally:
            if stop is not None:
                stop.unwatch(conn)
            conn.finish()


class DemoSession:
    """Recordings for demo mode: made-up events, clips cut from the demo video."""

    def __init__(self, console):
        self.console = console

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    def logout(self):
        return True

    def events(self, camera_id, since, until, motion=False, limit=100):
        slug = next((s for _, s, _, _ in DEMO_CAMERAS if demo_camera_id(s) == camera_id), "")
        rng = random.Random(slug)
        kinds = ["person", "vehicle", "person", "animal", "ring" if slug == "front-door" else "person"]
        # Counted back from the top of the hour, so that the events stay
        # where they are from one listing to the next.
        events, at = [], until - until % 3600 - rng.uniform(120, 900)
        while at > since and len(events) < 14:
            length = rng.uniform(6, 48)
            events.append({"id": f"demo{len(events)}{(camera_id or '')[:8]}", "kind": rng.choice(kinds),
                           "start": at, "end": at + length, "score": rng.randint(70, 98)})
            at -= rng.uniform(900, 7200)
        if motion:
            events.append({"id": f"demom{(camera_id or '')[:8]}", "kind": "motion",
                           "start": until - until % 3600 - 1800,
                           "end": until - until % 3600 - 1790, "score": None})
            events.sort(key=lambda e: e["start"], reverse=True)
        return events

    def still(self, camera_id, at, quality):
        with open(os.path.join(DEMO_DIR, f"{camera_id}.jpg"), "rb") as handle:
            return handle.read()

    def recording_modes(self):
        return {demo_camera_id(slug): {"coverage": "events" if slug in DEMO_EVENTS_ONLY else "always",
                                       "from": time.time() - 30 * 86400}
                for _, slug, _, _ in DEMO_CAMERAS}

    def footage(self, camera_id, start, end):
        """Cameras that record detections only have footage around those.

        For the timeline, to show its gaps; `clip` plays any demo event.
        """
        if camera_id not in [demo_camera_id(s) for s in DEMO_EVENTS_ONLY]:
            return
        now = time.time()
        for event in self.events(camera_id, now - 86400, now, motion=True):
            if event["start"] - TIMELINE_EVENT_PAD < end and (event["end"] or now) + TIMELINE_EVENT_PAD > start:
                return
        raise NoFootage("the console sent no video for that time; is the camera recording it?")

    def thumbnail(self, event_id):
        camera = next(demo_camera_id(s) for _, s, _, _ in DEMO_CAMERAS if demo_camera_id(s)[:8] in event_id)
        with open(os.path.join(DEMO_DIR, f"{camera}.jpg"), "rb") as handle:
            return handle.read()

    def export(self, camera_id, start, end, quality, path, limit=None, spend=None, deadline=None,
               dir_fd=None, stop=None, others=None):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise ProtectError("demo mode needs ffmpeg")
        try:
            if dir_fd is None:
                runtime_room(16 * 1024 * 1024)      # the demo clip is a few MB
            with NewFile(path, dir_fd, others) as new:
                # Into the file already open, by its descriptor: ffmpeg is
                # given no name in the folder to write to.
                fd = new.file.fileno()
                run_media([ffmpeg, "-y", "-loglevel", "error", "-i", os.path.join(DEMO_DIR, f"{camera_id}.mp4"),
                           "-t", f"{min(end - start, 59):.1f}", "-c", "copy", "-f", "mp4",
                           f"/proc/self/fd/{fd}"], "the demo clip", timeout=60, pass_fds=[fd])
                new.publish()
                return os.path.join(os.path.dirname(path), new.name) if dir_fd is not None else path
        except OSError as error:
            raise ProtectError(f"cannot save the clip: {error}")


def recordings_for(config, uid, hours=24, motion=False):
    """The camera's recent events, with thumbnails on disk, for the panel."""
    client_console = None
    console_id, _, camera_id = uid.partition("_")
    for console in config["consoles"]:
        if console["id"] == console_id:
            client_console = console
    if client_console is None or not CAMERA_ID.fullmatch(camera_id):
        raise ProtectError(f"no camera {uid!r}")
    result = {"uid": uid, "console": console_id, "consoleName": client_console["name"]}
    if not has_login(client_console):
        return dict(result, needsLogin=True, events=[])
    session = ProtectSession(client_console, config)
    try:
        now = time.time()
        try:
            events = session.events(camera_id, now - hours * 3600, now, motion=motion)
        except LoginRejected as error:
            # The password changed, say: ask for it again rather than retry.
            return dict(result, needsLogin=True, loginError=str(error), events=[])
        folder = os.path.join(RECORDINGS_DIR, uid)
        os.makedirs(folder, mode=0o700, exist_ok=True)
        os.utime(folder)
        # Only the most recently viewed cameras keep thumbnails (memory is RAM);
        # pruned before as well as after, so stopped listings cannot pile up.
        prune_recordings(keep=folder)
        # Thumbnails no listed event needs go first, so listings that were
        # stopped midway cannot pile up in the folder.
        wanted = {e["id"] + ".jpg" for e in events}
        for name in os.listdir(folder):
            path = os.path.join(folder, name)
            try:
                # Another listing's file in flight stays, unless it is long dead.
                if name not in wanted and (".tmp." not in name or os.stat(path).st_mtime < time.time() - 300):
                    os.remove(path)
            except FileNotFoundError:
                pass
        budget = {"left": THUMBNAILS_BUDGET}
        budget_lock = threading.Lock()

        def thumb(event):
            path = os.path.join(folder, event["id"] + ".jpg")
            if not os.path.exists(path):
                try:
                    data = session.thumbnail(event["id"])
                    with budget_lock:
                        if len(data) > budget["left"]:
                            return dict(event, thumb="")
                        budget["left"] -= len(data)
                    write_atomic(path, data, cache=True)
                except (ProtectError, OSError):
                    return dict(event, thumb="")
            return dict(event, thumb=path)

        with ThreadPoolExecutor(max_workers=6) as pool:
            events = list(pool.map(thumb, events))
        prune_recordings(keep=folder)
        return dict(result, events=events)
    finally:
        close = getattr(session, "close", None)
        if close:
            close()


def prune_recordings(keep):
    """Keep thumbnails for RECORDINGS_KEEP_CAMERAS cameras, keep always among them."""
    try:
        folders = [os.path.join(RECORDINGS_DIR, n) for n in os.listdir(RECORDINGS_DIR)]
        folders = sorted((f for f in folders if f != keep),
                         key=lambda f: os.stat(f).st_mtime, reverse=True)
        for old in folders[RECORDINGS_KEEP_CAMERAS - 1:]:
            shutil.rmtree(old, ignore_errors=True)
    except OSError:
        pass


def fetch_clip(config, uid, start, end, quality):
    """Export (or reuse) the clip for an event; returns its path and real span."""
    console_id, _, camera_id = uid.partition("_")
    console = next((c for c in config["consoles"] if c["id"] == console_id), None)
    if console is None or not CAMERA_ID.fullmatch(camera_id):
        raise ProtectError(f"no camera {uid!r}")
    clip_start, clip_end = clip_window(start, end)
    path = clip_path(uid, clip_start, clip_end, quality)
    if os.path.exists(path):
        os.utime(path)   # most recently used: last to be pruned
    else:
        os.makedirs(CLIPS_DIR, mode=0o700, exist_ok=True)
        # Room first: what is kept and what arrives stay within the cap
        # together, not only once the new clip is whole.
        prune_clips(room=CLIP_MAX_BYTES)
        session = ProtectSession(console, config)
        try:
            session.export(camera_id, clip_start, clip_end, quality, path)
        finally:
            close = getattr(session, "close", None)
            if close:
                close()
    prune_clips(keep_path=path)
    return {"path": path, "start": clip_start, "end": clip_end}


# ---- timeline ----
#
# The timeline window scrubs through recordings: still frames while the
# playhead is dragged, then clips a minute long from where it is let go. It
# asks for them over a pipe (`timeline-serve`), since a helper process per
# picture would spend longer starting up than fetching.
TIMELINE_DIR = os.path.join(RUNTIME_DIR, "timeline")
TIMELINE_HOURS = 24
TIMELINE_EVENTS = 1000          # per camera
TIMELINE_EVENT_PAD = 10         # seconds a detections-only camera records either side
TIMELINE_CLIP_SECONDS = 60      # the longest stretch one request may export (the window's minute)
TIMELINE_CLIP_MAX_BYTES = 200 * 1024 * 1024     # one clip; a minute of 4K is about 50 MB
TIMELINE_FETCHING_MAX_BYTES = 300 * 1024 * 1024  # all clips being fetched at once
TIMELINE_FETCH_ROOM = 32 * 1024 * 1024          # what must be free of that to start another
TIMELINE_FETCH_SHARE_MIN = 96 * 1024 * 1024     # the least one console's part of it is
# A saved clip may be 2 GB over a slow link (a remote site): an hour for it.
SAVED_CLIP_DEADLINE = 3600
TIMELINE_CLIPS_KEEP = 80
TIMELINE_CLIPS_MAX_BYTES = 500 * 1024 * 1024   # clips live in RAM (the runtime dir)
# Per console, so that one slow to answer holds up nobody else's: the
# threads for each kind of request, and the requests running or waiting
# their turn. The window asks for a few per camera shown; past this it is
# told to ask again in a moment.
TIMELINE_WORKERS = {"clip": 4, "save": 1, "other": 4}
TIMELINE_WAITING = {"clip": 48, "save": 2, "other": 64}
TIMELINE_CONSOLES = 32          # consoles one window is served for
TIMELINE_LINE = 64 * 1024       # bytes in one request
TIMELINE_REPLY = 2 * 1024 * 1024    # and in one answer
TIMELINE_INDEX_EVENTS = 16000   # in one answer, shared among its cameras
TIMELINE_INDEX_SECONDS = 180    # in which a console's cameras are begun, for one answer
# Stills, all of them together: for the cameras shown, two each.
TIMELINE_STILLS_BYTES = 96 * 1024 * 1024
TIMELINE_STILLS_KEPT = 160      # (camera, slot) pairs
TIMELINE_SLOT = re.compile(r"[a-z]{1,8}")
SAVED_CLIP_SECONDS = 600        # the longest stretch saved as one file
SAVED_CLIP_MAX_BYTES = 2 * 1024 ** 3
SAVED_CLIPS_FOLDER = "UniFi Protect"    # inside the videos folder


def timeline_target(config, uid):
    """The console and camera id behind a uid; a ProtectError for any other."""
    console_id, _, camera_id = str(uid).partition("_")
    console = next((c for c in config["consoles"] if c["id"] == console_id), None)
    if console is None or not CAMERA_ID.fullmatch(camera_id):
        raise ProtectError(f"no camera {uid!r}")
    return console, camera_id


def timeline_index(config, uids, hours=TIMELINE_HOURS, session_for=None, events=TIMELINE_EVENTS,
                   stop=None, seconds=None):
    """Per camera: where footage exists and what was detected, for the lanes.

    session_for gives the signed-in session of a console; the server passes
    its own, so that everything it fetches shares one sign-in per console.
    events: the most events listed per camera, newest first.
    stop: a Stop for the requests made on the way, in whichever thread.
    seconds: the time in which a camera's events are still begun
    (TIMELINE_INDEX_SECONDS); a camera not reached by then says so, and
    the whole of it ends within that and one request more.
    """
    begin_by = time.monotonic() + (TIMELINE_INDEX_SECONDS if seconds is None else seconds)
    owned_sessions = session_for is None
    session_for = session_for or (lambda console: ProtectSession(console, config))
    now = time.time()
    by_console = {}
    for uid in uids:
        try:
            console, camera_id = timeline_target(config, uid)
        except ProtectError:
            continue
        by_console.setdefault(console["id"], (console, []))[1].append((uid, camera_id))
    cameras = {}

    def one_console(entry):
        WORK.stop = stop
        console, wanted = entry
        if not has_login(console):
            return {uid: {"needsLogin": True, "console": console["id"], "events": []} for uid, _ in wanted}
        session = None
        try:
            session = session_for(console)
            modes = session.recording_modes()

            def one_camera(pair):
                WORK.stop = stop
                uid, camera_id = pair
                mode = modes.get(camera_id) or {"coverage": "unknown", "from": None}
                if time.monotonic() > begin_by:
                    return uid, dict(mode, console=console["id"], events=[],
                                     error="the console was too slow to answer for every camera")
                found = session.events(camera_id, now - hours * 3600, now, motion=True, limit=events)
                return uid, dict(mode, console=console["id"],
                                 events=[{"kind": e["kind"], "start": e["start"], "end": e["end"]}
                                         for e in found])

            with ThreadPoolExecutor(max_workers=4) as pool:
                return dict(pool.map(one_camera, wanted))
        except LoginRejected as error:
            return {uid: {"needsLogin": True, "loginError": str(error), "console": console["id"],
                          "events": []} for uid, _ in wanted}
        except ProtectError as error:
            return {uid: {"error": str(error), "console": console["id"], "events": []}
                    for uid, _ in wanted}
        finally:
            if owned_sessions and session is not None:
                close = getattr(session, "close", None)
                if close:
                    close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        for result in pool.map(one_console, by_console.values()):
            cameras.update(result)
    return {"cameras": cameras, "at": now, "hours": hours}


def timeline_clip_path(folder, uid, start, end, quality):
    key = hashlib.sha256(f"{uid}|{start:.3f}|{end:.3f}|{quality}".encode()).hexdigest()[:24]
    return os.path.join(folder, "clips", f"{key}.mp4")


def prune_timeline_clips(folder, keep_path=None):
    """Least recently used clips go once there are too many or they fill too much RAM."""
    folder = os.path.join(folder, "clips")
    entries = []
    for name in os.listdir(folder) if os.path.isdir(folder) else []:
        path = os.path.join(folder, name)
        try:
            stat = os.stat(path)
            if name.endswith(".part"):
                if stat.st_mtime < time.time() - 600:
                    os.remove(path)
            elif name.endswith(".mp4"):
                entries.append((stat.st_mtime, stat.st_size, path))
        except FileNotFoundError:
            pass
    total = 0
    for index, (_, size, path) in enumerate(sorted(entries, reverse=True)):
        total += size
        if path != keep_path and (index >= TIMELINE_CLIPS_KEEP or total > TIMELINE_CLIPS_MAX_BYTES):
            try:
                os.remove(path)
            except FileNotFoundError:
                pass


def videos_dir():
    """The user's videos folder (XDG user dirs), else ~/Videos."""
    home = os.path.expanduser("~")
    listed = os.path.join(os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config"), "user-dirs.dirs")
    try:
        with open(listed, encoding="utf-8", errors="replace") as handle:
            lines = handle.read(65536).splitlines()
    except OSError:
        lines = []
    for line in lines:
        match = re.fullmatch(r'\s*XDG_VIDEOS_DIR="(\$HOME/|/)([^"$`\\\0]*)"\s*', line)
        if match:
            path = os.path.normpath(os.path.join(home if match.group(1) != "/" else "/", match.group(2)))
            # Unset, it is written as the home folder itself.
            if path not in (home, "/"):
                return path
    return os.path.join(home, "Videos")


class NewFile:
    """A file written under a name of its own, then given its real one.

    The file stays open from its first byte until it has its name, which
    it is given through its descriptor, and the name is then checked to be
    that very file: what is at the path is what was written, not something
    put there in between. In a folder, when
    dir_fd is its open descriptor: nothing is then looked up by the
    folder's own name, which could have come to mean another.
    """

    def __init__(self, path, dir_fd=None, others=None):
        """others: names to take in turn should the first be there by then;
        given them, the file never replaces one that exists (a saved clip)."""
        self.dir_fd = dir_fd
        self.others = others
        self.name = path if dir_fd is None else os.path.basename(path)
        # Its own name: two writers of one path must not share a file.
        self.partial = f"{self.name}.{os.getpid()}.{secrets.token_hex(4)}.part"
        self.file = None

    def __enter__(self):
        # A new file of its own, never one planted there or a link.
        fd = os.open(self.partial, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
                     dir_fd=self.dir_fd)
        self.file = open(fd, "w+b")
        return self

    def named(self, name):
        """Whether name is, right now, the file being written."""
        try:
            there = os.stat(name, dir_fd=self.dir_fd, follow_symlinks=False)
        except OSError:
            return False
        mine = os.fstat(self.file.fileno())
        return (there.st_dev, there.st_ino) == (mine.st_dev, mine.st_ino)

    def publish(self):
        self.file.flush()
        if self.others is not None:
            return self.publish_new()
        try:
            # The open file itself is given the name, through its
            # descriptor: no name is looked up to find what to publish.
            os.link(f"/proc/self/fd/{self.file.fileno()}", self.name, dst_dir_fd=self.dir_fd)
        except OSError:
            # The name is taken (a clip fetched again), or the filesystem
            # has no hard links (FAT): renamed there, if still this file.
            if not self.named(self.partial):
                raise ProtectError("cannot save: the file was changed while it was written")
            os.rename(self.partial, self.name, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd)
        if not self.named(self.name):
            raise ProtectError("cannot save: the file was changed while it was written")

    def publish_new(self):
        """Give the file a name nothing has, of self.name and then self.others."""
        for name in [self.name, *self.others]:
            try:
                os.link(f"/proc/self/fd/{self.file.fileno()}", name, dst_dir_fd=self.dir_fd)
            except FileExistsError:
                continue    # taken since it was chosen (another process): the next
            except OSError:
                # No hard links here (FAT): renamed, to a name nothing has.
                try:
                    os.stat(name, dir_fd=self.dir_fd, follow_symlinks=False)
                    continue
                except FileNotFoundError:
                    pass
                if not self.named(self.partial):
                    raise ProtectError("cannot save: the file was changed while it was written")
                os.rename(self.partial, name, src_dir_fd=self.dir_fd, dst_dir_fd=self.dir_fd)
            self.name = name
            if not self.named(name):
                raise ProtectError("cannot save: the file was changed while it was written")
            return
        raise ProtectError("that moment has been saved too many times; clear some out first")

    def __exit__(self, *exc):
        # What is left of it when it was not given its name; only if the
        # name is still this file's.
        try:
            if self.named(self.partial):
                os.unlink(self.partial, dir_fd=self.dir_fd)
        except OSError:
            pass
        finally:
            self.file.close()
        return False


SAVED_CLIP_PARTIAL = re.compile(r".+\.mp4\.(\d+)\.[0-9a-f]{8}\.part")


PRIVATE_FOLDER_LINKS = 16    # links followed on the way to a folder


def open_private_folder(folder, what="save to", make=True):
    """Open a folder files can be written to that nobody else can swap.

    Returns its path and an open descriptor of it; files are written by
    the descriptor, so the folder that was checked is the one written to.

    The path returned is what the user is told, so it has to keep meaning
    that folder. The way there is walked from the root one folder at a
    time, each opened inside the one before and never by its path. Every
    folder passed through must be the user's or root's, and not one where
    a group or anybody could rename what is in it; only the user and root
    can then put something else under any part of the path. Nothing is
    looked up, made or followed in a folder before that folder has been
    checked:

    - a folder that is missing is made (for the user alone) inside the
      checked one, unless make is false; should the walk then be refused
      further on, what it made is removed again;
    - a link is followed only if it is the user's or root's, by reading
      it and walking where it points by the same rules (the videos folder
      may be a link to another drive). A link someone else put there is
      refused: it would choose where the files go.

    The path returned is the one walked, with no link in it.

    The folder itself must be the user's own and writable by nobody else:
    whoever can write there could swap what is saved. That is every folder
    on a drive mounted without permissions (umask=000 or 002): such a
    drive has to be mounted for its user alone.
    """
    me = os.getuid()
    asked = os.path.abspath(folder)
    todo = [part for part in asked.split("/") if part]
    done, links = [], 0
    made = []   # (descriptor of the folder, name made in it)
    fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)

    def from_root():
        nonlocal fd
        os.close(fd)
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        del done[:]
    try:
        while todo:
            above = "/" + "/".join(done)
            info = os.fstat(fd)
            shared = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH) and not info.st_mode & stat.S_ISVTX
            if info.st_uid not in (me, 0) or shared:
                raise ProtectError(f"cannot {what} {asked}: others may rename things in {above}, "
                                   "a folder it is in, or that folder is someone else's")
            part = todo.pop(0)
            if part == "..":    # in a link's target: up one, walked again from the root
                todo[:0] = done[:-1]
                from_root()
                continue
            try:
                try:
                    below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                except FileNotFoundError:
                    if not make:
                        raise ProtectError(f"cannot {what} {asked}: there is no folder "
                                           f"{os.path.join(above, part)}")
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                        made.append((os.dup(fd), part))
                    except FileExistsError:
                        pass
                    below = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
            except OSError as error:
                if error.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise ProtectError(f"cannot {what} {asked}: {error.strerror or error}")
                # Whose it is and where it points are read from one and the
                # same thing: the link is opened as itself, then asked both.
                target = None
                try:
                    at = os.open(part, os.O_PATH | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
                    try:
                        link = os.fstat(at)
                        if stat.S_ISLNK(link.st_mode):
                            target = os.readlink("", dir_fd=at)
                    finally:
                        os.close(at)
                except OSError:
                    target = None
                links += 1
                if target is None or link.st_uid not in (me, 0) or links > PRIVATE_FOLDER_LINKS:
                    raise ProtectError(f"cannot {what} {asked}: {os.path.join(above, part)} is a link "
                                       "that is not yours, or not a folder")
                todo[:0] = [piece for piece in target.split("/") if piece and piece != "."]
                if target.startswith("/"):
                    from_root()
                continue
            os.close(fd)
            fd = below
            done.append(part)
        real = "/" + "/".join(done)
        info = os.fstat(fd)
        if info.st_uid != me:
            raise ProtectError(f"cannot {what} {real}: it is not your own folder")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ProtectError(f"cannot {what} {real}: others may write there; make it yours alone "
                               "(chmod go-w; a drive without permissions must be mounted for you alone)")
    except BaseException:
        os.close(fd)
        # Refused: what this walk made on the way goes again, last first
        # (only if still empty, and by the folder it was made in).
        for parent, name in reversed(made):
            try:
                os.rmdir(name, dir_fd=parent)
            except OSError:
                pass
        raise
    finally:
        for parent, _ in made:
            os.close(parent)
    return real, fd


def saved_clips_dir():
    """The folder saved clips go to, made if need be, and opened; (path, descriptor)."""
    return open_private_folder(os.path.join(videos_dir(), SAVED_CLIPS_FOLDER))


def write_private(path, data=None, source=None):
    """Write a file where the user said (--output); returns the path it has.

    By the rules for saved clips (open_private_folder, NewFile): the
    folder is one nobody else can change things in, the file is new and
    private, and the path returned is the file that was written. A folder
    others can write in, /tmp for one, is refused. The folder has to be
    there: none is made for a path that was typed.
    """
    name = os.path.basename(path)
    if name in ("", ".", ".."):
        raise ProtectError(f"cannot write {path}: give a file's name")
    folder, fd = open_private_folder(os.path.dirname(os.path.abspath(path)), what="write to", make=False)
    try:
        with NewFile(os.path.join(folder, name), fd) as new:
            if source is not None:
                shutil.copyfileobj(source, new.file, 1024 * 1024)
            else:
                new.file.write(data)
            new.publish()
    except OSError as error:
        raise ProtectError(f"cannot write {os.path.join(folder, name)}: {error.strerror or error}")
    finally:
        os.close(fd)
    return os.path.join(folder, name)


def remove_partial_saves(folder_fd, pid=None, older_than=None):
    """Remove half-written saved clips: this process's, or old ones.

    Only files named the way an export names its unfinished file, in the
    folder that is open as folder_fd.
    """
    try:
        names = os.listdir(folder_fd)
    except OSError:
        return
    for name in names:
        match = SAVED_CLIP_PARTIAL.fullmatch(name)
        if not match:
            continue
        try:
            info = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode):
                continue
            if (pid is not None and int(match.group(1)) == pid) or \
                    (older_than is not None and info.st_mtime < time.time() - older_than):
                os.unlink(name, dir_fd=folder_fd)
        except OSError:
            pass


def saved_clip_names(name, start):
    """The names a saved clip may take, the plain one first: 99 of them."""
    safe = "".join(ch if ch.isalnum() or ch in " -_" else " " for ch in clean_text(name, "", 60))
    safe = " ".join(safe.split())[:40].strip(" -_") or "Camera"
    base = f"{safe} {time.strftime('%Y-%m-%d %H.%M.%S', time.localtime(start))}"
    return [base + ("" if n == 1 else f" ({n})") + ".mp4" for n in range(1, 100)]


def saved_clip_path(folder, name, start, folder_fd=None, taken=()):
    """A file name not yet taken: the camera's name and the clip's start.

    taken: paths other saves under way are writing to, not yet there.

    The name comes from a console: only letters, digits, spaces, "-" and
    "_" of it reach the file name, so it can never name another folder or
    a hidden file.
    """
    for file in saved_clip_names(name, start):
        if os.path.join(folder, file) in taken:
            continue
        try:
            os.stat(file if folder_fd is not None else os.path.join(folder, file), dir_fd=folder_fd,
                    follow_symlinks=False)
        except FileNotFoundError:
            return os.path.join(folder, file)
        except OSError:
            pass
    raise ProtectError("that moment has been saved too many times; clear some out first")


def sweep_timeline_dirs():
    """Remove what timeline servers that are gone left behind.

    Each server keeps its files in a folder named for its pid, so one that
    is still winding down can never delete a newer one's.
    """
    for name in os.listdir(TIMELINE_DIR) if os.path.isdir(TIMELINE_DIR) else []:
        if name.isdigit() and int(name) != os.getpid() and os.path.exists(f"/proc/{name}"):
            continue
        shutil.rmtree(os.path.join(TIMELINE_DIR, name), ignore_errors=True)


class Workers:
    """A few threads over a queue that is itself the thing bounded.

    A ThreadPoolExecutor's queue has no limit, and a future cancelled there
    stays in it until a worker reaches it: a count kept beside such a queue
    says less than the queue holds. Here there is one structure. `offer`
    refuses an item once `limit` are running or waiting, and `withdraw`
    takes waiting items out of the queue, so what is counted is what is
    held, at every moment.
    """

    def __init__(self, run, threads, limit):
        self.run, self.threads, self.limit = run, threads, limit
        self.items = collections.deque()
        self.running = 0
        self.started = []
        self.closed = False
        self.changed = threading.Condition()

    def held(self):
        """Items running or waiting."""
        with self.changed:
            return len(self.items) + self.running

    def offer(self, item):
        """Take the item on, or say False: full, or closed."""
        with self.changed:
            if self.closed or len(self.items) + self.running >= self.limit:
                return False
            self.items.append(item)
            if len(self.started) < self.threads:
                thread = threading.Thread(target=self.work, daemon=True)
                self.started.append(thread)
                thread.start()
            self.changed.notify()
            return True

    def waiting(self):
        """The items waiting, as they are right now."""
        with self.changed:
            return list(self.items)

    def withdraw(self, unwanted):
        """Take the waiting items unwanted(item) is true for out of the queue."""
        with self.changed:
            out = [item for item in self.items if unwanted(item)]
            if out:
                self.items = collections.deque(item for item in self.items if not unwanted(item))
            return out

    def work(self):
        while True:
            with self.changed:
                while not self.items and not self.closed:
                    self.changed.wait()
                if not self.items:
                    return
                item = self.items.popleft()
                self.running += 1
            try:
                self.run(item)
            except Exception:   # the item's own business; the thread goes on
                pass
            finally:
                with self.changed:
                    self.running -= 1

    def close(self, wait=False):
        """No more items; what waits is dropped and returned, or (wait) worked off first."""
        with self.changed:
            self.closed = True
            dropped = [] if wait else list(self.items)
            if not wait:
                self.items.clear()
            self.changed.notify_all()
            threads = list(self.started)
        if wait:
            for thread in threads:
                thread.join()
        return dropped


def bounded_lines(stream, limit):
    """The lines of a binary stream as text, none longer than limit bytes.

    A longer one is passed over a piece at a time, never held whole.
    """
    while True:
        line = stream.readline(limit + 1)
        if not line:
            return
        if len(line) > limit and not line.endswith(b"\n"):
            while True:
                more = stream.readline(limit)
                if not more or more.endswith(b"\n"):
                    break
            continue
        yield line.decode("utf-8", "replace")


def is_serial(value):
    return isinstance(value, int) and not isinstance(value, bool)


class TimelineServer:
    """Answers the timeline window: one JSON request per line, one reply each.

    {"id", "op": "index", "uids": [...]}        cameras of one console
    {"id", "op": "still", "uid", "at", "quality", "slot"}
    {"id", "op": "clip", "uid", "start", "end", "quality", "serial"}
    {"id", "op": "save", "uid", "start", "end", "quality"}
    {"id", "op": "cancel", "save": id}          end that save

    Replies carry the id and "ok"; a failure says why in "error", with
    "noFootage", "needsLogin", "busy", "cancelled" or "superseded" set
    when that is the reason. serial counts the window's moves of the
    playhead: a clip asked for before a later move is taken out of the
    queue, or stopped if its export is under way (superseded), so a slow
    console is not kept busy with clips nobody will watch.

    Each console has its own workers and its own queue for each kind of
    request, so one console slow to answer delays only its own cameras.
    """

    SESSION_RETRY = 30      # seconds before a session that failed to sign in is tried anew
    CONFIG_GRACE = 30       # seconds a config that cannot be read is tried again

    def __init__(self, config, out=None, folder=None):
        self.config = config
        self.config_stamp = self.stamp()
        self.out = out or sys.stdout
        self.folder = folder or os.path.join(TIMELINE_DIR, str(os.getpid()))
        self.out_lock = threading.Lock()
        self.refresh_lock = threading.Lock()     # see refresh_config
        self.lock = threading.Lock()
        self.sessions = {}      # console id -> (session, made at)
        self.clip_locks = {}    # path -> [lock, users]
        self.save_locks = {}    # console id -> lock: a console exports one save at a time
        self.stops = {}         # request id -> Stop, from when it is taken on until it is answered
        self.fetching_of = {}   # console id -> bytes of its clips being fetched
        self.saving_names = set()   # paths saves under way will take
        self.fetching = 0       # bytes of clips being fetched
        self.saved_to = None    # the folder a save is writing in
        self.demo = demo_on()
        self.unreadable_since = None
        self.stills = collections.OrderedDict()     # (uid, slot) -> [(path, size)], oldest first
        self.stills_bytes = 0
        self.counter = 0
        self.serial = 0
        self.pools = {}         # (kind, console id) -> Workers
        self.running_clips = {}     # token -> (serial, Stop, path, clip_locks entry)

    @staticmethod
    def stamp():
        try:
            return os.stat(CONFIG_PATH).st_mtime_ns
        except OSError:
            return None

    def session(self, console_id):
        """The console's session, shared by every request; (console, session).

        The window stays open for hours. A sign-in that failed because the
        console was away is tried again after a while, and a login added or
        replaced meanwhile (the config file changes) is picked up.
        """
        self.refresh_config()
        with self.lock:
            console = next((c for c in self.config["consoles"] if c["id"] == console_id), None)
            if console is None:
                raise ProtectError("no such console")
            if not has_login(console):
                raise LoginRejected("no login for recordings on this console")
            session, made = self.sessions.get(console_id, (None, 0))
            failed = session is not None and getattr(session, "login_error", None)
            # Tried anew only once its wait is over, by this process's own
            # clock (the file that tells other helpers may not have been
            # written); a rejected login waits for `login`, which changes
            # the config and so clears these.
            if failed:
                since = getattr(session, "login_failed_at", None)
                waited = time.monotonic() - (since if since is not None else made)
                failed = (not getattr(session, "login_rejected", False)
                          and waited > max(self.SESSION_RETRY, getattr(session, "login_wait", 0)))
            replaced = None
            if session is None or failed:
                replaced = session
                session = ProtectSession(console, self.config)
                self.sessions[console_id] = (session, time.monotonic())
        if replaced is not None:
            close = getattr(replaced, "close", None)
            if close:
                close()
        return console, session

    def refresh_config(self):
        """Follow the config file and demo mode as they change under the window.

        Before anything is looked up in the config: a console removed and
        added back must be found again. A config that is gone (the last
        console removed) is an empty one, so its logins do not live on in
        this process; nor do those of the other kind when demo mode is
        switched. One that cannot be read is tried again for a while (it
        may be being rewritten), and then counts as empty too.

        One thread at a time (refresh_lock), the stamp read after it is
        taken: two threads could otherwise each load a config, and the one
        loaded first, now older, be put in place after the newer one. The
        config is loaded outside self.lock, which the main thread needs.
        """
        with self.refresh_lock:
            self._refresh_config()

    def _refresh_config(self):
        stamp, demo = self.stamp(), demo_on()
        with self.lock:
            if demo == self.demo and (demo or stamp == self.config_stamp):
                return
        # Load config outside self.lock (recordings only need logins, never API keys).
        load_err = False
        try:
            config = load_config(api_keys=False)
        except ProtectError:
            config = None
            load_err = True
        with self.lock:
            if load_err:
                now = time.monotonic()
                if self.unreadable_since is None:
                    self.unreadable_since = now
                if demo == self.demo and now - self.unreadable_since < self.CONFIG_GRACE:
                    return
            else:
                self.unreadable_since = None
            self.config, self.config_stamp, self.demo = config or {"consoles": []}, stamp, demo
            old_sessions = list(self.sessions.values())
            self.sessions.clear()
            _key_cache.clear()
            known = {console["id"] for console in self.config["consoles"]}
            gone = [self.pools.pop(key) for key in list(self.pools) if key[1] not in known]
        for sess, _ in old_sessions:
            close = getattr(sess, "close", None)
            if close:
                close()
        for pool in gone:
            for request in pool.close():
                with self.lock:
                    self.stops.pop(request.get("id"), None)
                self.reply(request.get("id"), ok=False, error="that console is no longer set up")

    def make(self, folder):
        """A private folder inside this server's own (private too)."""
        for path in (self.folder, folder):
            os.makedirs(path, mode=0o700, exist_ok=True)

    def reply(self, request_id, **fields):
        line = json.dumps(dict(fields, id=request_id))
        if len(line) > TIMELINE_REPLY:
            # The window holds a line whole before it can look at it.
            line = json.dumps({"id": request_id, "ok": False, "error": "the answer was too long"})
        try:
            with self.out_lock:
                self.out.write(line + "\n")
                self.out.flush()
        except (OSError, ValueError):
            pass    # the window is gone

    def handle(self, request):
        request_id = request.get("id") if isinstance(request, dict) else None
        # Its Stop was made when it was taken on (admit), so that a cancel
        # finds it at any moment from then until it is answered here.
        with self.lock:
            stop = self.stops.setdefault(request_id, Stop()) if isinstance(request_id, (int, str)) else Stop()
        WORK.stop = stop
        try:
            op = request.get("op")
            self.refresh_config()
            if stop.wanted:
                raise Stopped()
            if op == "index":
                # One console's cameras: the window asks console by console.
                console_id = self.console_of(request)
                uids = [u for u in request.get("uids") or []
                        if isinstance(u, str) and u.partition("_")[0] == console_id][:64]
                result = timeline_index(self.config, uids,
                                        session_for=lambda console: self.session(console["id"])[1],
                                        events=max(50, min(TIMELINE_EVENTS,
                                                           TIMELINE_INDEX_EVENTS // max(1, len(uids)))),
                                        stop=stop)
            elif op == "still":
                result = self.still(request)
            elif op == "clip":
                result = self.clip(request, stop)
            elif op == "save":
                result = self.save(request, stop)
            else:
                raise ProtectError("unknown request")
            # Lanes or a still cut on the way are not an answer. A clip or
            # a save that has its file by now was not stopped in time: it
            # is there, and is answered so.
            if stop.wanted and op in ("index", "still"):
                raise Stopped()
            self.reply(request_id, ok=True, **result)
        except Stopped:
            self.reply_stopped(request_id, stop)
        except NoFootage as error:
            self.reply(request_id, ok=False, noFootage=True, error=str(error))
        except LoginRejected as error:
            self.reply(request_id, ok=False, needsLogin=True, error=str(error))
        except Superseded:
            self.reply(request_id, ok=False, superseded=True, error="superseded")
        except Busy as error:
            self.reply(request_id, ok=False, busy=True, error=str(error))
        except ProtectError as error:
            if stop.wanted:     # what a cut connection looks like from inside
                self.reply_stopped(request_id, stop)
            else:
                self.reply(request_id, ok=False, error=str(error))
        except Exception:     # one bad answer from a console must not end the server
            if stop.wanted:
                self.reply_stopped(request_id, stop)
            else:
                self.reply(request_id, ok=False, error="console sent something unexpected")
        finally:
            WORK.stop = None
            with self.lock:
                if self.stops.get(request_id) is stop:
                    del self.stops[request_id]

    def reply_stopped(self, request_id, stop):
        if stop.why == "superseded":
            self.reply(request_id, ok=False, superseded=True, error="superseded")
        else:
            self.reply(request_id, ok=False, cancelled=True, error="cancelled")

    @staticmethod
    def number(request, name):
        value = request.get(name)
        try:
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ProtectError(f"{name} must be a number")
            return float(value)
        except OverflowError:   # an integer too long for a float
            raise ProtectError(f"{name} must be a number")

    @staticmethod
    def quality(request):
        quality = request.get("quality")
        if quality not in QUALITIES:
            raise ProtectError("no such quality")
        return quality

    def target(self, request):
        """(camera id, session) for the request's uid."""
        console, camera_id = timeline_target(self.config, request.get("uid"))
        return camera_id, self.session(console["id"])[1]

    def note_serial(self, request):
        """Remember the newest move of the playhead any request has told of."""
        serial = request.get("serial") if isinstance(request, dict) else None
        if isinstance(serial, int) and not isinstance(serial, bool):
            with self.lock:
                self.serial = max(self.serial, serial)

    def still(self, request):
        at, quality = self.number(request, "at"), self.quality(request)
        slot = request.get("slot")
        if not isinstance(slot, str) or not TIMELINE_SLOT.fullmatch(slot):
            raise ProtectError("no such slot")
        camera_id, session = self.target(request)
        if hasattr(session, "footage"):     # demo mode's gaps
            session.footage(camera_id, at, at)
        data = session.still(camera_id, at, quality)
        folder = os.path.join(self.folder, "stills")
        self.make(folder)
        with self.lock:
            self.counter += 1
            name = hashlib.sha256(f"{request['uid']}|{slot}".encode()).hexdigest()[:16]
            path = os.path.join(folder, f"{name}-{self.counter}.jpg")
        write_atomic(path, data, cache=True)
        with self.lock:
            key = (request["uid"], slot)
            kept = self.stills.pop(key, [])
            kept.append((path, len(data)))
            # The window may still be showing the one before this.
            stale, kept = kept[:-2], kept[-2:]
            self.stills[key] = kept     # the newest pair, last
            # All of them together have a budget, and so has their number:
            # the pairs longest unasked-for go (cameras no longer shown).
            while len(self.stills) > 1 and (len(self.stills) > TIMELINE_STILLS_KEPT or
                                            sum(size for pair in self.stills.values() for _, size in pair)
                                            > TIMELINE_STILLS_BYTES):
                stale += self.stills.popitem(last=False)[1]
            self.stills_bytes = sum(size for pair in self.stills.values() for _, size in pair)
        for old, _ in stale:
            try:
                os.remove(old)
            except FileNotFoundError:
                pass
        return {"path": path, "at": at}

    def save(self, request, stop=None):
        """Keep a stretch of a camera's recording: a file in the videos folder."""
        stop = stop or Stop()
        start, end, quality = self.number(request, "start"), self.number(request, "end"), self.quality(request)
        if not 1 <= end - start <= SAVED_CLIP_SECONDS:
            raise ProtectError(f"a saved clip is at most {SAVED_CLIP_SECONDS // 60} minutes")
        if end > time.time():
            raise NoFootage("that time has not happened yet")
        camera_id, session = self.target(request)
        if hasattr(session, "footage"):     # demo mode's gaps
            session.footage(camera_id, start, end)
        path = None
        with self.lock:
            # A console is asked for one long export at a time; another
            # console's save does not wait for it.
            lock = self.save_locks.setdefault(request["uid"].partition("_")[0], threading.Lock())
        try:
            need_ffprobe()
            folder, folder_fd = saved_clips_dir()
            try:
                # Waiting for the console's save before this one: a cancel
                # is heard here too.
                while not lock.acquire(timeout=0.25):
                    if stop.wanted:
                        raise Stopped()
                try:
                    if stop.wanted:
                        raise Stopped()
                    self.saved_to = folder
                    remove_partial_saves(folder_fd, older_than=SAVED_CLIP_DEADLINE)
                    with self.lock:
                        # Two saves of one moment get two names, also
                        # while neither file is there yet.
                        path = saved_clip_path(folder, camera_name(request["uid"]), start, folder_fd,
                                               taken=self.saving_names)
                        self.saving_names.add(path)
                    try:
                        # Time in step with the stretch: a console trickling
                        # a short one does not hold its saves up for the hour.
                        # Should the name be there by the end (another
                        # window's save), the next is taken: nothing that
                        # exists is ever replaced.
                        names = saved_clip_names(camera_name(request["uid"]), start)
                        later = names[names.index(os.path.basename(path)) + 1:]
                        path = session.export(
                            camera_id, start, end, quality, path, limit=SAVED_CLIP_MAX_BYTES,
                            deadline=min(SAVED_CLIP_DEADLINE, max(CLIP_DEADLINE, int((end - start) * 6))),
                            dir_fd=folder_fd, stop=stop, others=later) or path
                    except ClipTooLarge:
                        raise ProtectError("the clip is too large to save; try a shorter stretch")
                finally:
                    lock.release()
            finally:
                os.close(folder_fd)
        finally:
            with self.lock:
                self.saving_names.discard(path)
        return {"path": path, "start": start, "end": end}

    def fetch_share(self):
        """The most bytes one console's clips being fetched may take together.

        All consoles together have TIMELINE_FETCHING_MAX_BYTES; each has
        its part of that, so that one sending much and slowly uses up its
        own part and no other's. (Never under TIMELINE_FETCH_SHARE_MIN: a
        minute of 4K has to fit. With more than a few consoles the parts
        then add up to more than the whole, which still holds for all.)
        """
        return max(TIMELINE_FETCH_SHARE_MIN, TIMELINE_FETCHING_MAX_BYTES // max(1, len(self.config["consoles"])))

    def fetch(self, session, camera_id, start, end, quality, path, stop=None, console_id=None):
        """Export a clip into memory, within what all of them may take.

        Clips live in RAM. A console decides how much it sends, and several
        are fetched at once: without a budget for those under way, six of
        them could fill the runtime directory, which the whole session uses.
        The budget is the whole (all consoles) and the console's own share.
        """
        spent = [0]
        share = self.fetch_share()
        full = Busy("too much video is being fetched at once; try again in a moment")
        # Before the console is asked: an export begun only to be dropped
        # at its first bytes costs the console the work all the same.
        with self.lock:
            if (self.fetching + TIMELINE_FETCH_ROOM > TIMELINE_FETCHING_MAX_BYTES
                    or self.fetching_of.get(console_id, 0) + TIMELINE_FETCH_ROOM > share):
                raise full

        def spend(size):
            with self.lock:
                if (self.fetching + size > TIMELINE_FETCHING_MAX_BYTES
                        or self.fetching_of.get(console_id, 0) + size > share):
                    raise full
                self.fetching += size
                self.fetching_of[console_id] = self.fetching_of.get(console_id, 0) + size
                spent[0] += size
        try:
            session.export(camera_id, start, end, quality, path, limit=min(TIMELINE_CLIP_MAX_BYTES, share),
                           spend=spend, stop=stop)
        finally:
            with self.lock:
                self.fetching -= spent[0]
                self.fetching_of[console_id] = self.fetching_of.get(console_id, 0) - spent[0]
                if not self.fetching_of[console_id]:
                    del self.fetching_of[console_id]

    def clip(self, request, stop=None):
        stop = stop or Stop()
        start, end, quality = self.number(request, "start"), self.number(request, "end"), self.quality(request)
        if not 1 <= end - start <= TIMELINE_CLIP_SECONDS + 1:
            raise ProtectError("no such stretch of time")
        if end > time.time() + 60:
            raise NoFootage("that time has not happened yet")
        camera_id, session = self.target(request)
        serial = request.get("serial")
        path = timeline_clip_path(self.folder, request["uid"], start, end, quality)
        # Asked for twice (played, and fetched ahead): exported once. The
        # lock stays for as long as anyone holds or waits for it.
        with self.lock:
            entry = self.clip_locks.setdefault(path, [threading.Lock(), 0])
            entry[1] += 1
        try:
            # Waiting for another request's export of this very clip: a
            # cancel is heard here too.
            while not entry[0].acquire(timeout=0.25):
                if stop.wanted:
                    raise Stopped()
            try:
                if stop.wanted:
                    raise Stopped()
                if os.path.exists(path):
                    os.utime(path)
                else:
                    token = object()
                    with self.lock:
                        if is_serial(serial) and serial < self.serial:
                            raise Superseded()
                        self.running_clips[token] = (serial if is_serial(serial) else None, stop, path, entry,
                                                     request["uid"])
                    try:
                        if hasattr(session, "footage"):     # demo mode's gaps
                            session.footage(camera_id, start, end)
                        self.make(os.path.dirname(path))
                        self.fetch(session, camera_id, start, end, quality, path, stop,
                                   request["uid"].partition("_")[0])
                    finally:
                        with self.lock:
                            del self.running_clips[token]
            finally:
                entry[0].release()
        finally:
            with self.lock:
                entry[1] -= 1
                if entry[1] == 0 and self.clip_locks.get(path) is entry:
                    del self.clip_locks[path]
        prune_timeline_clips(self.folder, keep_path=path)
        return {"path": path, "start": start, "end": end}

    def serve(self, lines, wait=False):
        """Answer until the window closes its end; then drop what is queued
        (or, for tests, wait for all of it)."""
        try:
            for line in lines:
                if not line or len(line) > TIMELINE_LINE:
                    continue
                try:
                    request = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if isinstance(request, dict):
                    try:
                        self.note_serial(request)
                        self.drop_superseded(request)
                        self.admit(request)
                    except Exception:   # whatever a line holds, the next is read
                        self.reply(request.get("id"), ok=False, error="unreadable request")
        finally:
            with self.lock:
                pools = list(self.pools.values())
            for pool in pools:
                pool.close(wait=wait)

    def console_of(self, request):
        """The id of the console a request is for, or None: not one of ours."""
        uids = request.get("uids") if request.get("op") == "index" else [request.get("uid")]
        for uid in uids if isinstance(uids, list) else []:
            try:
                return timeline_target(self.config, uid)[0]["id"]
            except ProtectError:
                pass
        return None

    def clip_asked_for(self, request):
        """The file a clip request is for, or None."""
        if request.get("op") != "clip":
            return None
        try:
            return timeline_clip_path(self.folder, request.get("uid"), self.number(request, "start"),
                                      self.number(request, "end"), self.quality(request))
        except ProtectError:
            return None

    def admit(self, request):
        """Hand a request to its console's workers, unless too many already wait.

        What waits is bounded, in the queue itself (Workers): a console
        slow to export, and a window that keeps asking as the user moves
        about, must not pile up requests without end. One too many is
        answered at once (busy), and the window asks again in a moment.
        """
        op = request.get("op")
        if op == "cancel":
            self.cancel(request)    # at once: not behind what it cancels
            return
        if op not in ("index", "still", "clip", "save"):
            self.reply(request.get("id"), ok=False, error="unknown request")
            return
        kind = op if op in ("clip", "save") else "other"
        self.refresh_config()
        console_id = self.console_of(request)
        if console_id is None:
            self.reply(request.get("id"), ok=False, error="no such camera")
            return
        with self.lock:
            pool = self.pools.get((kind, console_id))
            if pool is None and len(self.pools) < len(TIMELINE_WORKERS) * TIMELINE_CONSOLES:
                pool = self.pools[(kind, console_id)] = Workers(self.handle, TIMELINE_WORKERS[kind],
                                                                TIMELINE_WAITING[kind])
        request_id = request.get("id")
        if not isinstance(request_id, (int, str)) or isinstance(request_id, bool):
            self.reply(None, ok=False, error="a request needs an id")
            return
        # Its Stop from this moment: a cancel finds the request while it
        # waits, while it is taken off the queue, and while it is worked on.
        stop = Stop()
        with self.lock:
            if request_id in self.stops:    # an id in use: not twice
                pool = None
            else:
                self.stops[request_id] = stop
        if pool is None or not pool.offer(request):
            with self.lock:
                if self.stops.get(request_id) is stop:
                    del self.stops[request_id]
            self.reply(request_id, ok=False, busy=True,
                       error="too many requests are waiting; try again in a moment")

    def held(self, kind):
        """Requests of a kind running or waiting, over all consoles."""
        with self.lock:
            pools = [pool for (of, _), pool in self.pools.items() if of == kind]
        return sum(pool.held() for pool in pools)

    def drop_superseded(self, request=None):
        """End the clips the playhead has moved past, waiting or under way.

        Those waiting are taken out of their queue and answered; they
        would be skipped when their turn came, but behind slow exports that
        turn is far off.

        One being exported is stopped, its connection cut, when the
        request just read shows its camera has gone elsewhere: a clip for
        the same camera, another stretch, after a later move. Nothing else
        says a running export is unwanted: a move within the same minute
        sends no new request, and the window goes on waiting. (Should a
        later request for that camera's next minute then stop it, the
        window is told superseded and asks again.) Nor is one stopped
        that another request waits on or is queued for.
        """
        with self.lock:
            serial = self.serial
            pools = [pool for (kind, _), pool in self.pools.items() if kind == "clip"]
        for pool in pools:
            for waiting in pool.withdraw(lambda r: is_serial(r.get("serial")) and r["serial"] < serial):
                with self.lock:
                    self.stops.pop(waiting.get("id"), None)
                self.reply(waiting.get("id"), ok=False, superseded=True, error="superseded")
        if request is None or request.get("op") != "clip" or not is_serial(request.get("serial")):
            return
        wanted = self.clip_asked_for(request)
        queued = {self.clip_asked_for(waiting) for pool in pools for waiting in pool.waiting()}
        with self.lock:
            stale = [stop for at, stop, path, entry, uid in self.running_clips.values()
                     if at is not None and at < request["serial"] and uid == request.get("uid")
                     and path != wanted and path not in queued and entry[1] <= 1]
        for stop in stale:
            stop.now("superseded")

    def cancel(self, request):
        """End a request the window no longer wants: {"save": id}, or {"request": id}.

        One waiting is taken out of its queue and answered. One being
        worked on is stopped: its Stop was made when it was taken on, every
        connection made for it is cut, and it looks at the Stop between
        its steps and while it waits for a clip's or a save's lock; it is
        then answered as cancelled. Not at once in two places: a sign-in
        under way (its own, or another request's it waits for) is let
        finish, a minute at the most, and a clip being checked just
        before it is kept. One that has its file by then is answered as
        done. The window sends this for a save the user cancels, and for
        any request it has given up waiting for.
        """
        wanted = request.get("save", request.get("request"))
        if not isinstance(wanted, (int, str)) or isinstance(wanted, bool):
            self.reply(request.get("id"), ok=False, error="unknown request")
            return
        with self.lock:
            pools = list(self.pools.values())
        withdrawn = [waiting for pool in pools for waiting in pool.withdraw(lambda r: r.get("id") == wanted)]
        with self.lock:
            # Withdrawn: it will never be worked on, so its Stop goes here.
            stop = self.stops.pop(wanted, None) if withdrawn else self.stops.get(wanted)
        for waiting in withdrawn:
            self.reply(waiting.get("id"), ok=False, cancelled=True, error="cancelled")
        if stop is not None and not withdrawn:
            stop.now("cancelled")
        self.reply(request.get("id"), ok=True, found=bool(withdrawn or stop is not None))

    def cleanup(self, leaving=False):
        """Its own folder goes, and a half-written save.

        leaving: called from the stop signal, just before the process ends.
        Then nothing is waited for: no lock (the interrupted main thread may
        hold one), and no pooled connection closed (the exit closes them).
        """
        if not leaving:
            with self.lock:
                sessions = list(self.sessions.values())
                self.sessions.clear()
            for session, _ in sessions:
                close = getattr(session, "close", None)
                if close is not None:
                    try:
                        close()
                    except Exception:
                        pass
        shutil.rmtree(self.folder, ignore_errors=True)
        # A save cut off as the window closed: its half-written file goes.
        if self.saved_to:
            try:
                _, folder_fd = saved_clips_dir()
            except ProtectError:
                return
            try:
                remove_partial_saves(folder_fd, pid=os.getpid())
            finally:
                os.close(folder_fd)


class Busy(ProtectError):
    """Too much is being fetched just now; the same request works in a moment."""


class Superseded(Exception):
    """A clip asked for before the playhead moved again."""


def cmd_timeline_serve(args):
    """Fetch stills and clips for the timeline window; ends when it closes stdin."""
    config = require_config(api_keys=False)
    os.makedirs(TIMELINE_DIR, mode=0o700, exist_ok=True)
    sweep_timeline_dirs()
    server = TimelineServer(config)
    # Loaded now, not first in the signal handler below: an import there
    # could wait on an import lock the interrupted thread holds.
    shutil.rmtree, shutil.copyfileobj

    def leave(code):
        # Without waiting for exports under way: the window is gone, and a
        # newer one may be starting. Only this server's own folder goes, and
        # no lock is taken on the way (see cleanup).
        server.cleanup(leaving=True)
        os._exit(code)

    signal.signal(signal.SIGTERM, lambda *_: leave(143))
    try:
        server.serve(bounded_lines(sys.stdin.buffer, TIMELINE_LINE))
    except (BrokenPipeError, KeyboardInterrupt):
        pass
    except Exception:
        # Said on stderr, where `timeline-serve` run by hand shows it.
        traceback.print_exc()
        leave(1)
    leave(0)


def mpv_clip_command(player, sound=True):
    """mpv for a recorded clip: seekable, stays open at the end.

    The clip and its title come on stdin (see exec_mpv).
    """
    return [
        player,
        "--no-terminal",
        f"--input-conf={os.path.join(PLUGIN_DIR, 'mpv', 'input.conf')}",
        "--title=${playlist/0/title}",
        "--force-window=immediate",
        "--hwdec=auto-safe",
        f"--mute={'no' if sound else 'yes'}",
        "--keep-open=yes",
        "--x11-name=eld-unifi-protect",
        "--wayland-app-id=eld-unifi-protect",
        # The clip is a console's file. Left to itself mpv decides what a
        # file is, and opens one it does not know as a movie as an archive,
        # playing what a playlist inside names. Read by FFmpeg's demuxers
        # only, it is a movie or it is refused.
        "--demuxer=lavf",
        "--playlist=-",
    ]


# ---- camera preferences ----------------------------------------------------
#
# Which cameras to hide. Kept apart from config.json so it holds no secret
# and can be edited, synced or shared freely. Cameras are keyed by MAC, so a
# hidden camera stays hidden when it moves to another console.

PREFS_PATH = os.path.join(CONFIG_DIR, "cameras.json")


def load_prefs():
    try:
        with open(PREFS_PATH) as handle:
            prefs = load_json(handle)
    except (OSError, ValueError):
        prefs = {}
    return {"hideOffline": bool(prefs.get("hideOffline", False)),
            "hidden": list(prefs.get("hidden", [])),
            "readOnly": bool(prefs.get("readOnly", False)),
            "favorite": str(prefs.get("favorite") or ""),
            # Armed cameras: camera key (MAC) -> list of triggers.
            "alerts": {str(k): [t for t in v if t in ALERT_TRIGGERS]
                       for k, v in dict(prefs.get("alerts") or {}).items()},
            "notify": bool(prefs.get("notify", True))}


class file_lock:
    """An exclusive flock across helper processes, plus a thread lock.

    Every read-modify-write of a shared file (cameras.json, sessions.json)
    runs under one, so two quick clicks or two helpers never lose a change.
    Re-entrant within a thread, like its thread lock.
    """

    held = {}    # path -> [fd, depth]; only touched while holding the thread lock

    def __init__(self, path, thread_lock):
        self.path, self.thread_lock = path, thread_lock

    def __enter__(self):
        self.thread_lock.acquire()
        try:
            if self.path in self.held:
                self.held[self.path][1] += 1
                return self
            os.makedirs(RUNTIME_DIR, mode=0o700, exist_ok=True)
            fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
            for _ in range(600):           # at most 30 s
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    self.held[self.path] = [fd, 1]
                    return self
                except BlockingIOError:
                    time.sleep(0.05)
            os.close(fd)
            raise ProtectError("another eld-unifi-protect command is busy; try again")
        except BaseException:
            self.thread_lock.release()
            raise

    def __exit__(self, *exc):
        entry = self.held[self.path]
        entry[1] -= 1
        if entry[1] == 0:
            del self.held[self.path]
            os.close(entry[0])
        self.thread_lock.release()


PREFS_LOCK = threading.RLock()


def prefs_lock():
    return file_lock(os.path.join(RUNTIME_DIR, "prefs.lock"), PREFS_LOCK)


def refuse_in_demo():
    """cameras.json is the real one: demo mode must not change it."""
    if demo_on():
        raise ProtectError("demo mode is on; camera settings can't be changed")


def find_known_cameras(wanted):
    """Cameras matching wanted, from the last camera list when it has them.

    Settings commands apply their change straight away and refresh after:
    quick clicks then take effect in the order they were made, not in the
    order slow consoles answer a poll.
    """
    found = find_cameras(previous_state().get("cameras", []), wanted)
    return found or find_cameras(poll_cameras(require_config())["cameras"], wanted)


def update_prefs(change):
    """Apply one command's own change to cameras.json as it is right now.

    Under the lock only for that moment (commands that poll consoles for
    seconds do not hold it), and as an operation, not a diff: a second click
    that undoes the first wins, and no change from another helper is lost.
    Returns what change returns.
    """
    with prefs_lock():
        prefs = load_prefs()
        result = change(prefs)
        save_prefs(prefs)
        return result


def save_prefs(prefs):
    refuse_in_demo()
    write_atomic(PREFS_PATH, json.dumps(prefs, indent=2) + "\n")


def camera_key(camera):
    return camera.get("mac") or camera.get("uid")


def demo_arming(cameras):
    """In demo mode, show a couple of cameras as armed without touching prefs."""
    if demo_on():
        for camera in cameras:
            if camera["name"] in DEMO_ARMED and not camera.get("alerts"):
                camera["alerts"] = list(DEFAULT_TRIGGERS)
    return cameras


def apply_prefs(cameras, prefs):
    hidden = set(prefs.get("hidden", []))
    favorite = prefs.get("favorite", "")
    for camera in cameras:
        camera["hidden"] = camera_key(camera) in hidden
        camera["favorite"] = bool(favorite) and camera_key(camera) == favorite
        camera["alerts"] = list(prefs.get("alerts", {}).get(camera_key(camera), []))
    # The favourite leads the grid and the keyboard order; others return to
    # stable alphabetical order when a favourite is cleared.
    cameras.sort(key=lambda c: (not c["favorite"], c.get("consoleName", "").lower(), c.get("name", "").lower()))
    return cameras


def find_cameras(cameras, wanted):
    """Match by uid, camera id, MAC, or name (case-insensitive)."""
    # Most specific first: a uid names exactly one camera, whatever other
    # consoles call theirs.
    wanted_l = wanted.lower()
    for match in (lambda c: c.get("uid") == wanted,
                  lambda c: c.get("id") == wanted,
                  lambda c: wanted_l.replace(":", "") == c.get("mac"),
                  lambda c: c.get("name", "").lower() == wanted_l):
        found = [c for c in cameras if match(c)]
        if found:
            return found
    return []


def merge_cameras(cameras, previous=()):
    """Drop stale copies of a camera that moved between consoles.

    A camera moved from a gateway to an NVR stays listed on the gateway as
    DISCONNECTED. Keep one entry per MAC, preferring a connected one, so the
    ghost never hides the live copy. Only a copy its own console reports
    offline ever gives way.

    A console can claim any MAC. When two consoles both hold one (online,
    or last seen so on a console that cannot be reached now), both cameras
    are kept, and the settings saved under that MAC stay with the one that
    had them (previous: the last camera list); the newcomer's are kept
    under its own id. So a console cannot hide, disarm or impersonate
    another's camera by claiming its MAC, nor by claiming it while that
    camera is briefly offline: the camera gets its MAC back when it
    returns. When neither had it, neither gets it.
    """
    # MAC -> (the uid that held it, the uid it took it over from, if any)
    holders = {c["mac"]: (c.get("uid"), c.get("macFrom")) for c in previous if c.get("mac")}

    def incumbent(mac, one, other):
        uid, taken_from = holders.get(mac, (None, None))
        for keeper, claimant in ((one, other), (other, one)):
            if keeper["uid"] == uid:
                # Taken over from the other while that was offline: it is back.
                return claimant if taken_from == claimant["uid"] else keeper
        return None

    def gone(camera):
        return not camera["online"] and not camera.get("stale")

    def took_over(taker, ghost, mac):
        # Remembered only where the ghost really had the MAC before: a
        # console listing an offline camera with another's MAC earns nothing.
        uid, taken_from = holders.get(mac, (None, None))
        if uid == ghost["uid"] or (uid == taker["uid"] and taken_from == ghost["uid"]):
            taker["macFrom"] = ghost["uid"]

    best = {}
    order = []
    seen = set()
    for camera in cameras:
        if camera["uid"] in seen:
            continue      # a console listing one camera twice
        seen.add(camera["uid"])
        camera.pop("macFrom", None)
        key = camera["mac"] or camera["uid"]
        if key not in best:
            best[key] = camera
            order.append(key)
            continue
        current = best[key]
        if gone(camera):
            if not gone(current):
                took_over(current, camera, key)
            continue
        if gone(current):
            took_over(camera, current, key)
            best[key] = camera
        elif camera["uid"] not in best:
            keeper = incumbent(key, current, camera)
            for copy in (current, camera):
                copy["macConflict"] = True
                copy.pop("macFrom", None)
                if copy is not keeper:
                    copy["mac"] = ""
            if keeper is camera:
                best[key], camera = camera, current
            best[camera["uid"]] = camera
            order.append(camera["uid"])
    for mac, (uid, taken_from) in holders.items():
        camera = best.get(mac)
        # The camera it took the MAC over from is not listed just now (its
        # console cannot be reached, and it had dropped out as a ghost):
        # still remembered, so that camera gets its MAC back on return.
        if taken_from and camera is not None and camera["uid"] == uid and camera["mac"] == mac \
                and not camera.get("macConflict"):
            camera.setdefault("macFrom", taken_from)
    return sorted((best[k] for k in order), key=lambda c: (c["consoleName"].lower(), c["name"].lower()))


# ---- state ---------------------------------------------------------------


def previous_state():
    try:
        with open(STATE_PATH) as handle:
            state = load_json(handle)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def fetch_console(console, config):
    try:
        client = Protect(console, config)
        try:
            listed = (summarize_camera(c, console) for c in client.cameras())
            cameras = [c for c in listed if c is not None]
        finally:
            close = getattr(client, "close", None)
            if close:
                close()
        return {"cameras": cameras, "error": None}
    except ProtectError as error:
        return {"cameras": None, "error": str(error)}
    except (ValueError, TypeError, AttributeError, RecursionError):
        # One console sending nonsense must not stop the others' polling.
        return {"cameras": None, "error": "console sent unexpected data"}


MAC_HOLDERS_KEPT = 2000


def mac_holders(previous):
    """MAC -> [the uid holding its settings, the uid it took them over from].

    What merge_cameras goes by, kept in the state on its own: the camera
    list is replaced by demo mode and by a poll that cannot read the
    config, and whoever claimed a MAC just then would keep it for good.
    """
    held = previous.get("macHolders")
    if not isinstance(held, dict):      # a state from before this was kept
        cameras = previous.get("cameras")
        held = {c["mac"]: [c.get("uid"), c.get("macFrom")]
                for c in (cameras if isinstance(cameras, list) else [])
                if isinstance(c, dict) and c.get("mac") and isinstance(c["mac"], str)}
    return {mac: [pair[0], pair[1] if isinstance(pair[1], str) else None]
            for mac, pair in held.items()
            if isinstance(pair, list) and len(pair) == 2 and isinstance(pair[0], str)}


def poll_cameras(config=None):
    """Refresh state.json from every console. Never raises.

    Consoles are polled in parallel, so a slow or dead one cannot hold up the
    others; its cameras keep their last known entries, marked stale.
    """
    now = int(time.time())
    try:
        config = config or load_config()
    except ProtectError as error:
        config = None
        load_error = str(error)
    else:
        load_error = None
    if config is None:
        state = {"configured": False, "updatedAt": now, "cameras": [], "consoles": []}
        if load_error:
            state["error"] = load_error
            state["macHolders"] = mac_holders(previous_state())
        write_json(STATE_PATH, state)
        return state

    previous = previous_state()
    previous_cameras = previous.get("cameras", [])
    consoles = config["consoles"]
    with ThreadPoolExecutor(max_workers=len(consoles)) as pool:
        results = list(pool.map(lambda c: fetch_console(c, config), consoles))

    cameras = []
    summaries = []
    errors = []
    for console, result in zip(consoles, results):
        stale = result["error"] is not None
        if stale:
            errors.append(f"{console['name']}: {result['error']}")
            listed = [dict(c, online=False, stale=True) for c in previous_cameras
                      if c.get("console") == console["id"]]
        else:
            listed = result["cameras"]
        cameras.extend(listed)
        summaries.append({
            "id": console["id"],
            "name": console["name"],
            "host": console["host"],
            "stale": stale,
            "error": result["error"],
            "cameraCount": len(listed),
            # Signed in for recordings (see `login`).
            "recordings": has_login(console),
        })

    held = mac_holders(previous)
    if demo_on():
        merged = merge_cameras(cameras, previous_cameras)       # the real cameras' holders stay as they are
    else:
        merged = merge_cameras(cameras, [{"mac": mac, "uid": uid, "macFrom": taken_from}
                                         for mac, (uid, taken_from) in held.items()])
        failed = {console["id"] for console, result in zip(consoles, results) if result["error"] is not None}
        for camera in merged:
            mac = camera.get("mac")
            if not mac:
                continue
            holder = held.get(mac, [camera["uid"]])[0]
            if holder != camera["uid"] and holder.split("_")[0] in failed:
                # Its holder's console cannot be reached, and nothing of
                # the holder is listed (the list was replaced meanwhile):
                # as with one listed stale, the MAC stays the holder's.
                camera["mac"] = ""
                camera["macConflict"] = True
                continue
            held.pop(mac, None)       # the newest last
            held[mac] = [camera["uid"], camera.get("macFrom")]
        for mac in list(held)[:max(0, len(held) - MAC_HOLDERS_KEPT)]:
            del held[mac]

    prefs = load_prefs()
    state = {
        "configured": True,
        "macHolders": held,
        "host": "  ·  ".join(c["host"] for c in consoles),
        "updatedAt": now,
        "stale": bool(errors),
        "error": "; ".join(errors) if errors else None,
        "consoles": summaries,
        "hideOffline": prefs["hideOffline"],
        "alertNotify": prefs["notify"],
        "cameras": demo_arming(apply_prefs(merged, prefs)),
    }
    write_json(STATE_PATH, state)
    return state


def reapply_prefs_to_state():
    """Apply local camera preferences to cached state.json without network polling."""
    state = previous_state()
    cameras = state.get("cameras")
    if not state.get("configured") or not isinstance(cameras, list) or not cameras:
        return poll_cameras()
    prefs = load_prefs()
    state["hideOffline"] = prefs["hideOffline"]
    state["alertNotify"] = prefs["notify"]
    state["cameras"] = demo_arming(apply_prefs(cameras, prefs))
    write_json(STATE_PATH, state)
    return state


def snapshot_path(uid):
    return os.path.join(SNAP_DIR, f"{uid}.jpg")


def load_index():
    try:
        with open(SNAP_INDEX) as handle:
            return load_json(handle)
    except (OSError, ValueError):
        return {}


SNAPSHOT_ROUND = 60     # seconds in which a console's cameras are begun, each round
WALL_RESOLVE = 30       # likewise, for the stream addresses a wall opens with


def each_console(items, work, workers, seconds):
    """work(item) for every item (a camera), console by console; yields (item, result).

    Each console's items are worked on its own few threads, and none is
    begun once that console's seconds are up (its result is then None). A
    console slow to answer, or one listing hundreds of cameras, takes its
    own time and nobody else's: the others' results are yielded as soon
    as they are done.
    """
    groups = {}
    for item in items:
        groups.setdefault(item.get("console"), []).append(item)

    def console_round(group):
        deadline = time.monotonic() + seconds

        def one(item):
            try:
                return work(item) if time.monotonic() < deadline else None
            except Exception:   # one camera's trouble is its own
                return None

        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(zip(group, pool.map(one, group)))

    with ThreadPoolExecutor(max_workers=max(1, len(groups))) as pool:
        for done in as_completed([pool.submit(console_round, group) for group in groups.values()]):
            yield from done.result()


def refresh_snapshots(config, cameras, index, clients=None):
    if plugin_gone():
        return
    owned = clients is None
    if owned:
        clients = {c["id"]: Protect(c, config) for c in config["consoles"]}
    try:
        _refresh_snapshots_with(clients, cameras, index)
    finally:
        if owned:
            for client in clients.values():
                client.close()


def _refresh_snapshots_with(clients, cameras, index):
    started = time.time()
    budget = {"left": SNAPSHOT_BUDGET}
    budget_lock = threading.Lock()

    def grab(camera):
        client = clients.get(camera.get("console"))
        if client is None or not camera.get("online") or plugin_gone():
            return None
        try:
            data = client.snapshot(camera["id"])
            with budget_lock:
                # One console cannot fill memory: past the budget, the camera
                # has no snapshot this round (an older one would still count).
                over = not data or len(data) > budget["left"]
                if not over:
                    budget["left"] -= len(data)
            if over:
                if data:
                    try:
                        os.remove(snapshot_path(camera["uid"]))
                    except FileNotFoundError:
                        pass
                return None
            if plugin_gone():
                return None
            write_atomic(snapshot_path(camera["uid"]), data, cache=True)
            return camera["uid"]
        except (ProtectError, OSError):
            pass    # a camera that fails, or a full disk, skips this round
        return None

    # A handful of workers per console: enough that one slow camera does
    # not stretch the refresh for the rest, few enough not to trip the API
    # rate limit. The index is written as each console is done, so the
    # panel shows the others' pictures without waiting for the slowest.
    console, written = None, True
    for camera, uid in each_console(cameras, grab, 3, SNAPSHOT_ROUND):
        if camera.get("console") != console and not written and not plugin_gone():
            write_json(SNAP_INDEX, index)
            written = True
        console = camera.get("console")
        if uid:
            index[uid] = time.time()
            written = False
    # Snapshots of cameras no longer listed go: nothing a console once
    # listed stays in memory for good.
    listed = {c["uid"] for c in cameras}
    # Single scandir pass to both drop unlisted snapshots and enforce SNAPSHOT_BUDGET.
    try:
        entries = []
        total = 0
        for entry in os.scandir(SNAP_DIR):
            if not entry.name.endswith(".jpg"):
                continue
            if entry.name[:-4] not in listed:
                try:
                    os.remove(entry.path)
                except FileNotFoundError:
                    pass
                continue
            try:
                st = entry.stat()
            except FileNotFoundError:
                continue
            total += st.st_size
            entries.append((st.st_mtime, st.st_size, entry.path))
        if total > SNAPSHOT_BUDGET:
            entries.sort(key=lambda item: item[0])
            fresh = {snapshot_path(u) for u, t in index.items() if t >= started}
            for _, size, path in entries:
                if total <= SNAPSHOT_BUDGET:
                    break
                if path not in fresh:
                    try:
                        os.remove(path)
                        total -= size
                    except FileNotFoundError:
                        pass
    except OSError:
        pass
    for uid in [u for u in index if u not in listed]:
        index.pop(uid)
    if not plugin_gone():
        write_json(SNAP_INDEX, index)


# ---- commands ------------------------------------------------------------


def verify_console(config, host, pin, key):
    """Prove the key works against the pinned console; (info, cameras)."""
    probe = {"id": "probe", "name": host, "host": host, "apiKey": key, "certSha256": pin}
    client = Protect(probe, config)
    try:
        return client.info() or {}, client.cameras()
    finally:
        close = getattr(client, "close", None)
        if close:
            close()


def default_console_name(config, existing):
    if existing.get("name") and existing.get("name") != existing.get("host"):
        return existing["name"]
    return "NVR" if config["consoles"] and not existing else "Console"


def save_console(config, existing, host, pin, key, name):
    """Add or replace a console and store its key; (entry, "keyring"|"file")."""
    consoles = config["consoles"]
    name = clean_text(name, default_console_name(config, existing), 40)
    taken = {c["id"] for c in consoles if c is not existing}
    # A console keeps its id. A new one gets an id that says nothing: ids
    # are in command lines, which every local user can read, and the name
    # ("Summer house") is not for them. (Consoles added by earlier versions
    # keep the ids those made from their names.)
    console_id = existing.get("id") if existing and existing.get("id") not in taken else None
    while not console_id or console_id in taken:
        console_id = "c" + secrets.token_hex(3)
    entry = {"id": console_id, "name": name, "host": host, "certSha256": pin}
    if existing and existing.get("id") == console_id and existing.get("certSha256") == pin:
        # A new key keeps the recordings login; a new certificate does not.
        entry.update({k: existing[k] for k in ("loginUser", "loginStore", "loginPassword") if k in existing})
    dropped = None
    if existing and not ("loginUser" in entry):
        dropped = clear_login(existing, config) if existing.get("loginUser") else None
    if existing and existing.get("keyStore") == "keyring" and existing.get("id") != console_id:
        try:
            keyring_clear(existing["id"])
        except KeyringUnavailable as error:
            print(f"Could not remove the old key from the keyring: {error}", file=sys.stderr)
    where = store_key(config, entry, key)
    if existing:
        consoles[consoles.index(existing)] = entry
    else:
        consoles.append(entry)
    save_config(config)
    if dropped:
        end_session(dropped, config)     # after the config no longer has it
    return entry, where


HOST_LABEL = re.compile(r"[A-Za-z0-9_]([A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")


def looks_like_key(label):
    """A pasted API key: a long run of letters and digits with no hyphen, or
    a shorter one mixing upper case, lower case and digits (real host names
    of that length nearly always have a hyphen)."""
    if "-" in label:
        return False
    mixed = (any(c.isupper() for c in label) and any(c.islower() for c in label)
             and any(c.isdigit() for c in label))
    return len(label) >= 30 or (len(label) >= 16 and mixed)


def typed_host(raw, config):
    """The address typed in setup: a saved console's address exactly as saved
    (older versions saved some the stricter check now refuses), else checked."""
    text = raw.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    def loose(host):
        host = host.lower()
        # ":443" is a port only on a name, an IPv4 address or "[v6]".
        if host.endswith(":443") and (host.count(":") == 1 or host.endswith("]:443")):
            host = host[:-4]
        return host
    for console in (config or {}).get("consoles", []):
        if loose(str(console.get("host", ""))) == loose(text):
            return console["host"]
    return normalize_host(raw)


def same_host(stored, host):
    """Whether a saved console address is the one typed; saved addresses from
    older versions may not pass normalize_host's checks, and must not break
    setup for every console."""
    try:
        return normalize_host(stored) == host
    except ProtectError:
        return stored.strip().lower() == host.lower()


def normalize_host(host):
    """A console address as typed, cleaned up and checked.

    Only an IP address or a host name: anything else (a pasted API key, say)
    must never reach DNS or a command line.
    """
    host = host.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    if not host:
        return ""
    name, port = host, None
    if host.startswith("["):
        name, _, rest = host[1:].partition("]")
        port = rest.removeprefix(":") or None
    elif host.count(":") == 1:
        name, port = host.split(":")
    if port is not None and not (port.isdigit() and 0 < int(port) < 65536):
        raise ProtectError("that does not look like a console address")
    try:
        ipaddress.ip_address(name)
        valid = True
    except ValueError:
        labels = name.removesuffix(".").split(".")
        valid = (len(name) <= 253 and all(HOST_LABEL.fullmatch(l) for l in labels)
                 # A single long word is far more likely a key than a host,
                 and not (len(labels) == 1 and len(name) > 24)
                 # as is any long label without a hyphen,
                 and not any(looks_like_key(l) for l in labels)
                 # and anything that starts like an IP address must be one:
                 # a key pasted after "192.168.1.1" is not a host name.
                 and not labels[0].isdigit())
    if not valid:
        raise ProtectError("that does not look like a console address (an IP address or host name)")
    if port == "443":
        host = f"[{name}]" if ":" in name else name
    return host


def cmd_setup_probe(args):
    """Panel setup, step 1: reach the console and report its certificate."""
    # The panel sends the address on stdin: command lines are readable by
    # every local user.
    host = typed_host(args.host if args.host is not None else sys.stdin.readline(4096).strip(),
                      load_config(keys=False))
    if not host:
        raise ProtectError("enter the console's address")
    try:
        pin = fetch_cert_fingerprint(host)
    except OSError as error:
        raise ProtectError(f"cannot reach {host}: {error.strerror or error}")
    config = load_config() or {"consoles": []}
    existing = next((c for c in config["consoles"] if same_host(c["host"], host)), {})
    print(json.dumps({
        "host": host,
        "fingerprint": pin,
        "existing": bool(existing),
        "changed": bool(existing.get("certSha256")) and existing["certSha256"] != pin,
        "suggestedName": default_console_name(config, existing),
    }))


def cmd_setup_save(args):
    """Panel setup, step 2: verify the key and save the console.

    The key arrives on stdin, never as an argument: command lines are
    readable by every local user. An empty key keeps an existing console's
    key (to rename it or re-pin its certificate).
    """
    key = sys.stdin.readline(4096).strip()
    # The panel sends the name on the next line, then the address and the
    # certificate's fingerprint: all off the command line.
    name = sys.stdin.readline(4096).strip() or args.name or ""
    if args.host is None:
        args.host = sys.stdin.readline(4096).strip()
    if args.pin is None:
        args.pin = sys.stdin.readline(4096).strip()
    if not re.fullmatch(r"[0-9a-f]{64}", args.pin or ""):
        raise ProtectError("the certificate's fingerprint is missing; start the setup again")
    host = typed_host(args.host, load_config(keys=False))
    if demo_on():
        raise ProtectError("demo mode is on; run `eld-unifi-protect demo off` first")
    config = load_config() or {"consoles": [], "timeoutSec": 8}
    existing = next((c for c in config["consoles"] if same_host(c["host"], host)), {})
    repinned = bool(existing.get("certSha256")) and existing["certSha256"] != args.pin
    if not key and not repinned:
        key = existing.get("apiKey", "")
    if not key:
        raise ProtectError("paste the API key" + (" again: the console's certificate changed" if repinned else ""))
    # The pin was shown to the user in step 1; refuse if the console now
    # presents anything else.
    _, cameras = verify_console(config, host, args.pin, key)
    entry, where = save_console(config, existing, host, args.pin, key, name)
    poll_cameras(config)
    print(json.dumps({
        "name": entry["name"],
        "cameras": len(cameras),
        "online": sum(1 for c in cameras if c.get("state") == "CONNECTED"),
        "keyStore": where,
    }))


def cmd_setup(args):
    if demo_on():
        # Checked first: a key verified now could not be saved.
        raise ProtectError("demo mode is on; run `eld-unifi-protect demo off` first")
    config = load_config() or {"consoles": [], "timeoutSec": 8}
    consoles = config["consoles"]
    print("UniFi Protect setup\n")
    if consoles:
        print("Configured consoles:")
        for console in consoles:
            print(f"  {console['name']}  ({console['host']})")
        print("\nEnter a new address to add a console, or an existing one to replace its key.\n")

    default_host = "" if consoles else "192.168.1.1"
    prompt = f"Console address [{default_host}]: " if default_host else "Console address: "
    host = input(prompt).strip() or default_host
    host = typed_host(host, config)
    if not host:
        raise ProtectError("no address given")
    existing = next((c for c in consoles if same_host(c["host"], host)), {})

    try:
        pin = fetch_cert_fingerprint(host)
    except OSError as error:
        raise ProtectError(f"cannot reach {host}: {error}")
    print(f"\nConsole certificate SHA-256:\n  {pin}")
    repinned = bool(existing.get("certSha256")) and existing["certSha256"] != pin
    if repinned:
        # Not the certificate we know: make the user say yes, and never
        # hand the stored key or login to it.
        print("  (this differs from the certificate pinned previously; check it on the\n"
              "   console before trusting it, and the stored key will not be reused)")
        trusted = input("Trust this certificate? [y/N] ").strip().lower() in ("y", "yes")
    else:
        trusted = input("Trust this certificate? [Y/n] ").strip().lower() in ("", "y", "yes")
    if not trusted:
        raise ProtectError("setup cancelled")

    print(
        "\nCreate an API key on this console itself (the route known to work):\n"
        f"  1. Open https://{host} in a browser and sign in.\n"
        "  2. Click Integrations in the left sidebar (at the bottom of the icon bar).\n"
        "     On older UniFi OS: Settings → scroll the tabs sideways → Integrations.\n"
        "  3. Create API Key. It is shown once; copy it before closing the dialog.\n"
        "Each console needs its own key: a gateway's key does not work on an NVR.\n"
        "If a key made in Site Manager (unifi.ui.com) is rejected, use one made here.\n"
    )
    key = getpass.getpass("API key (input hidden, paste with Super+V): ").strip()
    if not key and existing.get("apiKey") and not repinned:
        key = existing["apiKey"]
        print("  keeping the existing key")
    if not key:
        raise ProtectError("no API key given")

    info, cameras = verify_console(config, host, pin, key)
    online = sum(1 for c in cameras if c.get("state") == "CONNECTED")
    print(
        f"\nConnected to UniFi Protect {clean_text(info.get('applicationVersion'), '', 40)}".rstrip()
        + f" · {online}/{len(cameras)} camera(s) online"
    )

    default_name = existing.get("name") or ("NVR" if consoles else "Console")
    if existing.get("name") == host:
        default_name = "Console"
    name = input(f"Name for this console [{default_name}]: ").strip() or default_name
    _, where = save_console(config, existing, host, pin, key, name)
    if where == "keyring":
        print(f"API key saved in your keyring; console settings in {CONFIG_PATH}")
    else:
        print(f"No keyring available: API key saved in {CONFIG_PATH} (readable only by you)")
    poll_cameras(config)
    if len(consoles) == 1:
        print("Got another console, such as an NVR? Run `eld-unifi-protect setup` again to add it.")
    print("Click the camera icon in the bar to see your cameras.")


def cmd_consoles(args):
    config = require_config(keys=False)
    state = {c["id"]: c for c in previous_state().get("consoles", [])}
    for console in config["consoles"]:
        seen = state.get(console["id"], {})
        status = "unreachable" if seen.get("stale") else f"{seen.get('cameraCount', '?')} cameras"
        print(f"{console['id']:<16} {console['name']:<20} {console['host']:<20} {status}")


def cmd_remove(args):
    if demo_on():
        raise ProtectError("demo mode is on; run `eld-unifi-protect demo off` first")
    config = require_config()
    console = find_console(config, args.console)
    if not args.yes and input(f"Remove {console['name']} ({console['host']})? [y/N] ").strip().lower() not in ("y", "yes"):
        raise ProtectError("not changed")
    config["consoles"].remove(console)
    dropped = clear_login(console, config)
    forget_recordings(console["id"])
    forget_streams(console)
    forget_alerts(console["id"])
    if console.get("keyStore") == "keyring":
        try:
            keyring_clear(console["id"])
        except KeyringUnavailable as error:
            print(f"Could not remove the key from the keyring: {error}", file=sys.stderr)
    if config["consoles"]:
        save_config(config)
    else:
        os.remove(CONFIG_PATH)
    if dropped.get("loginUser") and not end_session(dropped, config):
        print(f"Could not sign {console['name']}'s recordings session out on the console; "
              "delete its local account to be sure it ends.", file=sys.stderr)
    # Drop its cameras from the panel now rather than on the next poll.
    state = previous_state()
    state["cameras"] = [c for c in state.get("cameras", []) if c.get("console") != console["id"]]
    write_json(STATE_PATH, state)
    poll_cameras()
    print(f"Removed {console['name']}. Revoke its API key on the console as well.")


def cmd_migrate_keys(args):
    """Move API keys between the keyring and config.json."""
    config = require_config()
    for console in config["consoles"]:
        if console.get("keyError"):
            raise ProtectError(f"{console['name']}: {console['keyError']}")
    if args.to == "keyring" and not keyring_available():
        raise ProtectError("no keyring available (Secret Service via secret-tool)")
    moved, left = 0, []
    to_clear = []
    for console in config["consoles"]:
        in_keyring = console.get("keyStore") == "keyring"
        if args.to == "keyring" and not in_keyring:
            # store_key falls back to the file when the keyring says no.
            if store_key(config, console, console["apiKey"]) == "keyring":
                moved += 1
            else:
                left.append(console["name"])
        elif args.to == "file" and in_keyring:
            console.pop("keyStore", None)
            to_clear.append(console["id"])
            moved += 1
    # Write the file before clearing the keyring, so a failed save never
    # loses a key.
    save_config(config)
    for console_id in to_clear:
        try:
            keyring_clear(console_id)
        except KeyringUnavailable as error:
            print(f"Could not remove a key from the keyring: {error}", file=sys.stderr)
    if left:
        raise ProtectError(f"{moved} key(s) moved, but the keyring refused the key for "
                           f"{', '.join(left)}; it is still in {CONFIG_PATH}")
    where = "your keyring" if args.to == "keyring" else CONFIG_PATH
    print(f"{moved} key(s) moved; all API keys are now in {where} "
          "(recordings logins stay where `login` put them)")


def camera_uid(wanted):
    """A camera's uid from its uid, id, MAC or name, online ones first."""
    found = find_cameras(previous_state().get("cameras", []), wanted)
    found.sort(key=lambda c: not c.get("online"))
    if found:
        return found[0]["uid"]
    if "_" in wanted:
        return wanted
    raise ProtectError(f"no camera {wanted!r}; see `eld-unifi-protect cameras`")


def cmd_login(args):
    """Sign in to a console's recordings with a local UniFi account.

    Interactive by default. --stdin (used by the panel) reads the username
    and the password as two lines, so the password is never an argument.
    """
    if demo_on():
        raise ProtectError("demo mode is on; run `eld-unifi-protect demo off` first")
    config = require_config()
    console = find_console(config, args.console)
    if console.get("demo"):
        raise ProtectError("demo consoles need no login")
    if args.stdin:
        user = sys.stdin.readline().strip()
        password = sys.stdin.readline().rstrip("\n")
    else:
        print(f"Recordings on {console['name']} need a local UniFi account; API keys can't fetch them.\n"
              f"Create one at https://{console['host']} → Admins & Users → Add: tick "
              "\"Restrict to local access only\" and give it a view-only Protect role.")
        user = input("Username: ").strip()
        password = getpass.getpass("Password: ")
    if not user or not password:
        raise ProtectError("enter the username and the password")
    previous = {k: console[k] for k in ("loginUser", "loginStore", "loginPassword") if k in console}
    old_session = load_sessions().get(console["id"])
    console.pop("loginStore", None)
    console.update(loginUser=user, loginPassword=password)
    # Stopped by the panel (SIGTERM)? Leave through the finally below.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    trial = ProtectSession(console, config, fresh=True)
    proven = False
    try:
        # Prove it before keeping anything: sign in and list one event. The
        # trial lives in memory only, so the saved login is untouched unless
        # this works.
        now = time.time()
        trial.events(None, now - 3600, now, limit=1)
        proven = True
    finally:
        if not proven:
            for field in ("loginUser", "loginPassword"):
                console.pop(field, None)
            console.update(previous)
            trial.logout()     # signed in but not allowed to list: sign out
        close = getattr(trial, "close", None)
        if close:
            close()
    # It works: keep it, as one step a stop signal cannot cut in half. The
    # config and password first, then the session, then the old session
    # signed out on the console.
    handlers = {sig: signal.signal(sig, signal.SIG_IGN) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        try:
            where = store_login(console, user, password)
            save_config(config)
        except BaseException:
            trial.logout()
            raise
        with sessions_lock():
            # Whatever is saved now (another helper may have signed the old
            # account in again meanwhile) is replaced, and signed out below.
            replaced = load_sessions().get(console["id"])
            set_rejected(console["id"], None)
            restore_session(console["id"], trial.session)
        old = [s for s in (old_session, replaced) if isinstance(s, dict) and s.get("token")
               and s.get("token") != (trial.session or {}).get("token")
               and s.get("expires", 0) > time.time()]      # an expired one is over already
        unconfirmed = [s for s in {s["token"]: s for s in old}.values()
                       if not logout_session(dict(console, loginUser=previous.get("loginUser") or user), s, config)]
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
    poll_cameras(config)
    if unconfirmed:
        print("The console did not confirm signing out the previous session; it may last until it "
              "expires.", file=sys.stderr)
    if args.json:
        print(json.dumps({"console": console["id"], "name": console["name"], "store": where}))
    else:
        print(f"Signed in to {console['name']} as {user}; password stored in "
              + ("your keyring." if where == "keyring" else f"{CONFIG_PATH}."))


def forget_recordings(console_id):
    """Delete what was fetched from a console; clips are not labelled by console."""
    shutil.rmtree(CLIPS_DIR, ignore_errors=True)
    shutil.rmtree(TIMELINE_DIR, ignore_errors=True)
    for name in os.listdir(RECORDINGS_DIR) if os.path.isdir(RECORDINGS_DIR) else []:
        if name.startswith(console_id + "_"):
            shutil.rmtree(os.path.join(RECORDINGS_DIR, name), ignore_errors=True)


def cmd_logout(args):
    if demo_on():
        raise ProtectError("demo mode is on; run `eld-unifi-protect demo off` first")
    config = require_config()
    console = find_console(config, args.console)
    if not console.get("loginUser"):
        print(f"No recordings login stored for {console['name']}.")
        return
    dropped = clear_login(console, config)
    save_config(config)              # first: no helper may sign in again now
    signed_out = end_session(dropped, config)
    forget_recordings(console["id"])
    poll_cameras(config)
    print(f"Signed out of {console['name']}; its login and fetched recordings are removed.")
    if not signed_out:
        print("The console did not confirm the sign-out; its session may last until it expires.",
              file=sys.stderr)


def cmd_recordings(args):
    config = require_config(api_keys=False)
    uid = camera_uid(args.camera)
    if not math.isfinite(args.hours) or not 0 < args.hours <= 24 * 31:
        raise ProtectError("--hours is a number of hours, a month at the most")
    result = recordings_for(config, uid, hours=args.hours, motion=args.motion)
    if args.json:
        print(json.dumps(result))
        return
    if result.get("needsLogin"):
        why = (f"the console turned the saved login down ({result['loginError']})"
               if result.get("loginError") else "no login for recordings")
        raise ProtectError(f"{why} on {result['consoleName']}; "
                           f"run `eld-unifi-protect login {result['console']}`")
    for event in result["events"]:
        length = f"{round(event['end'] - event['start'])} s" if event["end"] else "ongoing"
        print(f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(event['start']))}  "
              f"{event['kind']:<10} {length:>8}  --start {event['start']:.3f}"
              + (f" --end {event['end']:.3f}" if event["end"] else ""))


def cmd_clip(args):
    # The panel stops a download it no longer wants with SIGTERM; exit through
    # the finally blocks so the half-written file goes too.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    config = require_config(api_keys=False)
    uid = camera_uid(args.camera)
    if args.start is None:
        # The panel passes event times in the environment (private to this
        # user), not on the command line.
        try:
            event = json.loads(os.environ.get("ELD_UNIFI_PROTECT_EVENT") or "")
            args.start = float(event["start"])
            args.end = float(event["end"]) if event.get("end") else None
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ProtectError("give --start (and --end) for the event")
    if not math.isfinite(args.start) or (args.end is not None and not math.isfinite(args.end)):
        raise ProtectError("event times must be numbers")
    if args.output:
        need_ffprobe()
    clip = fetch_clip(config, uid, args.start, args.end, args.quality)
    if args.output:
        # By the rules a saved clip is written by: a folder nobody else can
        # change things in, a new private file, and the path told is the
        # file that was written. Copied a piece at a time, not held whole.
        with open(clip["path"], "rb") as source:
            if not opens_as_movie(source):
                raise ProtectError("what the console sent is not a movie a player can read; not written")
            source.seek(0)
            clip["path"] = write_private(args.output, source=source)
    if args.play:
        player = shutil.which("mpv")
        if not player:
            raise ProtectError("mpv is not installed: omarchy pkg add mpv")
        title = (args.title or camera_name(uid)) + " · " + time.strftime(
            "%H:%M:%S", time.localtime(args.start))
        exec_mpv(player, mpv_clip_command(player, args.sound == "on"), title, os.path.abspath(clip["path"]))
    print(json.dumps(clip) if args.json else clip["path"])


def cmd_trust_cert(args):
    config = require_config()
    targets = [find_console(config, args.console)] if args.console else config["consoles"]
    changed = False
    for console in targets:
        pin = fetch_cert_fingerprint(console["host"])
        print(f"{console['name']} ({console['host']})\n  pinned:  {console.get('certSha256')}\n  current: {pin}")
        if pin == console.get("certSha256"):
            print("  already trusted")
            continue
        # The stored API key (and recordings login) will go to whoever holds
        # this certificate: only for a fingerprint checked on the console
        # itself, never one merely seen over the same network.
        if args.pin:
            trusted = args.pin.lower().replace(":", "") == pin
            if not trusted:
                print("  not the fingerprint you gave; left as it was")
        else:
            print("  Check this fingerprint on the console itself first. If you trust it, the\n"
                  "  stored API key and recordings login will be sent to it.")
            trusted = input("  Trust the current certificate? [y/N] ").strip().lower() in ("y", "yes")
        if trusted:
            console["certSha256"] = pin
            changed = True
    if changed:
        save_config(config)
        print("Updated.")


def cmd_poll(args):
    state = poll_cameras()
    if args.print:
        print(json.dumps(state, indent=2))


def cmd_cameras(args):
    state = poll_cameras(require_config())
    for console in state.get("consoles", []):
        if console.get("error"):
            print(f"! {console['name']}: {clean_text(console['error'], 'error', 300)}", file=sys.stderr)
    for camera in state["cameras"]:
        status = "online " if camera["online"] else "OFFLINE"
        status += " hidden" if camera.get("hidden") else "       "
        print(f"{status}  {camera['uid']:<40} {camera['consoleName']:<12} {camera['name']}  ({camera['model']})")
    conflicts = [c for c in state["cameras"] if c.get("macConflict")]
    if conflicts:
        # Two consoles report one camera online: one of them may be lying.
        print("! these cameras share a MAC address across consoles; the settings saved for that\n"
              "  camera stay with the one that had them. Check which console is right: "
              + ", ".join(f"{c['name']} ({c['consoleName']})" for c in conflicts), file=sys.stderr)


def cmd_snapshot(args):
    client, camera_id = resolve_camera(require_config(), args.camera)
    try:
        data = client.snapshot(camera_id, high_quality=args.high)
    finally:
        close = getattr(client, "close", None)
        if close:
            close()
    if args.output:
        print(write_private(args.output, data=data))
        return
    # Named for the camera that was found, not for what was typed.
    out = snapshot_path(f"{client.console['id']}_{camera_id}")
    write_atomic(out, data, mode=0o600, cache=True)
    print(out)


def cmd_watch(args):
    """Snapshot loop the panel runs while it is open.

    Exits on its own when its parent (the shell) goes away, so a crashed or
    restarted shell can never leave it hammering the consoles.
    """
    parent = os.getppid()
    interval = min(3600.0, max(1.0, args.interval)) if math.isfinite(args.interval) else 3.0
    index = load_index()
    last_poll = None
    cameras = previous_state().get("cameras", [])
    config = None
    config_stamp = object()
    clients = {}

    def close_clients():
        for client in clients.values():
            close = getattr(client, "close", None)
            if close:
                close()
        clients.clear()

    try:
        while os.getppid() == parent and not plugin_gone():
            started = time.monotonic()
            try:
                demo = demo_on()
                try:
                    st = None if demo else os.stat(CONFIG_PATH)
                    file_sig = None if st is None else (st.st_mtime_ns, st.st_ino, st.st_size)
                except OSError:
                    file_sig = None
                stamp = (demo, file_sig)
                if stamp != config_stamp:
                    close_clients()
                    _key_cache.clear()
                    config = load_config()
                    all_ready = True
                    if config is not None:
                        for c in config["consoles"]:
                            if c.get("keyError"):
                                all_ready = False
                                continue
                            try:
                                clients[c["id"]] = Protect(c, config)
                            except ProtectError:
                                all_ready = False
                    # Only freeze config_stamp when every console initialized cleanly;
                    # a transiently locked keyring will be retried on subsequent rounds.
                    if config is None or all_ready:
                        config_stamp = stamp
                if config is None:
                    poll_cameras()
                    time.sleep(10)
                    continue
                if last_poll is None or started - last_poll > 60 or not cameras:
                    cameras = poll_cameras(config).get("cameras", [])
                    last_poll = started
                refresh_snapshots(config, cameras, index, clients=clients)
            except (ProtectError, OSError):
                pass    # a full disk or a bad round must not end the loop
            time.sleep(max(0.2, interval - (time.monotonic() - started)))
    finally:
        close_clients()


def cmd_stream(args):
    client, camera_id = resolve_camera(require_config(), args.camera)
    try:
        print(client.stream_url(camera_id, args.quality))
    finally:
        close = getattr(client, "close", None)
        if close:
            close()


# The wall kills a `streams` run it has waited 30 s for (streamBatchWait in
# wall/shell.qml), and asks one console per run. The run ends itself before
# that, with what it has: its key looked up first (secret-tool's own limit
# is 10 s, and it ends its child), then STREAMS_SECONDS for the rest.
STREAMS_SECONDS = 15
STREAMS_START = 10          # no camera's lookup is begun later than this


def cmd_streams(args):
    """Stream addresses for several cameras, one JSON line per camera as each is found.

    {"uid": ..., "url": ..., "vouched": bool, "checkedAt": seconds} for
    each camera asked about that could be looked up ("url" is "" when it
    could not). Lines come as each console answers, so a slow console holds
    back only its own cameras, and the run ends STREAMS_SECONDS after its
    keys were looked up, whatever is left. Only the keys of the consoles
    asked about are looked up.

    "vouched" is this helper's word that the relay behind the address is
    running: looked at as the last thing before the line is printed, and
    the address must be on that very relay. "checkedAt" is when it looked
    (this helper's clock). The window connects to a vouched address
    straight away for a while from then; one not vouched it asks about
    again.
    """
    wanted = []
    clients = {}
    lines = queue.Queue()
    asked = {str(uid).partition("_")[0] for uid in args.cameras}
    # Before the time limit below: a lookup that times out ends its own
    # secret-tool, which a limit cutting it short would leave behind.
    config = require_config(only=asked)
    by_id = {c["id"]: c for c in config["consoles"]}

    def out_of_time(*_):
        try:
            sys.stdout.flush()
        except (OSError, ValueError, RuntimeError):
            pass        # a line cut off mid-write is not JSON: the window drops it
        os._exit(0)     # without waiting for lookups still under way
    # Ends on time even while a lookup holds the main thread (a lock).
    previous = signal.signal(signal.SIGALRM, out_of_time)
    signal.setitimer(signal.ITIMER_REAL, STREAMS_SECONDS)
    try:
        _streams(args, config, by_id, wanted, clients, lines)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        for client in clients.values():
            close = getattr(client, "close", None)
            if close:
                close()


def _streams(args, config, by_id, wanted, clients, lines):
    for uid in dict.fromkeys(args.cameras):
        console_id, sep, camera_id = str(uid).partition("_")
        if not sep or not CAMERA_ID.fullmatch(camera_id):
            continue
        console = by_id.get(console_id)
        if console is None:
            continue
        if console_id not in clients:
            try:
                clients[console_id] = Protect(console, config)
            except ProtectError:
                continue
        wanted.append({"uid": uid, "console": console_id, "id": camera_id})

    def resolve_one(item):
        try:
            url = clients[item["console"]].stream_url(item["id"], args.quality)
        except ProtectError:
            url = None
        lines.put((item, url))      # at once, not when its console is done
        return url

    def run_all():
        try:
            for _ in each_console(wanted, resolve_one, 2, STREAMS_START):
                pass
        finally:
            lines.put(None)
    threading.Thread(target=run_all, daemon=True).start()

    answered = set()
    while len(answered) < len(wanted):
        got = lines.get()
        if got is None:
            break
        item, url = got
        answered.add(item["uid"])
        url = url if isinstance(url, str) else ""
        vouched, checked = False, 0
        if url.startswith("rtsp://"):
            try:
                with RELAY_START_LOCK, relay_guard():
                    relay = _ensure_relay()     # renews its lease
                checked = time.time()
                vouched = url.startswith(f"rtsp://127.0.0.1:{relay['port']}/{relay['token']}/")
            except (ProtectError, OSError, KeyError):
                vouched = False
        print(json.dumps({"uid": item["uid"], "url": url, "vouched": vouched,
                          "checkedAt": checked if vouched else 0}), flush=True)
    # Cameras each_console never began (their console's time was up).
    for item in wanted:
        if item["uid"] not in answered:
            print(json.dumps({"uid": item["uid"], "url": "", "vouched": False, "checkedAt": 0}), flush=True)


def mpv_command(player, sound=True):
    """The mpv command line for one camera; the URL and title come on stdin."""
    input_conf = os.path.join(PLUGIN_DIR, "mpv", "input.conf")
    return [
        player,
        "--no-terminal",
        # Scroll to zoom, Ctrl+arrows to pan, Ctrl+0 to reset; mpv's own
        # bindings (f for fullscreen, m for mute, q to quit) still apply.
        f"--input-conf={input_conf}",
        # A camera stream that drops (Wi-Fi, firmware update, console
        # restart) ends the "file"; looping it reconnects instead of closing.
        "--loop-file=inf",
        "--title=${playlist/0/title}",
        "--force-window=immediate",
        "--profile=low-latency",
        *([] if sound else ["--untimed"]),
        "--cache=no",
        "--rtsp-transport=tcp",
        # mpv decodes on the CPU unless told otherwise; a 4K stream costs
        # roughly a third of a core that way, against a few percent on the GPU.
        "--hwdec=auto-safe",
        # One camera on its own: sound on unless asked otherwise (m toggles).
        f"--mute={'no' if sound else 'yes'}",
        "--keep-open=no",
        "--x11-name=eld-unifi-protect",
        "--wayland-app-id=eld-unifi-protect",
        # The URL carries the relay token, and the title names the camera.
        # Command lines are readable by every local user through
        # /proc/<pid>/cmdline, so both go to mpv as a playlist on stdin.
        "--playlist=-",
    ]


def camera_name(uid):
    """A camera's name from the last camera list, for window titles."""
    for camera in previous_state().get("cameras", []):
        if camera.get("uid") == uid or camera.get("id") == uid:
            return camera.get("name") or "UniFi Protect"
    return "UniFi Protect"


def mpv_playlist(title, target):
    """A one-entry M3U playlist: the window title, then target."""
    title = clean_text(title, "UniFi Protect", 200)
    if "\n" in target or "\r" in target or target.startswith("#"):
        raise ProtectError("unexpected media location")
    return f"#EXTM3U\n#EXTINF:-1,{title}\n{target}\n".encode()


def exec_mpv(player, command, title, target):
    """Replace this process with mpv, playing target under title.

    Both travel as a playlist on stdin, where no other user can read them.
    mpv's window title is that entry's title (${playlist/0/title}); not
    ${media-title}, which a stream's own metadata overrides.
    """
    playlist = mpv_playlist(title, target)
    read_fd, write_fd = os.pipe()
    os.write(write_fd, playlist)
    os.close(write_fd)
    os.dup2(read_fd, 0)
    os.close(read_fd)
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)   # the player's own business
    os.execv(player, command)


def play_live(player, command, title, url):
    """mpv on a live stream, for as long as the relay it plays from is ours.

    The player is given an address on this machine and reconnects to it
    when the stream drops. Should the relay die, that port is free for any
    local user to listen on, and the player could not tell: it would show
    whatever is served there under the camera's name. So this process
    stays as the player's parent and ends it once the relay that gave the
    address is no longer running (known by the lock only this user's relay
    can hold, never by the port). It looks every two seconds: the time in
    which the player could reach someone else's listener is cut to that,
    not to nothing.
    """
    if not url.startswith("rtsp://127.0.0.1:"):
        exec_mpv(player, command, title, url)   # demo mode's file: nothing to watch over
    relay = read_relay_info()
    # The relay the address is on, running now: or no player at all.
    if not relay_alive(relay) or not url.startswith(f"rtsp://127.0.0.1:{relay.get('port')}/"):
        raise ProtectError("the stream relay stopped; try again")
    playlist = mpv_playlist(title, url)
    read_fd, write_fd = os.pipe()
    os.write(write_fd, playlist)
    os.close(write_fd)

    # Should this process be killed outright, the player ends too
    # (PR_SET_PDEATHSIG). The library is loaded here, before the fork: the
    # child only makes the one call.
    try:
        import ctypes
        prctl = ctypes.CDLL(None).prctl
    except Exception:
        prctl = None
    supervisor = os.getpid()

    def with_me():
        if prctl is not None:
            prctl(1, int(signal.SIGTERM))
            if os.getppid() != supervisor:      # gone already, before the call
                os._exit(1)
    try:
        child = subprocess.Popen(command, stdin=read_fd, preexec_fn=with_me)
    finally:
        os.close(read_fd)
    for number in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(number, lambda *_: child.terminate())
    while True:
        try:
            code = child.wait(2)
            break
        except subprocess.TimeoutExpired:
            now = read_relay_info()
            if relay_alive(now) and (now.get("pid"), now.get("started")) == (relay.get("pid"), relay.get("started")):
                continue
            child.terminate()
            try:
                code = child.wait(5)
            except subprocess.TimeoutExpired:
                child.kill()
                code = child.wait()
            break
    sys.exit(code if code >= 0 else 1)


def cmd_live(args):
    client, camera_id = resolve_camera(require_config(), args.camera)
    try:
        url = client.stream_url(camera_id, args.quality)
    finally:
        close = getattr(client, "close", None)
        if close:
            close()
    player = shutil.which("mpv")
    if not player:
        raise ProtectError("mpv is not installed: omarchy pkg add mpv")
    title = args.title or camera_name(args.camera)
    play_live(player, mpv_command(player, args.sound == "on"), title, url)


def cmd_open(args):
    config = require_config(keys=False)
    console = find_console(config, args.console) if args.console else config["consoles"][0]
    subprocess.Popen(
        ["xdg-open", f"https://{console['host']}/protect/dashboard"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )


def cmd_doctor(args):
    ok = True

    def report(good, label, detail=""):
        nonlocal ok
        ok = ok and good
        # Details can quote the console: printable text only.
        detail = clean_text(detail, "", 300)
        print(("  ok   " if good else "  FAIL ") + label + (f" — {detail}" if detail else ""))

    config = load_config()
    report(config is not None, "config", CONFIG_PATH if config else "run `eld-unifi-protect setup`")
    report(shutil.which("mpv") is not None, "mpv installed (pop-out player)")
    report(shutil.which("ffprobe") is not None, "ffprobe installed (checks a clip before it is saved)")
    try:
        runtime_room(0)
        report(True, "room in the runtime folder (pictures and clips are kept there)")
    except ProtectError as error:
        # Why the panel's pictures stand still, when they do.
        report(False, "room in the runtime folder", str(error))
    for console in (config or {}).get("consoles", []):
        print(f"\n{console['name']} ({console['host']})")
        store = "keyring" if console.get("keyStore") == "keyring" else f"file ({CONFIG_PATH})"
        report(not console.get("keyError"), "API key stored in " + store, console.get("keyError", ""))
        try:
            pin = fetch_cert_fingerprint(console["host"])
            report(pin == console.get("certSha256"), "certificate matches pin")
        except OSError as error:
            report(False, "console reachable", str(error))
            continue
        try:
            client = Protect(console, config)
            try:
                info = client.info() or {}
                report(True, "API key accepted", "Protect " + str(info.get("applicationVersion", "?")))
                cameras = client.cameras()
                online = sum(1 for c in cameras if c.get("state") == "CONNECTED")
                report(True, "cameras", f"{online}/{len(cameras)} online")
            finally:
                close = getattr(client, "close", None)
                if close:
                    close()
        except ProtectError as error:
            report(False, "API", str(error))
        if console.get("loginUser"):
            try:
                now = time.time()
                session = ProtectSession(console, config)
                try:
                    session.events(None, now - 3600, now, limit=1)
                finally:
                    close = getattr(session, "close", None)
                    if close:
                        close()
                report(True, "recordings login", console["loginUser"])
            except (ProtectError, KeyringUnavailable) as error:
                report(False, "recordings login", str(error))
        else:
            print("  --   recordings: no login (optional; `eld-unifi-protect login`)")
    sys.exit(0 if ok else 1)


def cmd_hide(args, hide=True):
    refuse_in_demo()
    keys = set()
    for wanted in args.cameras:
        matches = find_known_cameras(wanted)
        if not matches:
            raise ProtectError(f"no camera {wanted!r}; see `eld-unifi-protect cameras`")
        for camera in matches:
            keys.add(camera_key(camera))
            print(("hidden   " if hide else "visible  ") + camera["name"] + "  ·  " + camera["consoleName"])
    update_prefs(lambda p: p.update(hidden=sorted(set(p["hidden"]) | keys if hide
                                                  else set(p["hidden"]) - keys)))
    reapply_prefs_to_state()


def cmd_unhide(args):
    if args.all:
        update_prefs(lambda p: p.update(hidden=[]))
        reapply_prefs_to_state()
        print("all cameras visible")
        return
    if not args.cameras:
        raise ProtectError("name a camera, or pass --all")
    cmd_hide(args, hide=False)


def cmd_read_only(args):
    prefs = load_prefs()
    if args.mode != "status":
        prefs["readOnly"] = args.mode == "on"
        update_prefs(lambda p: p.update(readOnly=prefs["readOnly"]))
        # Cached URLs may include fallbacks chosen under the other setting.
        try:
            os.remove(STREAM_CACHE)
        except FileNotFoundError:
            pass
    if prefs["readOnly"]:
        print("read-only: on; only streams already enabled in Protect are used")
    else:
        print("read-only: off; the plugin enables a camera's stream when one is needed")


def cmd_favorite(args):
    refuse_in_demo()
    if args.clear or not args.camera:
        update_prefs(lambda p: p.update(favorite=""))
        reapply_prefs_to_state()
        print("no favourite camera")
        return
    matches = find_known_cameras(args.camera)
    if len(matches) != 1:
        raise ProtectError(f"{args.camera!r} matches {len(matches)} cameras; use its id "
                           "from `eld-unifi-protect cameras`")
    update_prefs(lambda p: p.update(favorite=camera_key(matches[0])))
    reapply_prefs_to_state()
    print(f"favourite: {matches[0]['name']}  ·  {matches[0]['consoleName']}")


def cmd_hide_offline(args):
    refuse_in_demo()
    def change(p):
        p["hideOffline"] = (not p["hideOffline"]) if args.mode == "toggle" else args.mode == "on"
        return p["hideOffline"]
    hidden = update_prefs(change)
    reapply_prefs_to_state()
    print("offline cameras " + ("hidden" if hidden else "shown"))


WALL_DIR = os.path.join(PLUGIN_DIR, "wall")
WALL_CONFIG = os.path.join(RUNTIME_DIR, "wall.json")
WALL_PID = os.path.join(RUNTIME_DIR, "wall.pid")
# The timeline is the same Quickshell config in another window of its own.
# It is started from a folder of its own, holding only a link to the wall's
# shell.qml, which makes it a different config to Quickshell: the wall and
# the timeline can be open side by side, and --no-duplicate still stops a
# second copy of either. The folder is made at launch in the runtime
# directory (Omarchy allows no links inside a plugin).
TIMELINE_QML_DIR = os.path.join(RUNTIME_DIR, "timeline-shell")
TIMELINE_CONFIG = os.path.join(RUNTIME_DIR, "timeline.json")
TIMELINE_PID = os.path.join(RUNTIME_DIR, "timeline.pid")
WALL_ARGV = ["--no-duplicate", "--path", WALL_DIR]
TIMELINE_ARGV = ["--no-duplicate", "--path", TIMELINE_QML_DIR]


def process_start_time(pid):
    """A process's start time in clock ticks since boot (stat field 22)."""
    with open(f"/proc/{pid}/stat") as handle:
        # The command name (field 2) may hold spaces and parentheses.
        return int(handle.read().rsplit(")", 1)[1].split()[19])


def running_wall(pid_path=None, arguments=None):
    """The wall's pid, only if that process is still exactly our wall.

    Given the timeline's pid file and arguments, the same for the timeline.

    wall.pid outlives the wall, and pids get reused: a stale one must never
    make the toggle kill some other process (such as the Omarchy shell).
    """
    try:
        with open(pid_path or WALL_PID) as handle:
            values = [int(v) for v in handle.read().split()]
        # "pid started"; a bare pid is from before 0.4.2, still checked by
        # its exact command line.
        pid, started = values if len(values) == 2 else (values[0], None)
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            argv = handle.read().split(b"\0")[:-1]
        if (argv[1:] == [a.encode() for a in arguments or WALL_ARGV]
                and os.path.basename(argv[0]) in (b"quickshell", b"qs")
                and started in (None, process_start_time(pid))):
            return pid
    except (OSError, ValueError, IndexError):
        pass
    return None


# The wall window's title, matched by the Hyprland rule below. wall/shell.qml
# sets the same title; keep the two in step.
WALL_WINDOW_TITLE = "UniFi Protect Wall"
TIMELINE_WINDOW_TITLE = "UniFi Protect Timeline"


def register_wall_window_rule(title=WALL_WINDOW_TITLE, name="wall"):
    """Ask Hyprland to maximize the wall window when it opens.

    A rule that matches only the wall's title, registered at runtime: it
    never touches another window and writes nothing to the user's config.
    It is registered once per Hyprland session and remembered in a Lua
    global, because registering it again on every launch disabled it.
    Reloading the config clears both, so the next launch registers it anew.
    Best effort: without Hyprland, or with an older one, the wall still
    opens, just not maximized.
    """
    rule = (
        f"if not _G.eld_unifi_protect_{name}_rule then "
        f"_G.eld_unifi_protect_{name}_rule = hl.window_rule({{ "
        f"match = {{ title = '^{title}$' }}, maximize = true }}) "
        "end"
    )
    hyprctl = shutil.which("hyprctl")
    if not hyprctl:
        return
    try:
        run_tool([hyprctl, "eval", rule], 5, keep=0)
    except (ToolTimeout, OSError):
        pass    # best effort: the window opens all the same


def cmd_wall(args):
    """Fullscreen live grid of every online camera, in its own process.

    Running it again while it is up closes it, so one keybinding toggles it.
    """
    open_wall(args, timeline=False)


def cmd_timeline(args):
    """The camera grid with a timeline to scrub through recordings.

    A window of its own, apart from the wall. Running it again closes it;
    with --at it opens (or reopens) at that moment instead.
    """
    if args.at is None and os.environ.get("ELD_UNIFI_PROTECT_EVENT"):
        # The panel passes the moment in the environment (private to this
        # user), not on the command line, as it does for `clip`.
        try:
            args.at = float(json.loads(os.environ["ELD_UNIFI_PROTECT_EVENT"])["start"])
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ProtectError("give --at for the moment to open at")
    if args.at is not None and not math.isfinite(args.at):
        raise ProtectError("--at must be a time in Unix seconds")
    try:
        open_wall(args, timeline=True)
    except ProtectError as error:
        # Started from the panel or a keybinding, nobody reads stderr.
        if not sys.stderr.isatty():
            # Straight to the notification service, as alerts go: what
            # went wrong may name a console, and is in no command line.
            try:
                asyncio.run(asyncio.wait_for(send_desktop_notification(
                    "Timeline", plain_text(clean_text(str(error), "could not open", 300))), 5))
            except (OSError, ProtectError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError):
                pass
        raise


def link_timeline_shell():
    """Make the timeline's config folder: a link to the wall's shell.qml."""
    os.makedirs(TIMELINE_QML_DIR, mode=0o700, exist_ok=True)
    link = os.path.join(TIMELINE_QML_DIR, "shell.qml")
    fresh = f"{link}.{os.getpid()}.tmp"
    try:
        os.symlink(os.path.join(WALL_DIR, "shell.qml"), fresh)
        os.replace(fresh, link)     # over whatever was there, a link or not
    finally:
        if os.path.lexists(fresh):
            os.remove(fresh)


def open_wall(args, timeline):
    pid_path, arguments = (TIMELINE_PID, TIMELINE_ARGV) if timeline else (WALL_PID, WALL_ARGV)
    at = getattr(args, "at", None)
    pid = running_wall(pid_path, arguments)
    if pid and at is not None and not args.close:
        # Open at another moment: a fresh window, once the old one is gone.
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        deadline = time.monotonic() + 5
        while running_wall(pid_path, arguments) and time.monotonic() < deadline:
            time.sleep(0.05)
        if running_wall(pid_path, arguments):
            # A second one would exit at once, leaving this one unreachable.
            raise ProtectError("the timeline is slow to close; try again")
        pid = None
    if args.close:
        if pid:
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        return
    if pid:
        if args.no_toggle:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass  # closed on its own just now
        return

    config = require_config()
    state = poll_cameras(config)
    cameras = [c for c in state.get("cameras", []) if c.get("online") and not c.get("hidden")]
    if not cameras:
        raise ProtectError("no cameras online")
    if timeline and not any(has_login(c) for c in config["consoles"]):
        raise ProtectError("the timeline plays recordings, which need a sign-in; "
                           "run `eld-unifi-protect login` first")
    clients = {c["id"]: Protect(c, config) for c in config["consoles"]}
    qualities = list(dict.fromkeys([args.quality, args.focus_quality]))

    def resolve(camera):
        try:
            urls = clients[camera["console"]].stream_urls(camera["id"], qualities)
            return dict(camera, grid=urls[args.quality], focus=urls[args.focus_quality])
        except ProtectError as error:
            return dict(camera, error=str(error))
        except Exception:      # one console's nonsense must not stop the wall
            return dict(camera, error="console sent something unexpected")

    try:
        resolved = {camera["uid"]: tile for camera, tile in each_console(cameras, resolve, 2, WALL_RESOLVE)}
    finally:
        for client in clients.values():
            close = getattr(client, "close", None)
            if close:
                close()
    tiles = [resolved.get(camera["uid"]) or dict(camera, error="the console was too slow to answer")
             for camera in cameras]

    # The window connects to these addresses without asking again, for a
    # while after `vouchedAt`. That is this helper's own word, given last
    # of all: the addresses were made over some time (a console may have
    # been slow to answer), and the relay stays up only a minute after it
    # was last looked to. So the relay is looked to once more here, and
    # every address must be on it; otherwise nothing is vouched for (0),
    # and the window asks for each address before it connects.
    vouched = 0
    addresses = [tile[key] for tile in tiles for key in ("grid", "focus")
                 if isinstance(tile.get(key), str) and tile[key].startswith("rtsp://")]
    if addresses:
        try:
            with RELAY_START_LOCK, relay_guard():
                relay = _ensure_relay()
            if all(address.startswith(f"rtsp://127.0.0.1:{relay['port']}/{relay['token']}/")
                   for address in addresses):
                vouched = time.time()
        except (ProtectError, OSError, KeyError):
            pass

    # The URLs embed per-camera access tokens: keep the file private.
    wall_config = TIMELINE_CONFIG if timeline else WALL_CONFIG
    write_json(wall_config, {
        "cameras": tiles,
        "snapshotDir": SNAP_DIR,
        "multiConsole": len(config["consoles"]) > 1,
        # Sound for an enlarged camera; grid tiles never play any.
        "sound": args.sound == "on",
        # For fresh URLs when a stream keeps failing (say, a relay restart).
        "cli": SCRIPT_PATH,
        "gridQuality": args.quality,
        "focusQuality": args.focus_quality,
        "layout": args.layout,
        # The timeline: recordings beside live, and where to start.
        "timeline": timeline,
        "at": at,
        "vouchedAt": vouched,
        "playbackQuality": getattr(args, "playback_quality", "low"),
        "consoles": {c["id"]: c["name"] for c in config["consoles"]},
    })
    quickshell = shutil.which("quickshell") or shutil.which("qs")
    if not quickshell:
        raise ProtectError("quickshell is not installed")
    if timeline:
        link_timeline_shell()
    if args.mode == "window":
        if timeline:
            register_wall_window_rule(TIMELINE_WINDOW_TITLE, "timeline")
        else:
            register_wall_window_rule()
    env = dict(os.environ, ELD_UNIFI_PROTECT_WALL=wall_config,
               ELD_UNIFI_PROTECT_WALL_MODE=args.mode)
    env.pop("ELD_UNIFI_PROTECT_EVENT", None)
    process = subprocess.Popen(
        [quickshell] + arguments,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    write_atomic(pid_path, f"{process.pid} {process_start_time(process.pid)}")


def private_dir_problem(path):
    """Why path is not a private directory of ours, or None if it is."""
    try:
        info = os.lstat(path)
    except OSError as error:
        return f"cannot use {path}: {error.strerror}"
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        return f"{path} is not a directory"
    if info.st_uid != os.getuid():
        return f"{path} is not owned by you"
    if info.st_mode & 0o077:
        return f"{path} is accessible to other users"
    return None


OUTPUT_MAX = 4 * 1024 * 1024    # all a command prints; the panel holds it whole


class CappedOutput:
    """Standard output, or the error stream, with an end to it.

    The panel collects what a command prints before it looks at it, in the
    process that draws the bar and the lock screen. Whatever a command
    prints is bounded where it is made; this bounds the sum, in one place,
    whatever the command: past OUTPUT_MAX nothing more is written and the
    command ends.
    """

    def __init__(self, stream, limit=OUTPUT_MAX):
        self.stream, self.left = stream, limit

    def write(self, text):
        self.left -= len(text.encode("utf-8", "replace"))     # bytes, as the reader holds them
        if self.left < 0:
            self.stream.flush()
            os._exit(1)
        return self.stream.write(text)

    def __getattr__(self, name):
        return getattr(self.stream, name)


def check_own_dirs():
    """The config and state folders, where they exist, must be ours alone to write.

    What is read back from them is trusted (which consoles, their pins,
    which logins were rejected). They may be links (a dotfiles setup), but
    what they lead to must be this user's folder, writable by nobody else.
    """
    for path in (CONFIG_DIR, STATE_DIR):
        try:
            info = os.stat(path)
        except FileNotFoundError:
            continue
        except OSError as error:
            raise ProtectError(f"cannot use {path}: {error.strerror}")
        if not stat.S_ISDIR(info.st_mode):
            raise ProtectError(f"{path} is not a folder")
        if info.st_uid != os.getuid():
            raise ProtectError(f"{path} is not owned by you")
        if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise ProtectError(f"{path} is writable by other users; make it yours alone (chmod go-w)")


def check_runtime_dir():
    if not RUNTIME_BASE:
        raise ProtectError("XDG_RUNTIME_DIR is not set; it is needed for a private runtime directory")
    problem = private_dir_problem(RUNTIME_BASE)
    if problem:
        raise ProtectError(problem)
    try:
        os.mkdir(RUNTIME_DIR, 0o700)
    except FileExistsError:
        # Earlier versions let os.makedirs create this as a side effect of a
        # deeper path, with default 0755 permissions. If it is our own real
        # directory, tighten it rather than refuse to run.
        info = os.lstat(RUNTIME_DIR)
        if stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid():
            os.chmod(RUNTIME_DIR, 0o700)
    problem = private_dir_problem(RUNTIME_DIR)
    if problem:
        raise ProtectError(problem)


class _VersionAction(argparse.Action):
    """Read manifest.json lazily only when --version is actually requested."""

    def __init__(self, option_strings, dest=argparse.SUPPRESS, default=argparse.SUPPRESS, help=None):
        super().__init__(option_strings=option_strings, dest=dest, default=default, nargs=0, help=help)

    def __call__(self, parser, namespace, values, option_string=None):
        parser._print_message(f"{parser.prog} {plugin_version()}\n", sys.stdout)
        parser.exit(0)


def main():
    # Children are waited for by this helper itself, whatever it inherited.
    signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    parser = argparse.ArgumentParser(prog="eld-unifi-protect", description=__doc__.splitlines()[0])
    parser.add_argument("--version", action=_VersionAction, help="show program's version number and exit")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="add a console, or replace a console's key").set_defaults(func=cmd_setup)
    sub.add_parser("consoles", help="list configured consoles").set_defaults(func=cmd_consoles)
    p = sub.add_parser("setup-probe", help=argparse.SUPPRESS)
    p.add_argument("host", nargs="?")
    p.set_defaults(func=cmd_setup_probe)
    p = sub.add_parser("setup-save", help=argparse.SUPPRESS)
    p.add_argument("--host")
    p.add_argument("--pin")
    p.add_argument("--name")
    p.set_defaults(func=cmd_setup_save)
    p = sub.add_parser("remove", help="remove a console")
    p.add_argument("console", help="console id, name or address")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(func=cmd_remove)
    p = sub.add_parser("migrate-keys", help="move API keys to the keyring, or back to the config file")
    p.add_argument("--to", choices=("keyring", "file"), default="keyring")
    p.set_defaults(func=cmd_migrate_keys)
    p = sub.add_parser("trust-cert", help="re-pin a console certificate you have checked")
    p.add_argument("console", nargs="?")
    p.add_argument("--pin", help="re-pin only if the console now presents this SHA-256 fingerprint")
    p.set_defaults(func=cmd_trust_cert)
    p = sub.add_parser("poll", help="refresh the state file")
    p.add_argument("--print", action="store_true")
    p.set_defaults(func=cmd_poll)
    sub.add_parser("cameras", help="list cameras").set_defaults(func=cmd_cameras)
    p = sub.add_parser("snapshot", help="save a camera snapshot")
    p.add_argument("camera")
    p.add_argument("-o", "--output")
    p.add_argument("--high", action="store_true", help="request a full-resolution snapshot")
    p.set_defaults(func=cmd_snapshot)
    p = sub.add_parser("watch", help="refresh snapshots in a loop (used by the panel)")
    p.add_argument("--interval", type=float, default=3)
    p.set_defaults(func=cmd_watch)
    p = sub.add_parser("stream", help="print a camera's RTSPS URL")
    p.add_argument("camera")
    p.add_argument("--quality", choices=QUALITIES, default="medium")
    p.set_defaults(func=cmd_stream)
    p = sub.add_parser("streams", help=argparse.SUPPRESS)
    p.add_argument("cameras", nargs="+")
    p.add_argument("--quality", choices=QUALITIES, default="medium")
    p.set_defaults(func=cmd_streams)
    p = sub.add_parser("live", help="play a camera in mpv")
    p.add_argument("camera")
    p.add_argument("--quality", choices=QUALITIES, default="high")
    p.add_argument("--title")
    p.add_argument("--sound", choices=("on", "off"), default="on", help="start with sound (default on)")
    p.set_defaults(func=cmd_live)
    p = sub.add_parser("hide", help="hide cameras from the panel and wall")
    p.add_argument("cameras", nargs="+", help="camera name, id or MAC")
    p.set_defaults(func=cmd_hide)
    p = sub.add_parser("unhide", help="show hidden cameras again")
    p.add_argument("cameras", nargs="*")
    p.add_argument("--all", action="store_true")
    p.set_defaults(func=cmd_unhide)
    p = sub.add_parser("read-only", help="never change anything on the consoles (no enabling streams)")
    p.add_argument("mode", choices=("on", "off", "status"), nargs="?", default="status")
    p.set_defaults(func=cmd_read_only)
    p = sub.add_parser("alert", help="arm a camera for alerts, list armed cameras, or --ack")
    p.add_argument("camera", nargs="?")
    p.add_argument("--on", help=f"comma-separated triggers ({', '.join(ALERT_TRIGGERS)}); "
                                f"default {','.join(DEFAULT_TRIGGERS)}")
    p.add_argument("--off", action="store_true", help="disarm the camera")
    p.add_argument("--ack", action="store_true", help="acknowledge all current alerts")
    p.add_argument("--clear", action="store_true", help="clear the alert log")
    p.add_argument("--notify", choices=("on", "off"), help="desktop notifications for alerts")
    p.set_defaults(func=cmd_alert)
    p = sub.add_parser("events", help="listen for alerts on armed cameras (started by the panel)")
    p.add_argument("--follow-parent", action="store_true", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_events)
    p = sub.add_parser("login", help="sign in to a console's recordings with a local UniFi account")
    p.add_argument("console", nargs="?")
    p.add_argument("--stdin", action="store_true", help="read username and password as two lines")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_login)
    p = sub.add_parser("enabled-streams", help="list the streams the plugin switched on in Protect")
    p.set_defaults(func=cmd_enabled_streams)
    p = sub.add_parser("stop", help="stop the wall, the stream relay and the alert listener")
    p.add_argument("--sign-out", action="store_true", help="also end every recordings session")
    p.set_defaults(func=cmd_stop)
    p = sub.add_parser("logout", help="remove a console's recordings login")
    p.add_argument("console", nargs="?")
    p.set_defaults(func=cmd_logout)
    p = sub.add_parser("recordings", help="list a camera's recent detections")
    p.add_argument("camera", help="camera uid or name")
    p.add_argument("--hours", type=float, default=24)
    p.add_argument("--motion", action="store_true", help="include plain motion events")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_recordings)
    p = sub.add_parser("clip", help="fetch the recording of an event (see `recordings`)")
    p.add_argument("camera", help="camera uid or name")
    p.add_argument("--start", type=float, help="event start, Unix seconds "
                   "(or ELD_UNIFI_PROTECT_EVENT='{\"start\": …, \"end\": …}')")
    p.add_argument("--end", type=float, help="event end; omit for one still in progress")
    p.add_argument("--quality", choices=QUALITIES, default="medium")
    p.add_argument("-o", "--output", help="also save a copy here")
    p.add_argument("--play", action="store_true", help="play it in mpv")
    p.add_argument("--title")
    p.add_argument("--sound", choices=("on", "off"), default="on")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=cmd_clip)
    p = sub.add_parser("demo", help="made-up cameras for screenshots and trying the plugin")
    p.add_argument("mode", choices=("on", "off", "status"), nargs="?", default="status")
    p.set_defaults(func=cmd_demo)
    p = sub.add_parser("favorite", help="set the camera the panel opens on (or --clear)")
    p.add_argument("camera", nargs="?")
    p.add_argument("--clear", action="store_true")
    p.set_defaults(func=cmd_favorite)
    p = sub.add_parser("hide-offline", help="hide cameras that are offline")
    p.add_argument("mode", choices=("on", "off", "toggle"))
    p.set_defaults(func=cmd_hide_offline)
    sub.add_parser("relay", help="run the encrypted stream relay (started on demand)").set_defaults(func=cmd_relay)
    p = sub.add_parser("wall", help="toggle a live grid of all cameras")
    p.add_argument("--quality", choices=QUALITIES, default="medium", help="stream for grid tiles")
    p.add_argument("--focus-quality", choices=QUALITIES, default="high", help="stream for an enlarged camera")
    p.add_argument("--no-toggle", action="store_true", help="do nothing if already open")
    p.add_argument("--close", action="store_true", help="close it if open; never open it")
    p.add_argument("--mode", choices=("window", "overlay"), default="window",
                   help="window: maximized, keeps workspaces and the bar (default); "
                        "overlay: covers everything")
    p.add_argument("--sound", choices=("on", "off"), default="on",
                   help="sound for an enlarged camera (default on); tiles are always silent")
    p.add_argument("--layout", type=wall_layout, default="auto",
                   help="auto (default: fits the camera count, and a portrait screen's shape), "
                        "row, column, a grid such as 3x3 or 2x4, or 1+5 / 1+7 (one large camera); "
                        "grids and 1+N page when cameras outnumber tiles. Not read from the "
                        "wallLayout setting; G cycles presets on the wall")
    p.set_defaults(func=cmd_wall)

    p = sub.add_parser("timeline", help="toggle the camera grid with a timeline of recordings")
    p.add_argument("--at", type=float, help="open at this moment, Unix seconds (see `recordings`)")
    p.add_argument("--quality", choices=QUALITIES, default="medium", help="live stream for grid tiles")
    p.add_argument("--focus-quality", choices=QUALITIES, default="high",
                   help="stream and recordings for an enlarged camera")
    p.add_argument("--playback-quality", choices=QUALITIES, default="low",
                   help="recordings in grid tiles")
    p.add_argument("--no-toggle", action="store_true", help="do nothing if already open")
    p.add_argument("--close", action="store_true", help="close it if open; never open it")
    p.add_argument("--mode", choices=("window", "overlay"), default="window",
                   help="window: maximized, stays on its workspace. overlay: covers everything")
    p.add_argument("--sound", choices=("on", "off"), default="on",
                   help="sound for an enlarged camera, live or recorded")
    p.add_argument("--layout", type=wall_layout, default="auto", help="as for `wall`")
    p.set_defaults(func=cmd_timeline)

    p = sub.add_parser("timeline-serve", help=argparse.SUPPRESS)
    p.set_defaults(func=cmd_timeline_serve)
    p = sub.add_parser("open", help="open Protect in the browser")
    p.add_argument("console", nargs="?")
    p.set_defaults(func=cmd_open)
    sub.add_parser("doctor", help="check the setup").set_defaults(func=cmd_doctor)

    args = parser.parse_args()
    if args.func is not cmd_timeline_serve:     # its answers are bounded one by one
        sys.stdout, sys.stderr = CappedOutput(sys.stdout), CappedOutput(sys.stderr)
    try:
        check_runtime_dir()
        check_own_dirs()
        args.func(args)
    except ProtectError as error:
        # Messages can quote the console; never let it reach the terminal raw
        # (escape sequences can retitle it or write to the clipboard).
        print(f"eld-unifi-protect: {clean_text(str(error), 'error', 1000)}", file=sys.stderr)
        sys.exit(1)
    except BrokenPipeError:
        raise       # the reader has gone: for run() below
    except OSError as error:
        if error.errno != errno.ENOSPC:
            raise
        # Seen when something else fills the runtime directory, which is
        # memory the whole session shares: say so, not a traceback.
        where = RUNTIME_BASE if str(error.filename or "").startswith(RUNTIME_BASE + os.sep) else \
            (os.path.dirname(str(error.filename)) if error.filename else "a folder it writes to")
        print(f"eld-unifi-protect: no space left in {clean_text(where, 'a folder', 200)}; "
              "something has filled it (see what with: du -sh " + clean_text(where, '.', 200) + "/*)",
              file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)


def run():
    """main(), for a command line: quiet when whoever reads the output has gone.

    `eld-unifi-protect cameras | head` ends the reader early. What was
    being written then has nowhere to go: no traceback for that, and
    nothing more is written, at exit either.
    """
    try:
        try:
            main()
        finally:
            sys.stdout.flush()      # here, where a reader that has gone can be answered for
    except BrokenPipeError:
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), 1)
        except OSError:
            pass
        os._exit(141)


if __name__ == "__main__":
    run()
