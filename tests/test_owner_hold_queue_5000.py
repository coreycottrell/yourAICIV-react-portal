"""An owner message must never be typed into the AI's open question box; it is HELD and typed once after the box is gone
(ticket 5000 flux-susan 2026-12-08 16:14Z; same class as 4998 vex-trevor 14:30Z and 4938 arsenal-art).

Bug (read first-order from the three tickets): while the AI's own AskUserQuestion box is open it owns the keyboard. The portal
typed the owner's chat message or the upload notice at it (flux-susan: 454 characters, 3 s after the box opened), the box
swallowed it (no user turn is ever written) and the Enter could pick the box's default answer. The owner's message was lost.

What this proves, by effect, on a PRIVATE tmux server (never the live one); a pane program draws what Claude Code draws
(an AskUserQuestion box, a review screen, an input box) and records every byte typed at it:
  * box open, chat   -> HTTP 202 queued, NOTHING typed, the message sits in the hold file, the owner sees a notice;
  * box open, upload -> the upload is saved, NOTHING typed, the notice is held, the acknowledgement says it is waiting;
  * box gone         -> the drain types the held message ONCE with its Enter; a second drain types nothing (no duplicate);
  * two held         -> delivered in the order they were sent, once each; a new message never overtakes a held one;
  * box closed       -> a message is typed at once, once, and nothing is held (behaviour unchanged);
  * the review screen ("Review your answers / Submit answers") and the plain permission box both count as boxes; the owner's
    own text that quotes the words does not, and the usage-limit banner does not;
  * a held message older than a day is never typed; the owner is told to resend.

Run:  python3 -m pytest tests/test_owner_hold_queue_5000.py -q
"""
import asyncio
import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import time
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TMUX = shutil.which("tmux")
pytestmark = pytest.mark.skipif(TMUX is None, reason="tmux not installed")

# Modes (read from a file every 0.1 s, so a test can close or open the box while the portal runs):
#   askq    the AskUserQuestion box ("Enter to select"), askq_review the last screen of it, perm the permission box,
#   perm_subagent (ticket 5003) a sub-agent's "Dangerous rm operation" permission dialog with an 8-line agent panel under it,
#   composer the input box, usage the input box plus the usage-limit banner.
PANE = textwrap.dedent(
    """
    import os, select, sys, tty
    out, mode_file = sys.argv[1], sys.argv[2]
    def rd():
        try:
            return open(mode_file).read().strip()
        except Exception:
            return "composer"
    mode = rd()
    tty.setraw(0)
    buf = ""
    def draw():
        s = "\\x1b[2J\\x1b[H"
        if mode == "askq":
            s += (" Which database should the staging site use?\\r\\n\\r\\n \\u276f 1. Live Supabase (Recommended)\\r\\n   2. Test project\\r\\n"
                  "   3. Type something.\\r\\n\\r\\n Enter to select \\u00b7 \\u2191/\\u2193 to navigate \\u00b7 Esc to cancel\\r\\n")
        elif mode == "askq_review":
            s += (" Review your answers\\r\\n\\r\\n  Reuse HIPAA key -> Reuse HIPAA key\\r\\n  Use live Supabase -> Use live Supabase\\r\\n\\r\\n"
                  " Ready to submit your answers?\\r\\n \\u276f 1. Submit answers\\r\\n   2. Cancel\\r\\n")
        elif mode == "perm_subagent":
            s += (" fb-eval needs permission\\r\\n\\r\\n Bash command\\r\\n\\r\\n   rm -f ../evapng/*\\r\\n   Remove evaluation png files\\r\\n\\r\\n"
                  " Dangerous rm operation not ruled out - the shell may read this command differently than it was parsed\\r\\n"
                  " Do you want to proceed?\\r\\n \\u276f 1. Yes\\r\\n   2. No\\r\\n\\r\\n Esc to cancel \\u00b7 Tab to amend\\r\\n\\r\\n"
                  + "".join("  \\u25cb fb-agent-%d  running\\r\\n" % i for i in range(8)))
        elif mode == "perm":
            s += (" Bash command\\r\\n   python3 fetch.py\\r\\n\\r\\n Do you want to proceed?\\r\\n \\u276f 1. Yes\\r\\n   2. No\\r\\n")
        else:
            if mode == "usage":
                s += " Continuing automatically at 12pm \\u00b7 esc to cancel\\r\\n"
            s += "\\u256d" + "\\u2500" * 40 + "\\u256e\\r\\n\\u2502 > " + buf.replace("\\n", "\\r\\n\\u2502   ") + "\\r\\n\\u2570" + "\\u2500" * 40 + "\\u256f\\r\\n  ? for shortcuts\\r\\n"
        os.write(1, s.encode())
    os.write(1, b"\\x1b[?2004h")
    draw()
    open(out + ".ready", "w").close()
    with open(out, "ab", buffering=0) as f:
        while True:
            r, _, _ = select.select([0], [], [], 0.1)
            m = rd()
            if m != mode:
                mode = m
                draw()
            if not r:
                continue
            b = os.read(0, 65536)
            if not b:
                break
            f.write(b)
            for ch in b.decode("utf-8", errors="replace").replace("\\x1b[200~", "").replace("\\x1b[201~", ""):
                if ch == "\\r":
                    if mode in ("composer", "usage"):
                        buf = ""
                elif mode in ("composer", "usage") and ch.isprintable() or ch == "\\n":
                    buf += ch
            draw()
    """
)


