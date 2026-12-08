"""Owner chat messages over the tmux argument limit must reach the AI (ticket 4934).

Bug: api_chat_send typed the whole message with `tmux send-keys -l TEXT`. tmux
refuses one command argument over about 16.3 KB ("command too long"), so a long
paste made the call fail, the portal returned HTTP 500 and the AI never saw the
message (arsenal-art lost 8 pastes of 30-59 KB). The owner saw their own message
in the chat as if it had been delivered.

What this test proves, by effect, on a PRIVATE tmux server (never the live one):
  * a message of any size up to 120 KB arrives in the pane intact and once,
  * a short message still arrives (behaviour unchanged),
  * when delivery cannot happen the API says so (delivered=false) AND the owner
    gets a visible notice in the chat, instead of a silent 500.

Run:  python3 -m pytest tests/test_chat_send_oversize_t4934.py -q
Needs: tmux >= 3.0, pytest, starlette, httpx, aiosqlite (same as the other tests).
"""
import asyncio
import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TMUX = shutil.which("tmux")

pytestmark = pytest.mark.skipif(TMUX is None, reason="tmux not installed")

# A pane program that behaves like Claude Code's input line for this purpose:
# raw tty, announces bracketed-paste support, and records every byte it receives.
READER = textwrap.dedent(
    """
    import os, sys, tty
    out = sys.argv[1]
    tty.setraw(0)
    os.write(1, b"\\x1b[?2004h")
    with open(out, "ab", buffering=0) as f:
        f.write(b"")
        open(out + ".ready", "w").close()
        while True:
            b = os.read(0, 65536)
            if not b:
                break
            f.write(b)
    """
)


@pytest.fixture(scope="module")
def portal(tmp_path_factory):
    home = tmp_path_factory.mktemp("home-t4934")
    (home / "config").mkdir(parents=True, exist_ok=True)
    tok = home / "token"
    tok.write_text("test-token")
    os.environ["HOME"] = str(home)
    os.environ["CIV_ROOT"] = str(home)
    os.environ["PORTAL_TOKEN_FILE"] = str(tok)
    os.environ.pop("TMUX", None)
    sys.path.insert(0, str(ROOT))
    # Reuse a portal_server another test module already imported (the module has
    # import-time side effects and is large); otherwise import it here.
    return sys.modules.get("portal_server") or importlib.import_module("portal_server")


@pytest.fixture(autouse=True)
def _isolated_owner_hold(tmp_path, monkeypatch, portal):
    """The owner-message hold file (ticket 5000) lives in the portal folder; a test must never read or leave one there."""
    monkeypatch.setattr(portal, "_OWNER_HOLD_FILE", tmp_path / "portal-owner-hold.json", raising=False)


def _aim(monkeypatch, portal, session):
    """Point the portal's pane lookup at `session`. Older portal shapes look the pane up with
    _find_primary_pane() (SESSION:0.0); newer ones call get_tmux_session() directly."""
    monkeypatch.setattr(portal, "get_tmux_session", lambda: session)
    if hasattr(portal, "_find_primary_pane"):
        monkeypatch.setattr(portal, "_find_primary_pane", lambda: session)


