#!/usr/bin/env python3
"""Example: run continuously, print every new notification / home item.

Usage:
    python examples/listen.py [account] [interval]
    # default account = $X_ACCOUNT or "stderr_log", interval = 30s
"""
import os
import sys
import time
from pathlib import Path

# Windows consoles default to cp932 and choke on Japanese / emoji tweet text.
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# Make `import x_unofficial` work when run as a plain script from a checkout.
_here = Path(__file__).resolve()
for _p in (_here.parents[1] / "src", _here.parents[1]):
    if (_p / "x_unofficial").is_dir():
        sys.path.insert(0, str(_p))
        break
from x_unofficial import XWebClient, Listener, session_for_account

# Session and operations files live in the current working directory, like the
# TS client's web-session-<name>.json / web-operations.json.
account = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("X_ACCOUNT", "stderr_log")
interval = float(sys.argv[2]) if len(sys.argv) > 2 else 30.0

x = XWebClient(
    session_for_account(account, base_dir="."),
    os.environ.get("X_OPERATIONS", "web-operations.json"),
)

l = Listener(x, sources=("notifications", "home"), interval=interval)


def show(e):
    d = e.data
    if e.kind == "notification":
        t = d.get("tweet") or {}
        actors = " ".join("@" + a for a in d.get("actors") or [])
        print(f"[{time.strftime('%H:%M:%S')}] {d.get('type')} {actors}: {d.get('message', '')[:80]!r} (tweet: {t.get('text', '')[:60]!r})")
    else:
        print(f"[{time.strftime('%H:%M:%S')}] {e.kind} @{d.get('author')}: {d.get('text', '')[:100]!r}")


l.on("notification", show)
l.on("home_item", show)
l.on("tweet", show)
l.on("error", lambda e: print(f"[{time.strftime('%H:%M:%S')}] {e.source}: {e.data}", file=sys.stderr))
print(f"listening on {account} every {interval:.0f}s — Ctrl+C to stop", file=sys.stderr)
l.run(first_poll=False)
