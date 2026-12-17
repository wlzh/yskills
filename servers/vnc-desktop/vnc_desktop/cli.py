"""Manual test harness for the same core the MCP server uses.

    vnc-desktop-cli targets
    vnc-desktop-cli idle
    vnc-desktop-cli screenshot out.png [--x N --y N --w N --h N] [--target NAME]
    vnc-desktop-cli click X Y [--button 1|2|3]
    vnc-desktop-cli drag X1 Y1 X2 Y2
    vnc-desktop-cli scroll up|down [NOTCHES]
    vnc-desktop-cli key cmd-v
    vnc-desktop-cli type 'ascii text'
    vnc-desktop-cli paste '任意文本'
    vnc-desktop-cli send --to 'name' --text 'hello' --yes
    vnc-desktop-cli selftest      # no VNC needed: guards, logging, lock, key map
"""

from __future__ import annotations

import argparse
import json
import sys

import vnc_desktop.core as core


def _s(args) -> core.Session:
    targets = core.load_targets()
    name = args.target or next(iter(targets), None)
    if not name or name not in targets:
        sys.exit(f"unknown target {args.target!r}; available: {', '.join(targets)}")
    s = core.Session(targets[name], session_id="cli")
    core.TargetLock(targets[name], s.session_id).acquire()
    return s


def selftest() -> int:
    ok = 0
    fail = 0

    def check(cond, label):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  ok   {label}")
        else:
            fail += 1
            print(f"  FAIL {label}")

    print("key mapping")
    check(core.normalize_key("cmd-v") == "super-v", "cmd-v -> super-v")
    check(core.normalize_key("Command-Shift-3") == "super-shift-3", "Command -> super")
    check(core.is_enter("super-return"), "super-return is an Enter")
    check(not core.is_enter("v"), "plain v is not Enter")

    print("wechat guard")
    t = core.Target(name="t", host="x", wechat=True)
    s = core.Session(t, session_id="selftest")
    s._guard_input = lambda *a: None  # skip busy check for unit test
    for k in ("enter", "return", "cmd-enter"):
        try:
            s.key(k)
            check(False, f"{k} refused in wechat target")
        except core.Refused:
            check(True, f"{k} refused in wechat target")
    try:
        s.type_text("中文")
        check(False, "non-ascii refused in type_text")
    except core.Refused:
        check(True, "non-ascii refused in type_text")

    print("coordinate conversion")
    # fake a 1200-wide screenshot of a native 2400x1600 screen, region at (100,200)
    s._shot = (1200, 800, 100, 200, 2400, 1600, 2400, 1600)
    check(s._to_native(600, 400) == (1300, 1000), "region coords scale back")
    try:
        s._to_native(1300, 400)
        check(False, "out-of-screenshot coords refused")
    except core.Refused:
        check(True, "out-of-screenshot coords refused")

    print("forbidden zone")
    t2 = core.Target(name="t2", host="x", forbidden_rects=[[100, 100, 60, 30, "Delete"]])
    s2 = core.Session(t2, session_id="selftest2")
    try:
        s2._check_forbidden(120, 110)
        check(False, "click in Delete zone refused")
    except core.Refused:
        check(True, "click in Delete zone refused")

    print("action log redaction")
    sample = "这是一条用于脱敏测试的消息内容"
    core.log_action("t", "selftest", "type_text", text=sample)
    line = json.loads(core.ACTION_LOG.read_text().splitlines()[-1])
    d = line["text"]
    check(set(d) == {"len", "head"} and d["len"] == len(sample) and d["head"] == sample[:10],
          "text logged as len+head only")

    print("lock")
    lock = core.TargetLock(t, "holder1")
    lock.acquire()
    try:
        core.TargetLock(t, "holder2").acquire()
        check(False, "second lock refused with holder info")
    except core.Refused as e:
        check("holder1" in str(e), f"second lock refused with holder info ({e})")
    lock.release()

    print(f"\n{ok} ok, {fail} failed")
    return 1 if fail else 0


def main() -> None:
    ap = argparse.ArgumentParser(prog="vnc-desktop-cli")
    ap.add_argument("--target")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("targets")
    sub.add_parser("idle")
    sub.add_parser("selftest")

    p = sub.add_parser("screenshot")
    p.add_argument("out", nargs="?", default="shot.png")
    p.add_argument("--x", type=int); p.add_argument("--y", type=int)
    p.add_argument("--w", type=int); p.add_argument("--h", type=int)

    p = sub.add_parser("click"); p.add_argument("x", type=float); p.add_argument("y", type=float)
    p.add_argument("--button", type=int, default=1)
    p = sub.add_parser("drag")
    for a in ("x1", "y1", "x2", "y2"):
        p.add_argument(a, type=float)

    p = sub.add_parser("scroll"); p.add_argument("direction", choices=["up", "down"])
    p.add_argument("notches", type=int, nargs="?", default=240)
    p = sub.add_parser("key"); p.add_argument("k")
    p = sub.add_parser("type"); p.add_argument("text")
    p = sub.add_parser("paste"); p.add_argument("text")
    p = sub.add_parser("send")
    p.add_argument("--to", required=True); p.add_argument("--text", required=True)
    p.add_argument("--yes", action="store_true")

    args = ap.parse_args()

    if args.cmd == "selftest":
        sys.exit(selftest())
    if args.cmd == "targets":
        for name, t in core.load_targets().items():
            print(json.dumps({"target": name, "host": f"{t.host}:{t.port}",
                              "wechat": t.wechat, "readonly": core.READONLY},
                             ensure_ascii=False))
        return
    if args.cmd == "idle":
        t = core.load_targets()[args.target or next(iter(core.load_targets()))]
        print(core.read_idle_seconds(t))
        return

    s = _s(args)
    if args.cmd == "screenshot":
        region = None
        if args.x is not None:
            region = (args.x, args.y, args.w, args.h)
        path = s.screenshot(region=region)
        import shutil
        shutil.copy(path, args.out)
        print(f"saved {args.out} (display {s._shot[0]}x{s._shot[1]}, native {s._shot[6]}x{s._shot[7]})")
    elif args.cmd == "click":
        s.click(args.x, args.y, args.button); print("ok")
    elif args.cmd == "drag":
        s.drag(args.x1, args.y1, args.x2, args.y2); print("ok")
    elif args.cmd == "scroll":
        s.scroll(args.direction, args.notches); print("ok")
    elif args.cmd == "key":
        s.key(args.k); print("ok")
    elif args.cmd == "type":
        s.type_text(args.text); print("ok")
    elif args.cmd == "paste":
        s.paste_text(args.text); print("ok")
    elif args.cmd == "send":
        if not args.yes:
            sys.exit("refusing to send without --yes")
        s.send_confirmed(args.to, args.text); print("sent")


if __name__ == "__main__":
    main()
