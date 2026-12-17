"""MCP server: the vnc-desktop tool surface over stdio.

Tool permissions: screenshot/targets are safe to allowlist. click/key/type/paste
are safe on a throwaway VM; on your own Mac leave them on ask-every-time.
send_confirmed and click_confirmed must NEVER be allowlisted — the permission
prompt IS the human confirmation from the spec.
"""

from __future__ import annotations

import logging
import sys

from mcp.server.fastmcp import FastMCP, Image

import vnc_desktop.core as core

# MCP speaks JSON on stdout; everything else must stay off it.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING)

INSTRUCTIONS = """Drive a whole Mac desktop over VNC (this Mac's own screen via Screen Sharing,
or any Mac with Screen Sharing on). Take a screenshot FIRST; every click/key coordinate refers
to the size of the most recent screenshot (a region screenshot's origin is its top-left).
Use paste_text for Chinese and long text, and fill the clipboard BEFORE focusing an input
field. If an action is refused, tell the user the reason exactly as given; do not work around
it and do not retry until something changes. In a messaging target you cannot send messages
yourself — only send_confirmed can, a human approves each one; never click a Send/Like/Delete
button, use send_confirmed or click_confirmed. For web pages use the browser tool, not this.
Move the mouse away from text before reading it: hover adds underlines and breaks OCR.
Confirm which window is frontmost before clicking: clicks land on whatever is in front."""

mcp = FastMCP("vnc-desktop", instructions=INSTRUCTIONS)

_sessions: dict[str, core.Session] = {}
_locks: dict[str, core.TargetLock] = {}


def _session(target: str | None = None) -> core.Session:
    targets = core.load_targets()
    name = target or next(iter(targets), None)
    if not name or name not in targets:
        raise core.Refused(
            f"unknown target {target!r}; available: {', '.join(targets) or '(none)'}"
        )
    if name not in _sessions:
        s = core.Session(targets[name])
        lock = core.TargetLock(targets[name], s.session_id)
        lock.acquire()  # raises Refused if another agent holds it
        _locks[name] = lock
        _sessions[name] = s
    return _sessions[name]


@mcp.tool()
def targets() -> str:
    """List VNC targets with connection, idle and lock status. Safe to call anytime."""
    import json

    out = []
    for name, t in core.load_targets().items():
        s = _sessions.get(name)
        out.append(s.status() if s else {
            "target": name,
            "host": f"{t.host}:{t.port}",
            "wechat": t.wechat,
            "connected": False,
            "readonly": core.READONLY,
        })
    return json.dumps(out, ensure_ascii=False, indent=1)


@mcp.tool()
def screenshot(
    target: str | None = None,
    x: int | None = None,
    y: int | None = None,
    w: int | None = None,
    h: int | None = None,
) -> Image:
    """Screenshot, never blocked by the someone-is-using-it guard. Full screen is
    scaled to 1200 px wide; a region (x,y,w,h in last-screenshot coordinates)
    keeps native pixels for small text. Later coordinates refer to this image."""
    s = _session(target)
    region = None
    if x is not None or y is not None or w is not None or h is not None:
        if None in (x, y, w, h):
            raise core.Refused("region needs all of x, y, w, h")
        region = (x, y, w, h)
    path = s.screenshot(region=region)
    return Image(path=str(path), format="png")


@mcp.tool()
def click(x: float, y: float, button: int = 1, target: str | None = None) -> str:
    """Click at (x, y) in the LAST screenshot's coordinate size. button: 1 left,
    2 middle, 3 right. Refused while a human is using the target."""
    _session(target).click(x, y, button)
    return f"clicked ({x}, {y})"


@mcp.tool()
def click_confirmed(x: float, y: float, what: str, target: str | None = None) -> str:
    """Click a button with an outside effect (Send, Like, Comment, Delete, pay...).
    `what` is one sentence saying what the click will do. A human confirms every
    call — this tool must never be allowlisted."""
    _session(target).click_confirmed(x, y, what)
    return f"confirmed click ({x}, {y}): {what}"


@mcp.tool()
def drag(x1: float, y1: float, x2: float, y2: float, target: str | None = None) -> str:
    """Drag from (x1, y1) to (x2, y2), in last-screenshot coordinates."""
    _session(target).drag(x1, y1, x2, y2)
    return f"dragged ({x1}, {y1}) -> ({x2}, {y2})"


@mcp.tool()
def scroll(direction: str, notches: int = 240, target: str | None = None) -> str:
    """Mouse-wheel scroll. One notch is ~1 px in a long list; ~240 notches is
    roughly a page. Pauses are built in — do NOT call this repeatedly in a burst."""
    _session(target).scroll(direction, notches)
    return f"scrolled {direction} {notches} notches"


@mcp.tool()
def key(k: str, target: str | None = None) -> str:
    """Press a key or combo: cmd-v, cmd-a, esc, tab, delete, space, left...
    (cmd is translated to the VNC super key for you). Enter is refused in
    messaging targets — use send_confirmed."""
    _session(target).key(k)
    return f"pressed {k}"


@mcp.tool()
def type_text(text: str, target: str | None = None) -> str:
    """Type ASCII into the focused field, char by char. Chinese and long text
    must use paste_text. Newlines are refused in messaging targets."""
    _session(target).type_text(text)
    return f"typed {len(text)} chars"


@mcp.tool()
def paste_text(text: str, target: str | None = None) -> str:
    """Put text on the target's clipboard and paste (cmd-v) into the focused
    field. Use for Chinese and long text. Fill the clipboard BEFORE focusing
    an input: writing the clipboard while a field is in edit mode drops the
    edit. Pasting never sends."""
    _session(target).paste_text(text)
    return f"pasted {len(text)} chars (not sent)"


@mcp.tool()
def send_confirmed(to: str, text: str, target: str | None = None) -> str:
    """The ONLY way to send a message in a messaging target. `to` is whom the
    message goes to, `text` is the message. Pastes it and presses Enter. A human
    confirms every call — this tool must never be allowlisted."""
    _session(target).send_confirmed(to, text)
    return f"sent to {to}: {len(text)} chars"


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
