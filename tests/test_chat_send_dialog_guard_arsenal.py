"""The portal must never type into, or press Enter on, a Claude Code approval dialog (arsenal-art, 2026-12-05 and 2026-12-07).

Bug (read first-order from arsenal-art's transcripts, tool-call timings and the portal code): while a sub-agent's Bash
call waits on a Claude Code permission dialog ("Do you want to proceed?  1. Yes  2. No"), an owner message typed by the
portal goes into the dialog, where the characters are swallowed (they never reach the input box, so no user turn is ever
written), and the portal's Enter -- the first one and the five blind retry Enters -- selects the highlighted "1. Yes".
The owner's message is lost AND a security prompt is approved by a keypress nobody meant as an approval.
Seen at: 2026-12-05 10:57:40Z (dialog open 45 min), 17:42, 17:50, 17:54, 18:05, 18:24Z; 2026-12-07 12:05:26Z,
15:03:19Z, 15:10:14Z.

What this proves, by effect, on a PRIVATE tmux server (never the live one):
  * dialog on screen  -> NOTHING is typed, NO Enter is sent, the API answers 409 delivered=false reason=dialog_open,
                         and the owner gets a visible notice in the chat;
  * idle input box    -> the message arrives once and is submitted (behaviour unchanged);
  * a dialog that opens right AFTER the first Enter -> the blind retry Enters stop (at most 1 Enter in total);
  * the owner's own text that quotes dialog words, and a usage-limit "esc to cancel" banner, are NOT dialogs.

Run:  python3 -m pytest tests/test_chat_send_dialog_guard_arsenal.py -q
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

# A pane program that draws what Claude Code draws (a dialog, or an input box) and records every byte typed at it.
# Modes: dialog | composer | usage (input box + the usage-limit banner) | composer_then_dialog (a dialog opens at the first Enter).
PANE = textwrap.dedent(
    """
    import os, sys, tty
    out, mode_file = sys.argv[1], sys.argv[2]
    mode = open(mode_file).read().strip()
    tty.setraw(0)
    buf = ""
    def draw():
        s = "\\x1b[2J\\x1b[H"
        if mode == "dialog":
            s += (" Bash command from the web-dev agent\\r\\n   python3 fetch with a User-Agent that holds an email\\r\\n"
                  " Hook tool.check requires confirmation for this command\\r\\n\\r\\n Do you want to proceed?\\r\\n"
                  " \\u276f 1. Yes\\r\\n   2. No\\r\\n\\r\\n Enter to select \\u00b7 Esc to cancel\\r\\n")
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
            b = os.read(0, 65536)
            if not b:
                break
            f.write(b)
            for ch in b.decode("utf-8", errors="replace").replace("\\x1b[200~", "").replace("\\x1b[201~", ""):
                if ch == "\\r":
                    if mode == "composer_then_dialog":
                        mode = "dialog"
                    elif mode in ("composer", "usage"):
                        buf = ""
                elif mode in ("composer", "usage", "composer_then_dialog") and ch.isprintable() or ch == "\\n":
                    buf += ch
            draw()
    """
)


@pytest.fixture(scope="module")
def portal(tmp_path_factory):
    home = tmp_path_factory.mktemp("home-dialog-guard")
    (home / "config").mkdir(parents=True, exist_ok=True)
    tok = home / "token"
    tok.write_text("test-token")
    os.environ["HOME"] = str(home)
    os.environ["CIV_ROOT"] = str(home)
    os.environ["PORTAL_TOKEN_FILE"] = str(tok)
    os.environ.pop("TMUX", None)
    sys.path.insert(0, str(ROOT))
    return sys.modules.get("portal_server") or importlib.import_module("portal_server")


@pytest.fixture(autouse=True)
def _isolated_owner_hold(tmp_path, monkeypatch, portal):
    """The owner-message hold file (ticket 5000) lives in the portal folder; a test must never read or leave one there."""
    monkeypatch.setattr(portal, "_OWNER_HOLD_FILE", tmp_path / "portal-owner-hold.json", raising=False)


def _start(tmp_path, monkeypatch, portal, mode):
    sock = "dlg-" + uuid.uuid4().hex[:10]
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
    session = "dlg"
    subprocess.run([TMUX, "-L", sock, "new-session", "-d", "-s", session, "-x", "200", "-y", "50",
                    f"{sys.executable} {prog} {out} {mode_file}"], check=True, env=env)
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
    return sock, session, out, env


@pytest.fixture()
def make_pane(tmp_path, monkeypatch, portal):
    socks = []

    def make(mode):
        sock, session, out, env = _start(tmp_path, monkeypatch, portal, mode)
        socks.append((sock, env))
        return session, out

    yield make
    for sock, env in socks:
        subprocess.run([TMUX, "-L", sock, "kill-server"], env=env, check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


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


def _send(portal, message, settle=4.0):
    async def go():
        resp = await portal.api_chat_send(_request(message))
        await asyncio.sleep(settle)   # keep the loop alive so any background Enter retries run
        return resp
    resp = asyncio.run(go())
    return resp.status_code, json.loads(resp.body)


def _bytes(out):
    return Path(out).read_bytes()


def _chat_log(portal):
    p = Path(portal.PORTAL_CHAT_LOG)
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []


def test_dialog_open_nothing_typed_no_enter_and_owner_told(portal, make_pane):
    session, out = make_pane("dialog")
    status, body = _send(portal, "okay where is it at? send me the link")
    got = _bytes(out)
    assert got == b"", f"portal typed into a permission dialog: {got!r}"        # no text, no LF, no Enter
    # Ticket 5000 supersedes the old 409 refusal: the message is HELD (saved, typed after the box is gone), not dropped.
    assert status == 202, (status, body)
    assert body.get("delivered") is False and body.get("queued") is True and body.get("reason") == "question_open", body
    notices = [m for m in _chat_log(portal) if m.get("role") == "assistant"]
    assert notices, "owner got no notice in the chat"
    low = notices[-1]["text"].lower()
    assert "saved your message" in low and "question" in low, notices[-1]["text"]


def test_idle_input_box_delivers_once_and_submits(portal, make_pane):
    session, out = make_pane("composer")
    status, body = _send(portal, "hello unit MARK-DG1")
    got = _bytes(out).decode("utf-8", "replace")
    assert status == 200 and body.get("delivered") is True, (status, body)
    assert got.count("MARK-DG1") == 1
    assert "\r" in got[got.index("MARK-DG1"):]           # Enter followed the text


def test_dialog_that_opens_after_the_first_enter_stops_the_blind_retry_enters(portal, make_pane):
    session, out = make_pane("composer_then_dialog")
    status, body = _send(portal, "please prioritize jays login MARK-DG2", settle=4.0)
    got = _bytes(out).decode("utf-8", "replace")
    assert status == 200 and body.get("delivered") is True, (status, body)     # the first Enter went to a real input box
    assert got.count("\r") == 1, f"retry Enters were pressed on a dialog: {got.count(chr(13))} Enters in total"


def test_owner_text_that_quotes_dialog_words_is_still_delivered(portal, make_pane):
    session, out = make_pane("composer")
    msg = "he said:\nDo you want to proceed?\n 1. Yes\n 2. No\nEnter to select - Esc to cancel\nMARK-DG3"
    status, body = _send(portal, msg)
    got = _bytes(out).decode("utf-8", "replace")
    assert status == 200 and body.get("delivered") is True, (status, body)
    assert got.count("MARK-DG3") == 1


def test_usage_limit_banner_is_not_a_dialog(portal, make_pane):
    session, out = make_pane("usage")
    status, body = _send(portal, "are you back? MARK-DG4")
    got = _bytes(out).decode("utf-8", "replace")
    assert status == 200 and body.get("delivered") is True, (status, body)
    assert got.count("MARK-DG4") == 1


def test_screen_reader_on_the_dialog_text_fleet_support_captured_at_15_08z(portal):
    """The dialog text read on arsenal-art's pane on 2026-12-07 (ticket 4981 note), and normal screens."""
    dialog = ("Bash command from the web-dev agent\n Run shell command\n python3 Wikimedia search with User-Agent\n"
              " Hook tool.check requires confirmation for this command: This call input holds your account email "
              "address, which may leave this machine.\n Do you want to proceed?\n ❯ 1. Yes\n   2. No\n")
    assert portal._screen_has_dialog(dialog)
    assert portal._screen_has_dialog("Do you want to make this edit to x.py?\n ❯ 1. Yes\n   2. Yes, allow all\n   3. No\n")
    assert portal._screen_has_dialog("Which one?\n ❯ 1. A\n   2. B\n Enter to select · ↑/↓ to navigate · Esc to cancel\n")
    box = "╭" + "─" * 30 + "╮\n│ > \n╰" + "─" * 30 + "╯\n  ? for shortcuts\n"
    assert not portal._screen_has_dialog(box)
    assert not portal._screen_has_dialog("Continuing automatically at 12pm · esc to cancel\n" + box)
    assert not portal._screen_has_dialog("")
