"""Log in (fresh web session) and post a tweet.

Login reuses the repo's proven real-browser login (`node tmp-login-browser.mjs`,
playwright-core). If a fresh, valid session already exists for the account it is
reused and the browser is skipped. The tweet itself is posted with the
stdlib-only `XWebClient`.

Usage:
    python examples/login_and_tweet.py [text ...]

Credentials / options (environment):
    X_ID / X_PASSWORD   credentials — required only when a fresh login is needed
    X_NAME              account label for the session file (default: X_ID)
    X_2FA               2FA code, only if the account has 2FA on
    X_HEADLESS          '1' to run the login browser headless (default: headed,
                        so a captcha can be solved by hand)
    X_BROWSER           browser executable to use (default: system Edge)
    X_FORCE_LOGIN       '1' to force a fresh login even if a session exists
    X_TWEET             tweet text (alternative to the positional argument)
    X_SESSION           session file path (default: ./web-session-<X_NAME>.json)
    X_OPERATIONS        operations file path (default: ./web-operations.json)
    X_LOGIN_SCRIPT      path to tmp-login-browser.mjs (from x-unofficial-ts);
                        auto-detected from the cwd, this repo, or a sibling
                        x-unofficial-ts checkout

Exit code 0 on success (tweet posted), 1 on failure.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

# Make `import x_unofficial` work when run as a plain script from a checkout.
_here = Path(__file__).resolve()
for _p in (_here.parents[1] / "src", _here.parents[1]):
    if (_p / "x_unofficial").is_dir():
        sys.path.insert(0, str(_p))
        break
from x_unofficial import XWebClient, XApiError  # noqa: E402

# Sessions and the operations file live in the current working directory, like
# the TS client's web-session-<name>.json / web-operations.json.
NAME = os.environ.get("X_NAME") or os.environ.get("X_ID") or "unknown"
SESSION_FILE = Path(os.environ.get("X_SESSION") or f"web-session-{NAME}.json")
OPERATIONS = Path(os.environ.get("X_OPERATIONS") or "web-operations.json")


def _find_login_script() -> Path:
    cands = [
        os.environ.get("X_LOGIN_SCRIPT"),
        "tmp-login-browser.mjs",  # cwd
        str(_here.parents[1] / "tmp-login-browser.mjs"),  # this repo
        str(_here.parents[1].parent / "x-unofficial-ts" / "tmp-login-browser.mjs"),  # sibling checkout
    ]
    for c in cands:
        if c and Path(c).is_file():
            return Path(c)
    return Path("tmp-login-browser.mjs")  # for a clear error message


LOGIN_SCRIPT = _find_login_script()


def log(msg: str) -> None:
    print(f"[login_and_tweet] {msg}", flush=True)


def browser_login() -> dict:
    """Run the real-browser login and return the freshly saved session dict.

    Streams the login script's output so the user can watch progress (and solve
    a captcha if one appears). Raises on a non-zero exit or a missing session.
    """
    if not LOGIN_SCRIPT.exists():
        raise FileNotFoundError(f"login script not found: {LOGIN_SCRIPT}")
    env = dict(os.environ)
    env.setdefault("X_NAME", os.environ.get("X_ID") or "unknown")
    env["X_SESSION_BASE"] = str(Path.cwd() / "web-session.json")
    log(f"running browser login: node {LOGIN_SCRIPT.name} (X_NAME={env['X_NAME']})")
    proc = subprocess.run(["node", str(LOGIN_SCRIPT)], cwd=str(LOGIN_SCRIPT.parent), env=env)
    if proc.returncode != 0:
        raise RuntimeError(f"browser login exited with code {proc.returncode}")
    if not SESSION_FILE.exists():
        raise RuntimeError(f"login finished but {SESSION_FILE.name} was not written")
    return json.loads(SESSION_FILE.read_text(encoding="utf-8"))


def make_client(session: dict) -> XWebClient:
    """Build a client that can re-login on its own (344 / silent-rejection recovery)."""
    def relogin() -> dict:
        fresh = browser_login()
        return fresh

    return XWebClient(session, str(OPERATIONS), relogin=relogin, relogin_delay=60.0)


def existing_session_is_valid() -> dict | None:
    """Return the current session dict if the on-disk session still works, else None."""
    if not SESSION_FILE.exists():
        return None
    try:
        session = json.loads(SESSION_FILE.read_text(encoding="utf-8"))
        XWebClient(session, str(OPERATIONS)).me()  # a live read proves the session is valid
        return session
    except Exception as e:
        log(f"existing session is not usable ({e}); will log in fresh")
        return None


def main() -> int:
    text = " ".join(sys.argv[1:]).strip() or os.environ.get("X_TWEET", "").strip()
    if not text:
        text = f"x-unofficial-ts python: login + tweet OK {time.strftime('%Y-%m-%d %H:%M:%S')}"

    if os.environ.get("X_FORCE_LOGIN") == "1":
        log("X_FORCE_LOGIN=1: forcing a fresh login")
        session = browser_login()
    else:
        session = existing_session_is_valid()
        if session:
            log(f"reusing existing session {SESSION_FILE.name}")
        else:
            session = browser_login()

    client = make_client(session)
    log(f"posting: {text!r}")
    try:
        result = client.tweet(text)
    except XApiError as e:
        log(f"tweet failed: {e}")
        return 1
    log(f"tweeted id={result['id']}  url=https://x.com/i/status/{result['id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