@pytest.fixture(scope="module")
def portal(tmp_path_factory):
    home = tmp_path_factory.mktemp("home-owner-hold")
    (home / "config").mkdir(parents=True, exist_ok=True)
    tok = home / "token"
    tok.write_text("test-token")
    os.environ["HOME"] = str(home)
    os.environ["CIV_ROOT"] = str(home)
    os.environ["PORTAL_TOKEN_FILE"] = str(tok)
    os.environ.pop("TMUX", None)
    sys.path.insert(0, str(ROOT))
    return sys.modules.get("portal_server") or importlib.import_module("portal_server")


@pytest.fixture
def make_pane(tmp_path, monkeypatch, portal):
    socks = []

    def _make(mode):
        sock = "hold-" + uuid.uuid4().hex[:10]
        shim_dir = tmp_path / "bin"
        shim_dir.mkdir(exist_ok=True)
        shim = shim_dir / "tmux"
        shim.write_text(f'#!/bin/sh\nexec {TMUX} -L {sock} "$@"\n')
        shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
        monkeypatch.delenv("TMUX", raising=False)
        monkeypatch.setenv("PATH", f"{shim_dir}{os.pathsep}{os.environ['PATH']}")
        out = tmp_path / "pane.bin"
        mode_file = tmp_path / "mode"
        mode_file.write_text(mode)
        prog = tmp_path / "pane.py"
        prog.write_text(PANE)
        env = {k: v for k, v in os.environ.items() if k != "TMUX"}
        session = "hold"
        subprocess.run([TMUX, "-L", sock, "new-session", "-d", "-s", session, "-x", "200", "-y", "50",
                        f"{sys.executable} {prog} {out} {mode_file}"], check=True, env=env)
        socks.append((sock, env))
        for _ in range(100):
            if Path(str(out) + ".ready").exists():
                break
            time.sleep(0.05)
        else:
            raise RuntimeError("test pane never became ready")
        time.sleep(0.3)
        monkeypatch.setattr(portal, "get_tmux_session", lambda: session)
        if hasattr(portal, "_find_primary_pane"):
            monkeypatch.setattr(portal, "_find_primary_pane", lambda: session)
        monkeypatch.setattr(portal, "check_auth", lambda request: True)
        monkeypatch.setattr(portal, "PORTAL_CHAT_LOG", tmp_path / "portal-chat.jsonl")
        monkeypatch.setattr(portal, "_OWNER_HOLD_FILE", tmp_path / "portal-owner-hold.json", raising=False)
        monkeypatch.setattr(portal, "UPLOADS_DIR", tmp_path / "uploads")
        (tmp_path / "uploads").mkdir(exist_ok=True)
        return mode_file, out

    yield _make
    for sock, env in socks:
        subprocess.run([TMUX, "-L", sock, "kill-server"], env=env, check=False, capture_output=True)


