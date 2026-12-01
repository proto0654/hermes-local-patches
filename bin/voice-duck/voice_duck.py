#!/usr/bin/python3
"""voice-duck — keep a Chrome video paused while a dictation is running.

A dictation counts as running while either of these holds:

* a producer holds a shared ``flock`` on ``$XDG_RUNTIME_DIR/voice-duck.lock``
  (Hermes desktop sends its STT lease, Hermes CLI brackets push-to-talk);
* superwhisper reports one of its dictating phases on
  ``$XDG_RUNTIME_DIR/superwhisper/control.sock``.

The lock file is the ABI with the producers: Hermes ships a 25-line shim
(``tools/voice_duck_hold.py``) that spells the same path. The kernel drops a
``flock`` when the holding process dies, so a crashed gateway or CLI can never
strand a pause; the only backstop needed here is ``MAX_HOLD``.

What gets paused: the Chrome media session (``org.mpris.MediaPlayer2.chromium*``)
only, only when it reports ``Playing`` and ``CanPause``. The pause is confirmed by
re-reading ``PlaybackStatus``; the confirmed track id is remembered, and ``Play``
is sent only when that same track is still the current one and still paused.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

MPRIS_ROOT = "/org/mpris/MediaPlayer2"
MPRIS_PLAYER = "org.mpris.MediaPlayer2.Player"
CHROME_PREFIX = "org.mpris.MediaPlayer2.chromium.instance"

# Phases superwhisper reports while a take is in flight. ``cancelled`` and
# ``failed`` are sticky on this build, so anything outside this set is idle.
DICTATING = {"recording", "stopping", "transcribing", "vocabulary", "cleaning", "delivering"}
WARMING = "warming"  # startup model load: extends a hold, never starts one

TICK = 0.12
CONFIRM_DELAYS = (0.0, 0.04, 0.10)
MAX_HOLD = float(os.environ.get("VOICE_DUCK_MAX_HOLD", "600"))


# ── paths ───────────────────────────────────────────────────────────────────
def runtime_dir() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")


def lock_path() -> Path:
    return runtime_dir() / "voice-duck.lock"


def control_socket() -> Path:
    return runtime_dir() / "superwhisper" / "control.sock"


def config_path() -> Path:
    return Path(os.environ.get("HERMES_CONFIG") or Path.home() / ".hermes" / "config.yaml")


_config_cache: dict = {"stamp": None, "enabled": True}


def parse_media_pause(text: str) -> bool:
    """``voice.media_pause`` from config.yaml, without a YAML dependency.

    Missing, empty or unreadable means on: the switch exists to turn the feature
    off, never to turn it on by accident.
    """
    in_voice = False
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace():
            in_voice = line.split(":", 1)[0].strip() == "voice"
            continue
        if in_voice and line.lstrip().startswith("media_pause:"):
            value = line.split(":", 1)[1].strip().strip("'\"").lower()
            return value not in {"false", "no", "off", "0"}
    return True


def media_pause_enabled(path: Path | None = None) -> bool:
    """Read ``voice.media_pause``, re-parsing only when the file changed."""
    target = Path(path) if path is not None else config_path()
    try:
        stat = target.stat()
    except OSError:
        return True
    stamp = (stat.st_mtime_ns, stat.st_size)
    if _config_cache["stamp"] == stamp:
        return bool(_config_cache["enabled"])
    try:
        enabled = parse_media_pause(target.read_text(encoding="utf-8"))
    except OSError:
        return True
    _config_cache.update(stamp=stamp, enabled=enabled)
    return enabled


# ── hold lock (producer side lives in tools/voice_duck_hold.py) ─────────────
def open_lock() -> object | None:
    try:
        return lock_path().open("a+b")
    except OSError:
        return None


def hold(handle) -> bool:
    if handle is None:
        return False
    try:
        fcntl.flock(handle, fcntl.LOCK_SH)
    except OSError:
        return False
    return True


def release(handle) -> None:
    if handle is None:
        return
    try:
        handle.close()
    except OSError:
        pass


def busy(probe) -> bool:
    """True when some process holds the shared side of the lock."""
    if probe is None:
        return False
    try:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    try:
        fcntl.flock(probe, fcntl.LOCK_UN)
    except OSError:
        pass
    return False


# ── superwhisper ────────────────────────────────────────────────────────────
def read_phase(path: Path | None = None) -> str | None:
    """The daemon's phase from its control socket, or None when unreadable."""
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(0.15)
            sock.connect(str(path or control_socket()))
            sock.sendall(b'{"version":1,"command":"status"}\n')
            with sock.makefile("rb") as stream:
                payload = json.loads(stream.readline(1 << 20))
    except (OSError, ValueError):
        return None
    if isinstance(payload, dict) and not payload.get("error"):
        phase = payload.get("phase")
        if isinstance(phase, str):
            return phase
    return None


def phase_busy(phase: str | None, held: bool = False) -> bool:
    if phase in DICTATING:
        return True
    return phase == WARMING and held


# ── MPRIS ───────────────────────────────────────────────────────────────────
def run(argv: list[str], timeout: float = 1.0) -> str:
    """Run a command; stdout on success, "" on any failure."""
    try:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return (done.stdout or "") if done.returncode == 0 else ""


def chrome_players(runner: Callable[..., str] = run) -> list[str]:
    names = []
    for line in runner(["busctl", "--user", "--no-legend", "--no-pager", "list"]).splitlines():
        head = line.split()
        if head and head[0].startswith(CHROME_PREFIX):
            names.append(head[0])
    return names


