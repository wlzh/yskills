# vnc-desktop

An MCP server that lets an agent drive a Mac desktop over VNC — screenshot, click,
type, paste, scroll — with guards that keep a human in charge. It implements the
spec in [`docs/vnc-agent-desktop.md`](../../docs/vnc-agent-desktop.md) (upstream:
lycfyi/yskills), adapted for **an Intel Mac driving its own screen** (WeChat is
the primary target), and for any Mac reachable with Screen Sharing / ssh.

The original setup uses a Tart VM (Apple Silicon only). On Intel the same server
targets the machine it runs on: Screen Sharing on `127.0.0.1`, the agent drives
the real console session, and the someone-is-using-it guard replaces the VM's
input isolation. The upstream doc already allows this: "The same server can
target any Mac with Screen Sharing on; change the host in `targets.json`."

## What changed vs the original write-up

| Original (Tart, Apple Silicon) | This (Intel, local Mac) |
| --- | --- |
| `tart run --vnc`, VM has its own screen | Screen Sharing on the host, same screen as you |
| `tart exec … pbcopy` for clipboard | `pbcopy` runs locally (`exec: "local"`) |
| VM isolates agent input from yours | idle guard refuses input while you touched HID in the last 60 s |
| noVNC to watch | watch with the Screen Sharing app, or any VNC viewer |

Everything else is per spec: tool surface, all five guards, action log, one
target per agent, readonly mode for cron.

## Setup

```bash
# 1. Python (3.10+; the system python3 on Ventura is too old — use brew's 3.12)
/usr/local/bin/python3.12 -m venv ~/.local/share/vnc-desktop/venv

# 2. On old macOS tags cbor2 5.7+ has no wheel (needs Rust); pin 5.6.5
echo 'cbor2==5.6.5' > /tmp/vnc-cons.txt
~/.local/share/vnc-desktop/venv/bin/pip install -e <this-dir> -c /tmp/vnc-cons.txt

# 3. Targets file (chmod 600; the VNC password lives here)
mkdir -p ~/.config/vnc-desktop
cat > ~/.config/vnc-desktop/targets.json <<'EOF'
{
  "targets": {
    "localhost": {
      "host": "127.0.0.1", "port": 5900,
      "password": "REPLACE", "wechat": true, "exec": "local"
    }
  }
}
EOF
chmod 600 ~/.config/vnc-desktop/targets.json

# 4. Enable Screen Sharing with a legacy VNC password (vncdotool speaks VNC
#    auth, not ARD account auth):
#    GUI: System Settings > General > Sharing > Screen Sharing (i) >
#         Computer Settings… > "VNC viewers may control screen with password"
#    or:
sudo /System/Library/CoreServices/RemoteManagement/ARDAgent.app/Contents/Resources/kickstart \
  -activate -configure -access -on -clientopts \
  -setvnclegacy -vnclegacy yes -setvncpw -vncpw YOURPASSWORD

# 5. Register with Claude Code
claude mcp add --scope user vnc-desktop -- ~/.local/share/vnc-desktop/venv/bin/vnc-desktop
```

Note: the legacy VNC password is capped at **8 characters** by the protocol
(the DES challenge takes an 8-byte key) — use 8 chars of full-charset random.
The built-in VNC server listens on all interfaces, so this setup also installs
a pf rule that blocks port 5900 from everything except loopback:

```bash
echo 'block drop in quick on ! lo0 proto tcp from any to any port 5900' \
  | sudo pfctl -a com.apple/vnc-desktop -f -
# persisted at boot by /Library/LaunchDaemons/com.vnc-desktop.pf.plist
# + /etc/pf.anchors/vnc-desktop — remove both to undo.
```

Only processes on this Mac (the agent) can connect; verified from an external
host. The server itself only ever connects to the hosts in `targets.json`.

## Tool permissions (important)

Safe to allowlist: `targets`, `screenshot`.
On your own Mac keep `click`/`key`/`type_text`/`paste_text` on ask-first, and
**never allowlist `send_confirmed` or `click_confirmed`** — the Claude Code
permission prompt (which shows the `to`/`text`/`what` arguments) *is* the human
confirmation from the spec.

## Guards (in code, not prompts)

1. **Someone is using it → stop.** Reads `HIDIdleTime` via `ioreg` before every
   input; <60 s and more recent than our own last action → refused. Screenshots
   are never blocked.
2. **No Enter in a messaging target.** `wechat: true` blocks enter/return/
   cmd-enter and newlines in `key`/`type_text`; `paste_text` pastes but never
   sends; only `send_confirmed` sends.
3. **One agent per target.** flock; a second session is told who holds it.
4. **Readonly mode.** `VNC_DESKTOP_MODE=readonly`: screenshot, click, scroll,
   `esc`/`cmd-w` only.
5. **Action log.** `~/.local/share/vnc-desktop/actions.jsonl`, one line per
   action; typed text is logged as length + first 10 characters only.

Plus: click refuse zones (`forbidden_rects`, native px) — for WeChat's Manage
Contacts, put the Delete button corner in there. Known hole (per upstream): a
plain `click` on the app's own Send button also sends — the prompt rule "never
click Send" still applies.

## CLI (same core as the server, for testing without an agent)

```bash
alias vdc=~/.local/share/vnc-desktop/venv/bin/vnc-desktop-cli
vdc selftest                                  # offline: guards, lock, log, keymap
vdc screenshot shot.png                       # then open shot.png
vdc screenshot small.png --x 100 --y 200 --w 400 --h 300   # native pixels
vdc click 600 400; vdc key cmd-v; vdc paste '你好'
vdc scroll down 240; vdc idle                 # target's idle seconds
vdc send --to 'mom' --text '收到' --yes       # the confirmed send path
```

## Operating notes

From the upstream doc, adapted for the local-Mac target; the same rules are in
the server instructions the model sees each session:

- Maximize the target window first; auto-hide the Dock. More on one screen =
  fewer screenshots and scrolls.
- Hold keys ~50 ms (built in) — macOS Screen Sharing drops faster taps.
- Chinese and long text go through the clipboard (`paste_text`), never typed.
  Fill the clipboard **before** focusing an input field.
- Don't type char-by-char as a fallback: a Chinese IME eats spaces and holds
  letters in its candidate box.
- Scroll slowly (built-in pauses). Fast bursts trigger acceleration and skip
  rows; "scrolled to top" needs a screenshot to confirm.
- Confirm which window is frontmost before clicking near window controls.
- Move the mouse away from text before reading it: hover breaks OCR.
- WeChat specifics: click the search box, `cmd-a`, `delete`, then paste —
  re-pasting the same text does not re-run the search. In Contacts, single-click
  a name to see only the profile card. OCR Chinese tables column by column; crop
  a native-size region when a field must be exact.