def _request(message):
    from starlette.requests import Request
    body = json.dumps({"message": message}).encode()
    sent = {"done": False}

    async def receive():
        if sent["done"]:
            return {"type": "http.disconnect"}
        sent["done"] = True
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {"type": "http", "method": "POST", "path": "/api/chat/send", "query_string": b"",
             "headers": [(b"referer", b"https://portal.example/react"), (b"content-type", b"application/json")],
             "client": ("127.0.0.1", 1)}
    return Request(scope, receive)


def _upload_request(name, data, caption=""):
    from starlette.requests import Request

    class _Up:
        filename = name

        async def read(self):
            return data

    class _Req(Request):
        async def form(self):
            return {"file": _Up(), "caption": caption}

    scope = {"type": "http", "method": "POST", "path": "/api/chat/upload", "query_string": b"", "headers": [],
             "client": ("127.0.0.1", 1)}

    async def receive():
        return {"type": "http.disconnect"}

    return _Req(scope, receive)


def _send(portal, message, settle=0.6):
    async def go():
        resp = await portal.api_chat_send(_request(message))
        await asyncio.sleep(settle)   # keep the loop alive so any background Enter retries run
        return resp
    resp = asyncio.run(go())
    return resp.status_code, json.loads(resp.body)


def _upload(portal, name, caption="", settle=0.6):
    async def go():
        resp = await portal.api_chat_upload(_upload_request(name, b"\x89PNG-test", caption))
        await asyncio.sleep(settle)
        return resp
    resp = asyncio.run(go())
    return resp.status_code, json.loads(resp.body)


def _drain(portal, settle=2.5):
    async def go():
        n = await portal._owner_hold_drain_once()
        await asyncio.sleep(settle)   # background retry Enters
        return n
    return asyncio.run(go())


def _bytes(out):
    return Path(out).read_bytes()


def _hold(portal):
    p = Path(portal._OWNER_HOLD_FILE)
    return json.loads(p.read_text()) if p.exists() else []


def _chat_log(portal):
    p = Path(portal.PORTAL_CHAT_LOG)
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


@pytest.mark.parametrize("box", ["askq", "askq_review", "perm"])
def test_box_open_chat_is_held_not_typed_then_delivered_once_after_the_box_closes(portal, make_pane, box):
    mode_file, out = make_pane(box)
    status, body = _send(portal, "here is the screenshot you asked for MARK-QB1")
    assert _bytes(out) == b"", f"portal typed into an open box: {_bytes(out)!r}"        # no text, no LF, no Enter
    assert status == 202 and body.get("queued") is True and body.get("delivered") is False, (status, body)
    held = _hold(portal)
    assert len(held) == 1 and "MARK-QB1" in held[0]["text"] and held[0]["kind"] == "chat"
    notes = [m for m in _chat_log(portal) if m.get("role") == "assistant"]
    assert notes and "saved your message" in notes[-1]["text"], notes
    # still blocked: a drain pass types nothing and keeps the message
    assert _drain(portal, settle=0.2) == 0 and _bytes(out) == b"" and len(_hold(portal)) == 1
    mode_file.write_text("composer")                  # the box is answered / closed
    time.sleep(0.4)
    assert _drain(portal) == 1
    got = _bytes(out).decode("utf-8", "replace")
    assert got.count("MARK-QB1") == 1, got
    assert "\r" in got[got.index("MARK-QB1"):]          # its Enter followed the text
    assert _hold(portal) == []
    assert _drain(portal, settle=0.2) == 0
    assert _bytes(out).decode("utf-8", "replace").count("MARK-QB1") == 1   # no duplicate delivery


def test_box_closed_message_is_typed_at_once_and_nothing_is_held(portal, make_pane):
    mode_file, out = make_pane("composer")
    status, body = _send(portal, "hello unit MARK-QB2")
    got = _bytes(out).decode("utf-8", "replace")
    assert status == 200 and body.get("delivered") is True, (status, body)
    assert got.count("MARK-QB2") == 1 and "\r" in got[got.index("MARK-QB2"):]
    assert _hold(portal) == []


