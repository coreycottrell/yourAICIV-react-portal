"""Ticket 4958 (vantage-vishal, 2026-12-08): POST /api/auth/start must not run the sign-in flow while Claude is signed in and running.

The flow killed a healthy Claude, recreated tmux and looped `claude /login` four times; the owner's queued messages sat unseen.
Contract pinned here (no real tmux, no real Claude: every probe is stubbed):
  1. authenticated + Claude running + a normal screen -> 200 already_authenticated, the state machine is NOT called.
  2. not authenticated -> the flow runs (a signed-out owner is never blocked).
  3. credentials look valid but the screen shows a signed-out banner -> the flow runs (stale file, real sign-in needed).
  4. Claude not running in the pane -> the flow runs.
  5. {"force_reauth": true} -> the flow runs (deliberate account switch).
  6. an empty screen capture, or any error in the check -> the flow runs (old behaviour, never a stranded owner).
"""
import asyncio
import json
import os
import sys
from unittest import mock

import pytest

PORTAL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PORTAL_DIR not in sys.path:
    sys.path.insert(0, PORTAL_DIR)

import portal_server  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402

HEALTHY = "● Working on it\n\n> \n  ? for shortcuts\n"


class _Req:
    def __init__(self, body=None, raises=False):
        self._body, self._raises = body, raises

    async def json(self):
        if self._raises:
            raise ValueError("no body")
        return self._body


def _run(req, *, authed=True, running=True, screen=HEALTHY, status_raises=False):
    calls = {"machine": 0}

    async def machine(pane):
        calls["machine"] += 1
        return {"started": True, "url": "https://claude.ai/oauth/authorize?state=x"}

    async def status(request):
        if status_raises:
            raise RuntimeError("boom")
        return JSONResponse({"authenticated": authed})

    async def is_running(pane):
        return running

    async def out(cmd, timeout=5):
        return screen

    async def pane():
        return "%1"

    async def noop(*a, **k):
        return None

    with mock.patch.object(portal_server, "check_auth", lambda r: True), \
         mock.patch.object(portal_server, "_find_primary_pane_async", pane), \
         mock.patch.object(portal_server, "_run_auth_state_machine", machine), \
         mock.patch.object(portal_server, "api_claude_auth_status", status), \
         mock.patch.object(portal_server, "_is_claude_running_async", is_running), \
         mock.patch.object(portal_server, "_run_subprocess_output", out), \
         mock.patch.object(portal_server, "get_tmux_session", lambda *a, **k: "x-primary"), \
         mock.patch.object(portal_server, "_save_portal_message", lambda *a, **k: None):
        resp = asyncio.run(portal_server.api_claude_auth_start(req))
    return resp, calls["machine"]


def test_signed_in_and_running_is_refused_and_flow_not_started():
    resp, machine_calls = _run(_Req({}))
    assert machine_calls == 0
    assert resp.status_code == 200
    body = json.loads(resp.body)
    assert body["already_authenticated"] is True and body["refused_while_authenticated"] is True


def test_signed_out_owner_is_never_blocked():
    resp, machine_calls = _run(_Req({}), authed=False)
    assert machine_calls == 1 and json.loads(resp.body)["started"] is True


@pytest.mark.parametrize("banner", [
    "Not logged in · Run /login", "Please run /login", "Invalid API key", "OAuth token has expired", "API Error: authentication_error",
])
def test_valid_looking_creds_but_signed_out_screen_still_runs_the_flow(banner):
    _, machine_calls = _run(_Req({}), screen="some output\n" + banner + "\n> ")
    assert machine_calls == 1


def test_claude_not_running_runs_the_flow():
    _, machine_calls = _run(_Req({}), running=False)
    assert machine_calls == 1


def test_force_reauth_runs_the_flow():
    _, machine_calls = _run(_Req({"force_reauth": True}))
    assert machine_calls == 1


@pytest.mark.parametrize("kw", [{"screen": ""}, {"screen": None}, {"status_raises": True}])
def test_empty_screen_or_check_error_falls_back_to_old_behaviour(kw):
    _, machine_calls = _run(_Req({}), **kw)
    assert machine_calls == 1


def test_missing_body_still_guards():
    resp, machine_calls = _run(_Req(raises=True))
    assert machine_calls == 0 and json.loads(resp.body)["already_authenticated"] is True