def player_snapshot(name: str, runner: Callable[..., str] = run) -> dict | None:
    out = runner(["busctl", "--user", "--json=short", "call", name, MPRIS_ROOT,
                  "org.freedesktop.DBus.Properties", "GetAll", "s", MPRIS_PLAYER], timeout=1.5)
    if not out:
        return None
    try:
        props = json.loads(out)["data"][0]
        meta = props["Metadata"]["data"]
        return {
            "status": props["PlaybackStatus"]["data"],
            "can_pause": bool(props.get("CanPause", {}).get("data", True)),
            "can_play": bool(props.get("CanPlay", {}).get("data", True)),
            "trackid": meta.get("mpris:trackid", {}).get("data", ""),
            "title": meta.get("xesam:title", {}).get("data", ""),
        }
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def pause_playing(runner: Callable[..., str] = run, sleep: Callable[[float], None] = time.sleep) -> dict | None:
    """Pause the playing Chrome session and confirm it. Returns the held item."""
    for name in chrome_players(runner):
        snap = player_snapshot(name, runner)
        if not snap or snap["status"] != "Playing" or not snap["can_pause"]:
            continue
        runner(["busctl", "--user", "call", name, MPRIS_ROOT, MPRIS_PLAYER, "Pause"], timeout=1.5)
        for delay in CONFIRM_DELAYS:
            if delay:
                sleep(delay)
            check = player_snapshot(name, runner)
            if check and check["status"] == "Paused" and check["trackid"] == snap["trackid"]:
                return {"name": name, "trackid": snap["trackid"], "title": snap["title"]}
        print(f"voice-duck: pause not confirmed on {name}", file=sys.stderr, flush=True)
    return None


def resume_item(saved: dict | None, runner: Callable[..., str] = run) -> bool:
    """Play the saved item, but only if it is still the same, paused track."""
    if not saved:
        return False
    snap = player_snapshot(saved["name"], runner)
    if not snap or snap["status"] != "Paused" or not snap["can_play"]:
        return False
    if saved["trackid"] and snap["trackid"] != saved["trackid"]:
        return False
    runner(["busctl", "--user", "call", saved["name"], MPRIS_ROOT, MPRIS_PLAYER, "Play"], timeout=1.5)
    return True


# ── watcher ─────────────────────────────────────────────────────────────────
class Watcher:
    """The state machine, with every side effect injectable for tests."""

    def __init__(self, *, phase=read_phase, probe=None, pause=pause_playing,
                 resume=resume_item, max_hold: float = MAX_HOLD, emit=None,
                 enabled=media_pause_enabled):
        self.phase = phase
        self.probe = probe
        self.pause = pause
        self.resume = resume
        self.max_hold = max_hold
        self.enabled = enabled
        self.emit = emit or (lambda line: print(f"voice-duck: {line}", flush=True))
        self.held = False
        self.item: dict | None = None
        self.since = 0.0

    def step(self, now: float) -> str | None:
        active = self.enabled() and (busy(self.probe) or phase_busy(self.phase(), self.held))
        if active and not self.held:
            self.item = self.pause()
            self.held, self.since = True, now
            self.emit(f"paused {self.item['title'] if self.item else 'nothing'}")
            return "paused"
        if not active and self.held:
            played = self.resume(self.item)
            self.emit(f"resumed {self.item['title'] if played else 'nothing'}")
            self.held, self.item = False, None
            return "resumed"
        if self.held and now - self.since > self.max_hold:
            self.resume(self.item)
            self.emit("hold timed out, resuming")
            self.held, self.item = False, None
            return "timeout"
        return None

    def run(self, tick: float = TICK) -> None:
        while True:
            self.step(time.monotonic())
            time.sleep(tick)


def _sigexit(_signum, _frame):
    raise SystemExit(0)


def watch() -> int:
    signal.signal(signal.SIGTERM, _sigexit)
    signal.signal(signal.SIGINT, _sigexit)
    watcher = Watcher(probe=open_lock())
    try:
        watcher.run()
    finally:
        watcher.resume(watcher.item)  # never leave media paused because of us
    return 0


# ── CLI ─────────────────────────────────────────────────────────────────────
def status(probe=None) -> dict:
    own = probe is None
    probe = open_lock() if own else probe
    try:
        return {
            "held": busy(probe),
            "enabled": media_pause_enabled(),
            "phase": read_phase(),
            "player": next(iter(chrome_players()), None),
        }
    finally:
        if own:
            release(probe)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="voice-duck",
                                     description="Keep a Chrome video paused while a dictation runs.")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("watch", help="run the watcher (systemd user unit)")
    sub.add_parser("status", help="print held/phase/player as JSON")
    hold_cmd = sub.add_parser("hold", help="hold the lock for N seconds (debug)")
    hold_cmd.add_argument("seconds", type=float, nargs="?", default=5.0)
    args = parser.parse_args(argv)

    if args.command == "status":
        print(json.dumps(status(), ensure_ascii=False))
        return 0
    if args.command == "hold":
        handle = open_lock()
        if not hold(handle):
            print("voice-duck: cannot take the lock", file=sys.stderr)
            return 1
        try:
            time.sleep(args.seconds)
        finally:
            release(handle)
        return 0
    if args.command in (None, "watch"):
        return watch()
    parser.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