def test_upload_notice_is_held_while_the_box_is_open_and_typed_once_after(portal, make_pane):
    mode_file, out = make_pane("askq")
    status, body = _upload(portal, "labs.png", caption="MARK-QB3 please read")
    assert status == 200 and body.get("ok") is True and body.get("queued") is True, (status, body)
    assert _bytes(out) == b"", f"upload notice typed into an open box: {_bytes(out)!r}"
    assert "waiting" in body["ack"] and "Processing" not in body["ack"], body["ack"]
    assert Path(body["path"]).exists()                  # the file itself was saved
    held = _hold(portal)
    assert len(held) == 1 and held[0]["kind"] == "upload" and "labs.png" in held[0]["text"]
    mode_file.write_text("composer")
    time.sleep(0.4)
    assert _drain(portal) == 1
    got = _bytes(out).decode("utf-8", "replace")
    assert got.count("Portal Upload") == 1 and "MARK-QB3" in got and _hold(portal) == []


def test_upload_with_the_box_closed_is_typed_at_once(portal, make_pane):
    mode_file, out = make_pane("composer")
    status, body = _upload(portal, "photo.png", caption="MARK-QB4")
    got = _bytes(out).decode("utf-8", "replace")
    assert status == 200 and body.get("queued") is False and "Processing" in body["ack"], (status, body)
    assert got.count("MARK-QB4") == 1 and _hold(portal) == []


def test_held_messages_keep_their_order_and_a_new_one_never_overtakes(portal, make_pane):
    mode_file, out = make_pane("askq")
    for tag in ("MARK-A1", "MARK-A2"):
        status, body = _send(portal, f"message {tag}", settle=0.1)
        assert status == 202, (status, body)
    mode_file.write_text("composer")                    # the box is gone BUT two messages are still waiting
    time.sleep(0.4)
    status, body = _send(portal, "message MARK-A3", settle=0.1)
    assert status == 202 and body.get("queued") is True, (status, body)   # it queues behind them, never overtakes
    assert _bytes(out) == b""
    for _ in range(3):
        _drain(portal, settle=0.3)
    got = _bytes(out).decode("utf-8", "replace")
    assert [got.count(t) for t in ("MARK-A1", "MARK-A2", "MARK-A3")] == [1, 1, 1], got
    assert got.index("MARK-A1") < got.index("MARK-A2") < got.index("MARK-A3")
    assert _hold(portal) == []


def test_a_held_message_older_than_a_day_is_never_typed(portal, make_pane):
    mode_file, out = make_pane("composer")
    Path(portal._OWNER_HOLD_FILE).write_text(json.dumps([{"id": "hold-old", "kind": "chat", "text": "[portal] MARK-OLD",
                                                          "msg_id": None, "queued_at": int(time.time()) - 2 * 86400, "attempts": 0}]))
    assert _drain(portal, settle=0.2) == 0
    assert b"MARK-OLD" not in _bytes(out) and _hold(portal) == []
    notes = [m for m in _chat_log(portal) if m.get("role") == "assistant"]
    assert notes and "send it again" in notes[-1]["text"]


def test_pending_endpoint_lists_the_waiting_messages_without_their_text(portal, make_pane):
    mode_file, out = make_pane("askq")
    _send(portal, "secret words MARK-QB5", settle=0.1)

    async def go():
        from starlette.requests import Request
        scope = {"type": "http", "method": "GET", "path": "/api/chat/pending", "query_string": b"", "headers": [], "client": ("127.0.0.1", 1)}
        return await portal.api_chat_pending(Request(scope))
    resp = asyncio.run(go())
    body = json.loads(resp.body)
    assert body["count"] == 1 and body["items"][0]["kind"] == "chat" and "MARK-QB5" not in resp.body.decode()


def test_screen_reader_knows_the_boxes_and_not_ordinary_screens(portal):
    askq = " Which one?\n ❯ 1. A\n   2. B\n Enter to select · ↑/↓ to navigate · Esc to cancel\n"
    review = " Review your answers\n  Use live Supabase -> Use live Supabase\n Ready to submit your answers?\n ❯ 1. Submit answers\n   2. Cancel\n"
    box = "╭" + "─" * 30 + "╮\n│ > \n╰" + "─" * 30 + "╯\n  ? for shortcuts\n"
    assert portal._screen_has_dialog(askq)
    assert portal._screen_has_dialog(review)
    assert not portal._screen_has_dialog(box)
    assert not portal._screen_has_dialog("Continuing automatically at 12pm · esc to cancel\n" + box)
    assert not portal._screen_has_dialog("")
    # the owner's own text that quotes the words is not a box
    own = "[portal] he said: Review your answers\nSubmit answers"
    assert not portal._screen_has_dialog("│ > " + own.replace("\n", "\n│   ") + "\n" + box, own)