@pytest.fixture()
def pane(tmp_path, monkeypatch, portal):
    """A private tmux server whose pane records what it is typed. Yields (session, outfile)."""
    sock = "t4934-" + uuid.uuid4().hex[:10]
    shim_dir = tmp_path / "bin"
    shim_dir.mkdir()
    shim = shim_dir / "tmux"
    # Every `tmux ...` the portal runs goes to the private server.
    shim.write_text(f'#!/bin/sh\nexec {TMUX} -L {sock} "$@"\n')
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
    out = tmp_path / "pane.bin"
    reader = tmp_path / "reader.py"
    reader.write_text(READER)
    env = {k: v for k, v in os.environ.items() if k != "TMUX"}
    session = "t4934"
    subprocess.run(
        [TMUX, "-L", sock, "new-session", "-d", "-s", session, "-x", "200", "-y", "50",
         f"{sys.executable} {reader} {out}"],
        check=True, env=env,
    )
    try:
        for _ in range(100):
            if Path(str(out) + ".ready").exists():
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("test pane never became ready")
        time.sleep(0.2)  # let tmux see the bracketed-paste request
        _aim(monkeypatch, portal, session)
        monkeypatch.setattr(portal, "check_auth", lambda request: True)
        # The chat log lives next to portal_server.py by default: point it at a temp file.
        monkeypatch.setattr(portal, "PORTAL_CHAT_LOG", tmp_path / "portal-chat.jsonl")
        yield session, out
    finally:
        subprocess.run([TMUX, "-L", sock, "kill-server"], env=env, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _request(portal, message):
    from starlette.requests import Request

    body = json.dumps({"message": message}).encode()
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "type": "http", "method": "POST", "path": "/api/chat/send", "query_string": b"",
        "headers": [(b"referer", b"https://portal.example/react"), (b"content-type", b"application/json")],
        "client": ("127.0.0.1", 1),
    }
    return Request(scope, receive)


def _send(portal, message, settle=4.0):
    """Call the real endpoint; keep the loop alive so the background Enter retries run."""

    async def go():
        resp = await portal.api_chat_send(_request(portal, message))
        await asyncio.sleep(settle)
        return resp

    resp = asyncio.run(go())
    return resp.status_code, json.loads(resp.body)


def _received(out):
    raw = Path(out).read_bytes().decode("utf-8", errors="replace")
    raw = raw.replace("\x1b[200~", "").replace("\x1b[201~", "")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def _chat_log(portal):
    p = Path(portal.PORTAL_CHAT_LOG)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def _make_message(n_chars):
    # Mixed content: letters, quotes, shell-looking text, unicode, newlines.
    unit = 'line "q" \'s\' $HOME `x` ; | & é 漢字 🙂 0123456789\n'
    msg = (unit * (n_chars // len(unit) + 1))[:n_chars]
    return msg.strip() + " END-MARK-4934"


@pytest.mark.parametrize("n_chars", [200, 8000, 16000, 17000, 40000, 59000, 120000])
def test_message_of_any_size_reaches_the_pane_once(portal, pane, n_chars):
    session, out = pane
    msg = _make_message(n_chars)
    status, body = _send(portal, msg)
    assert status == 200, body
    assert body.get("delivered") is True or body.get("status") == "sent"
    got = _received(out)
    # complete and intact: first line, last line and total length all present
    assert msg in got, f"message not intact in pane (sent {len(msg)} chars, pane got {len(got)})"
    assert got.count("END-MARK-4934") == 1, "message delivered more than once"
    # It was submitted (an Enter followed the text).
    assert "\n" in got[got.index("END-MARK-4934"):]


def test_failed_delivery_is_visible_to_the_owner(portal, pane, monkeypatch):
    session, out = pane
    _aim(monkeypatch, portal, "no-such-session-4934")
    msg = _make_message(40000)
    status, body = _send(portal, msg, settle=1.0)
    assert status != 200
    assert body.get("delivered") is False
    assert body.get("error")
    notices = [m for m in _chat_log(portal) if m.get("role") == "assistant"]
    assert notices, "owner got no notice in the chat that the message was not delivered"
    assert "not delivered" in notices[-1]["text"].lower()
    # the notice must not dump the owner's whole message back
    assert len(notices[-1]["text"]) < 1500
    # nothing reached the pane
    assert "END-MARK-4934" not in _received(out)


def test_oversize_does_not_leave_tmux_buffers_behind(portal, pane):
    session, out = pane
    _send(portal, _make_message(40000), settle=1.5)
    r = subprocess.run(["tmux", "list-buffers"], capture_output=True, text=True)
    assert "portal_" not in r.stdout, r.stdout
