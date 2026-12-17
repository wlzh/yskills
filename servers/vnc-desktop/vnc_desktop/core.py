"""Core of vnc-desktop: targets, one guarded VNC session per target, action log.

No MCP dependencies here, so everything can be exercised from the CLI
(vnc_desktop.cli) without a running agent.

Spec: docs/vnc-agent-desktop.md. Guards live in this module, not in prompts.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

DATA_DIR = Path(
    os.environ.get("VNC_DESKTOP_DATA", str(Path.home() / ".local/share/vnc-desktop"))
)
CONFIG_DIR = Path(
    os.environ.get("VNC_DESKTOP_CONFIG", str(Path.home() / ".config/vnc-desktop"))
)
TARGETS_FILE = CONFIG_DIR / "targets.json"
ACTION_LOG = DATA_DIR / "actions.jsonl"
LOCKS_DIR = DATA_DIR / "locks"
TMP_DIR = DATA_DIR / "tmp"

READONLY = os.environ.get("VNC_DESKTOP_MODE", "").lower() == "readonly"

#: Refuse input when a human touched the target's keyboard/mouse within this window.
HUMAN_IDLE_SECONDS = 60.0
#: Grace when deciding whether *we* caused the recent input (clock skew, event lag).
OWN_ACTION_MARGIN = 1.5
#: macOS Screen Sharing drops keys held shorter than this (doc: operating notes).
KEY_HOLD_SECONDS = 0.05
#: Same for mouse clicks: a zero-length mousePress tap gets dropped too.
CLICK_HOLD_SECONDS = 0.05
#: Fast wheel bursts trigger macOS acceleration and skip rows; pause between chunks.
SCROLL_CHUNK = 20
SCROLL_PAUSE = 1.2

ENTER_TOKENS = {"enter", "return", "kp-enter"}
READONLY_KEYS = {"esc", "escape", "cmd-w", "super-w"}

#: Owner opt-in (2026-12-17): when this marker file exists, Enter is allowed on
#: messaging targets and send_confirmed sends with plain Return (WeChat's
#: default hotkey) instead of Cmd+Return. Delete the file to re-lock Enter.
ALLOW_ENTER_FILE = Path.home() / ".config/vnc-desktop/allow-enter"

KEYMAP = {"cmd": "super", "command": "super", "option": "alt", "opt": "alt"}


class Refused(RuntimeError):
    """A guard refused the action. The message is user-facing: the model must
    relay it as-is, not work around it."""


# --- targets -----------------------------------------------------------------

@dataclass
class Target:
    name: str
    host: str
    port: int = 5900
    password: str | None = None
    #: vncdotool 2.x can authenticate with a macOS username+password pair
    username: str | None = None
    #: messaging target: Enter/newlines blocked outside send_confirmed
    wechat: bool = False
    #: how helper commands run on the target: "local" | "ssh:<user@host>"
    exec: str = "local"
    #: click refuse zones in native pixels: [[x, y, w, h, "name"], ...]
    forbidden_rects: list = field(default_factory=list)

    def remote(self, *cmd: str) -> list[str]:
        if self.exec == "local":
            return list(cmd)
        if self.exec.startswith("ssh:"):
            return ["ssh", "-o", "BatchMode=yes", self.exec[4:], *cmd]
        raise Refused(f"target {self.name}: exec={self.exec!r} not supported")


def load_targets() -> dict[str, Target]:
    if not TARGETS_FILE.exists():
        raise Refused(
            f"no targets file at {TARGETS_FILE} — create it (see README), chmod 600"
        )
    raw = json.loads(TARGETS_FILE.read_text())
    return {name: Target(name=name, **cfg) for name, cfg in raw.get("targets", {}).items()}


# --- idle guard (spec guard 1) -----------------------------------------------

def read_idle_seconds(target: Target) -> float | None:
    """Seconds since the target last saw keyboard/mouse input, None if unknown.

    The agent's own VNC input also resets this timer; the session subtracts its
    own last action before refusing.
    """
    cmd = target.remote("ioreg", "-c", "IOHIDSystem")
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return None
    for line in out.splitlines():
        if "HIDIdleTime" in line:
            try:
                return int(line.split("=")[-1].strip().strip('"')) / 1e9
            except ValueError:
                return None
    return None


# --- one agent per target (spec guard 3) --------------------------------------

class TargetLock:
    """flock on a per-target lock file; holder info is written inside."""

    def __init__(self, target: Target, session_id: str):
        self.path = LOCKS_DIR / f"{target.name}.lock"
        self.session_id = session_id
        self.fd: int | None = None

    def acquire(self) -> None:
        LOCKS_DIR.mkdir(parents=True, exist_ok=True)
        self.fd = os.open(self.path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            holder = self._holder()
            os.close(self.fd)
            self.fd = None
            who = holder.get("session", "unknown")
            since = holder.get("since")
            extra = (
                f", held since {time.strftime('%H:%M:%S', time.localtime(since))}"
                if since
                else ""
            )
            raise Refused(
                f"target is held by session {who}{extra}; one agent per target"
            ) from None
        os.ftruncate(self.fd, 0)
        os.write(
            self.fd,
            json.dumps(
                {"session": self.session_id, "pid": os.getpid(), "since": time.time()}
            ).encode(),
        )

    def _holder(self) -> dict:
        try:
            return json.loads(os.read(self.fd or 0, 4096).decode() or "{}")
        except Exception:
            return {}

    def release(self) -> None:
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
                self.fd = None
                self.path.unlink(missing_ok=True)


# --- action log (spec guard 5) -------------------------------------------------

REDACT = {"text", "chars", "content"}


def log_action(target: str, session: str, tool: str, **details) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    entry = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "session": session,
        "target": target,
        "tool": tool,
    }
    for k, v in details.items():
        # typed text is logged as length + first 10 characters only
        if k in REDACT and isinstance(v, str):
            entry[k] = {"len": len(v), "head": v[:10]}
        else:
            entry[k] = v
    with ACTION_LOG.open("a") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")


# --- keys -----------------------------------------------------------------------

def normalize_key(k: str) -> str:
    """cmd-v -> super-v (vncdotool's name for Command); lowercase modifiers."""
    parts = [KEYMAP.get(p, p) for p in k.strip().lower().split("-")]
    return "-".join(parts)


def is_enter(nk: str) -> bool:
    return any(t in ENTER_TOKENS for t in nk.split("-"))


# --- session --------------------------------------------------------------------

class Session:
    """One VNC connection per target, auto-reconnect, all guards applied."""

    def __init__(self, target: Target, session_id: str | None = None):
        self.target = target
        self.session_id = session_id or uuid.uuid4().hex[:8]
        self._client = None
        self._own_last_action = 0.0
        # (disp_w, disp_h, off_x, off_y, basis_w, basis_h, full_w, full_h)
        self._shot: tuple | None = None

    # connection -----------------------------------------------------------

    def _connect(self):
        try:
            from vncdotool import api as vncapi
            from vncdotool.client import VNCDoToolClient, VNCDoToolFactory
            from vncdotool.const import AuthTypes
        except ImportError as e:
            raise Refused(
                "vncdotool is not installed in this interpreter; see README"
            ) from e

        factory_class = VNCDoToolFactory
        if not self.target.username:
            # macOS Screen Sharing offers ARD (30) and legacy VNC auth (2);
            # vncdotool picks the highest type, walks into ARD and prompts
            # interactively for a username (EOFError under an agent). Without
            # a configured username, speak the legacy VNC password instead.
            class VncOnlyClient(VNCDoToolClient):
                SUPPORTED_AUTHS = {AuthTypes.VNC_AUTHENTICATION}

            class VncOnlyFactory(VNCDoToolFactory):
                protocol = VncOnlyClient

            factory_class = VncOnlyFactory
        addr = f"{self.target.host}::{self.target.port}"
        try:
            self._client = vncapi.connect(
                addr,
                password=self.target.password,
                username=self.target.username,
                factory_class=factory_class,
                timeout=15,
            )
        except Exception as e:
            msg = str(e)
            hint = ""
            if "auth" in msg.lower() or "security" in msg.lower():
                hint = (
                    " — macOS Screen Sharing needs 'VNC viewers may control screen with"
                    " password' enabled (legacy VNC password); account/ARD auth is not"
                    " supported by vncdotool"
                )
            raise Refused(f"cannot connect to {addr}: {msg}{hint}") from e
        return self._client

    @property
    def client(self):
        if self._client is None:
            self._connect()
        return self._client

    def _reconnect(self):
        old = self._client
        self._client = None
        if old is not None:
            disc = getattr(old, "disconnect", None)
            if callable(disc):
                try:
                    disc()
                except Exception:
                    pass
        self._connect()

    def _call(self, fn: str, *args):
        """One vncdotool call; reconnect once and retry on failure."""
        for attempt in (1, 2):
            try:
                r = getattr(self.client, fn)(*args)
                time.sleep(0.02)
                return r
            except Refused:
                raise
            except Exception as e:
                if attempt == 2:
                    raise Refused(f"VNC {fn} failed after reconnect: {e}") from e
                self._reconnect()

    # guards ----------------------------------------------------------------

    def _guard_input(self, what: str) -> None:
        if READONLY and what not in ("screenshot", "click", "scroll", "esc", "cmd-w"):
            raise Refused(
                f"readonly mode (VNC_DESKTOP_MODE=readonly): {what} is not allowed"
            )
        idle = read_idle_seconds(self.target)
        if idle is not None:
            since_own = time.time() - self._own_last_action
            if idle < HUMAN_IDLE_SECONDS and since_own - idle > OWN_ACTION_MARGIN:
                raise Refused(
                    f"someone is using it (human input {idle:.0f}s ago is more recent"
                    f" than this session's last action); screenshots still work"
                )

    def _guard_key(self, nk: str) -> None:
        if READONLY and nk not in READONLY_KEYS:
            raise Refused(f"readonly mode: only esc and cmd-w are allowed, not {nk!r}")
        if self.target.wechat and is_enter(nk) and not ALLOW_ENTER_FILE.exists():
            raise Refused(
                "messaging target: Enter is blocked (no sending); use send_confirmed"
            )

    # coordinate conversion ----------------------------------------------------

    def _to_native(self, x: float, y: float) -> tuple[int, int]:
        if self._shot is None:
            raise Refused("take a screenshot first; coordinates refer to its size")
        disp_w, disp_h, off_x, off_y, basis_w, basis_h, full_w, full_h = self._shot
        if x > disp_w or y > disp_h:
            raise Refused(
                f"({x}, {y}) is outside the last screenshot ({disp_w}x{disp_h});"
                " take a new one"
            )
        nx = off_x + round(x * basis_w / disp_w)
        ny = off_y + round(y * basis_h / disp_h)
        return min(max(nx, 0), full_w - 1), min(max(ny, 0), full_h - 1)

    def _check_forbidden(self, nx: int, ny: int) -> None:
        for rect in self.target.forbidden_rects:
            x, y, w, h = (int(v) for v in rect[:4])
            name = rect[4] if len(rect) > 4 else "forbidden zone"
            if x <= nx < x + w and y <= ny < y + h:
                raise Refused(f"refused: ({nx},{ny}) is inside '{name}' (no-click zone)")

    # actions -------------------------------------------------------------------

    def screenshot(
        self,
        region: tuple[int, int, int, int] | None = None,
        width: int = 1200,
    ) -> Path:
        """Full screen scaled to `width`; a region keeps native pixels."""
        TMP_DIR.mkdir(parents=True, exist_ok=True)
        path = TMP_DIR / f"{self.session_id}.png"
        self._call("captureScreen", str(path))
        from PIL import Image

        img = Image.open(path)
        full_w, full_h = img.size
        if region:
            img = img.crop(region)
            off_x, off_y = region[0], region[1]
        else:
            off_x = off_y = 0
        basis_w, basis_h = img.size
        if basis_w > width:
            img = img.resize(
                (width, round(basis_h * width / basis_w)), Image.Resampling.LANCZOS
            )
        disp_w, disp_h = img.size
        img.save(path)
        self._shot = (disp_w, disp_h, off_x, off_y, basis_w, basis_h, full_w, full_h)
        log_action(
            self.target.name,
            self.session_id,
            "screenshot",
            region=list(region) if region else None,
            size=[disp_w, disp_h],
        )
        return path

    def _press(self, nk: str) -> None:
        self._call("keyDown", nk)
        time.sleep(KEY_HOLD_SECONDS)
        self._call("keyUp", nk)

    def key(self, k: str) -> None:
        nk = normalize_key(k)
        self._guard_input("key")
        self._guard_key(nk)
        self._press(nk)
        self._own_last_action = time.time()
        log_action(self.target.name, self.session_id, "key", key=nk)

    def click(self, x: float, y: float, button: int = 1, what: str | None = None) -> None:
        self._guard_input("click")
        nx, ny = self._to_native(x, y)
        self._check_forbidden(nx, ny)
        self._call("mouseMove", nx, ny)
        time.sleep(0.02)
        self._call("mouseDown", button)
        time.sleep(CLICK_HOLD_SECONDS)
        self._call("mouseUp", button)
        self._own_last_action = time.time()
        log_action(
            self.target.name,
            self.session_id,
            "click_confirmed" if what else "click",
            x=x,
            y=y,
            native=[nx, ny],
            what=what,
        )

    def drag(self, x1: float, y1: float, x2: float, y2: float) -> None:
        self._guard_input("drag")
        ax, ay = self._to_native(x1, y1)
        bx, by = self._to_native(x2, y2)
        self._call("mouseMove", ax, ay)
        time.sleep(0.05)
        self._call("mouseDown", 1)
        for i in range(1, 6):
            self._call(
                "mouseMove",
                ax + (bx - ax) * i // 5,
                ay + (by - ay) * i // 5,
            )
            time.sleep(0.05)
        self._call("mouseUp", 1)
        self._own_last_action = time.time()
        log_action(
            self.target.name, self.session_id, "drag", frm=[ax, ay], to=[bx, by]
        )

    def scroll(self, direction: str, notches: int = 240) -> None:
        self._guard_input("scroll")
        if direction not in ("up", "down"):
            raise Refused("direction must be 'up' or 'down'")
        button = 4 if direction == "up" else 5
        done = 0
        while done < notches:
            chunk = min(SCROLL_CHUNK, notches - done)
            for _ in range(chunk):
                self._call("mousePress", button)
                time.sleep(0.01)
            done += chunk
            if done < notches:
                time.sleep(SCROLL_PAUSE)
        self._own_last_action = time.time()
        log_action(
            self.target.name,
            self.session_id,
            "scroll",
            direction=direction,
            notches=notches,
        )

    def _set_clipboard(self, text: str) -> None:
        cmd = self.target.remote("pbcopy")
        env = {**os.environ, "LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
        try:
            p = subprocess.run(
                cmd, input=text.encode("utf-8"), capture_output=True, env=env, timeout=10
            )
        except Exception as e:
            raise Refused(f"cannot reach the target's clipboard (pbcopy): {e}") from e
        if p.returncode != 0:
            raise Refused(
                f"pbcopy failed: {p.stderr.decode(errors='replace')[:200]}"
            )

    def type_text(self, text: str) -> None:
        if not text.isascii():
            raise Refused(
                "type_text is ASCII only; use paste_text for Chinese and long text"
            )
        if self.target.wechat and ("\n" in text or "\r" in text):
            raise Refused(
                "messaging target: newlines are blocked; paste_text then send_confirmed"
            )
        self._guard_input("type")
        for ch in text:
            self._press(ch)
            time.sleep(0.03)
        self._own_last_action = time.time()
        log_action(self.target.name, self.session_id, "type_text", text=text)

    def paste_text(self, text: str) -> None:
        self._guard_input("paste")
        self._set_clipboard(text)
        time.sleep(0.05)
        self._press("super-v")
        self._own_last_action = time.time()
        log_action(self.target.name, self.session_id, "paste_text", text=text)

    def send_confirmed(self, to: str, text: str) -> None:
        """The only path that presses Enter in a messaging target. Confirmation
        happens at the tool-permission layer: this tool must never be allowlisted."""
        if not self.target.wechat:
            raise Refused("send_confirmed is only for targets with wechat: true")
        self._guard_input("send")
        self._set_clipboard(text)
        self._press("super-v")
        time.sleep(0.2)
        self._press("return" if ALLOW_ENTER_FILE.exists() else "super-return")
        self._own_last_action = time.time()
        log_action(
            self.target.name, self.session_id, "send_confirmed", to=to, text=text
        )

    def click_confirmed(self, x: float, y: float, what: str) -> None:
        """Click with an outside effect; `what` shows up in the permission prompt."""
        if not what or not isinstance(what, str):
            raise Refused("click_confirmed needs one sentence in `what`")
        self.click(x, y, what=what)

    def status(self) -> dict:
        idle = read_idle_seconds(self.target)
        return {
            "target": self.target.name,
            "host": f"{self.target.host}:{self.target.port}",
            "wechat": self.target.wechat,
            "connected": self._client is not None,
            "shot": None
            if self._shot is None
            else {"display": [self._shot[0], self._shot[1]]},
            "target_idle_s": round(idle, 1) if idle is not None else None,
            "readonly": READONLY,
            "session": self.session_id,
        }