# ---- ticket 5003: a SUB-AGENT's permission dialog (flux-susan 2026-12-08 17:41:17Z; an owner message beginning "1" was typed into
# fb-eval's "Dangerous rm operation ... Do you want to proceed? 1. Yes / 2. No" and most likely answered Yes) -----------------------
_RULE = "\u2500" * 60
_IDLE = "\n".join([_RULE, "\u276f ", _RULE, "  ? for shortcuts"])
_MAIN = (" Bash command\n\n   rm -f ../evapng/*\n   Remove evaluation png files\n\n"
         " Dangerous rm operation not ruled out - the shell may read this command differently than it was parsed\n"
         " Do you want to proceed?\n \u276f 1. Yes\n   2. No\n\n Esc to cancel \u00b7 Tab to amend\n")
_EARLIER = "\u25cf earlier output line\n" * 12
_PANEL = "\n".join("  \u25cb fb-agent-%d  running" % i for i in range(8)) + "\n"


def _boxed(text):
    return "\n".join(("\u2502 " + ln) if ln.strip() else "\u2502" for ln in text.splitlines()) + "\n"


@pytest.mark.parametrize("name,screen", [
    ("main-session dialog (arsenal-art verbatim)", _EARLIER + _MAIN),
    ("sub-agent header above", _EARLIER + "  fb-eval needs permission\n" + _MAIN),
    ("agent panel of 8 lines below", _EARLIER + _MAIN + "\n" + _PANEL),
    ("agent panel below, no Esc footer", _EARLIER + _MAIN.replace(" Esc to cancel \u00b7 Tab to amend\n", "") + "\n" + _PANEL),
    ("dialog drawn inside a border", _EARLIER + _boxed(_MAIN) + _PANEL),
    ("option 2 is 'don't ask again'", _EARLIER + _MAIN.replace("   2. No", "   2. Yes, and don't ask again for rm commands\n   3. No") + _PANEL),
])
def test_reader_sees_the_subagent_permission_dialog(portal, name, screen):
    assert portal._screen_has_dialog(screen) is True, name


@pytest.mark.parametrize("name,screen", [
    ("idle input box", _EARLIER + _IDLE),
    ("old dialog in scrollback above an idle input box", _MAIN + "\u25cf Done.\n" * 10 + _IDLE),
    ("old dialog above an idle input box and a status panel", _MAIN + "\u25cf Done.\n" * 3 + _IDLE + "\n" + _PANEL),
])
def test_reader_ignores_a_finished_dialog(portal, name, screen):
    assert portal._screen_has_dialog(screen) is False, name


def test_messages_that_look_like_an_answer_are_held_at_a_subagent_dialog_then_delivered_once_in_order(portal, make_pane):
    mode_file, out = make_pane("perm_subagent")
    msgs = ["1. use the second approach MARK-S1", "y", "Yes"]
    for m in msgs:
        status, body = _send(portal, m, settle=0.1)
        assert status == 202 and body.get("queued") is True and body.get("delivered") is False, (m, status, body)
    assert _bytes(out) == b"", f"portal typed into the sub-agent dialog: {_bytes(out)!r}"      # no digit, no letter, no Enter
    held = _hold(portal)
    assert len(held) == 3 and all(m in h["text"] for m, h in zip(msgs, held)), held
    for _ in range(3):                                   # the dialog stays open: still nothing typed
        assert _drain(portal, settle=0.2) == 0 and _bytes(out) == b""
    mode_file.write_text("composer")                     # the dialog is answered
    time.sleep(0.4)
    for _ in range(4):
        _drain(portal, settle=0.4)
    got = _bytes(out).decode("utf-8", "replace")
    import re
    lines = [ln.strip("\r") for ln in got.split("\n") if ln.strip("\r")]
    assert [re.sub(r"^\[[^\]]+\] ", "", ln) for ln in lines] == msgs, lines          # each once, in the order sent, none typed twice
    assert _hold(portal) == []
