"""No network. All logins and responses below are synthetic."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from hermes_mcp_admin.routers import config
from hermes_mcp_server import server

@pytest.fixture
def dashboard(monkeypatch):
    real_client = httpx.AsyncClient

    def install(prefix="", scheme="https", permissive=False):
        base = scheme + "://192.0.2.21" + prefix
        conn = dict(dashboard_url=base, dashboard_username="fixture", dashboard_password="fixture")
        for key, value in conn.items():
            monkeypatch.setenv("HERMES_" + key.upper(), value)
        monkeypatch.setattr(config, "get_config_store", lambda: SimpleNamespace(get=AsyncMock(return_value=conn)))
        monkeypatch.setattr(server, "_cookie_cache", {})
        monkeypatch.setattr(server, "_login_locks", {})
        state = SimpleNamespace(events=[], login={"ok": True, "next": "/"}, issue=True, rejected=0, scope=prefix or "/", sessions={"sessions": [{"id": "project"}], "total": 1})
        name = (("__Secure-" if prefix else "__Host-") if scheme == "https" else "") + "hermes_session_at"
        def respond(req):
            assert req.url.host == "192.0.2.21" and req.url.path.startswith(prefix + "/")
            path = req.url.path[len(prefix):]
            if path == "/auth/password-login":
                assert req.method == "POST"
                state.events.append(200)
                attrs = "; HttpOnly; Path=" + state.scope + ("; Secure" if scheme == "https" else "")
                return httpx.Response(200, json=state.login, headers={"set-cookie": name+"=fixture"+attrs}
                                      if state.issue else {})
            assert req.method == "GET"
            data = {"/api/sessions": state.sessions,
                    "/api/cron/jobs": [{"id": "job", "enabled": True}], "/api/config": {"model": "test"}}[path]
            # Synthetic server implements the two read policies. No request material is logged.
            valid = any(key+"=fixture" in req.headers.get("cookie","").replace('"','').split("; ")
                        for key in ([name, "hermes_session_at"] if permissive else [name]))
            if not valid or state.rejected:
                state.rejected = max(0, state.rejected - 1)
                state.events.append(401)
                return httpx.Response(401, json={"reason": "no_cookie"})
            state.events.append(200)
            return httpx.Response(200, json=data)
        monkeypatch.setattr(httpx, "AsyncClient", lambda *a, **kw: real_client(
            *a, **kw, trust_env=False, transport=httpx.MockTransport(respond)))
        return state
    return install

@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["session", "cron", "stored"])
@pytest.mark.parametrize("prefix,scheme,permissive", [
    ("", "https", False), ("/dashboard", "https", False), ("", "http", False), ("/dashboard", "http", False),
    ("", "https", True)])
async def test_read(dashboard, tool, prefix, scheme, permissive):
    state = dashboard(prefix, scheme, permissive)
    try:
        if tool == "session":
            assert json.loads(await server.hermes_session(action="list"))["sessions"][0]["id"] == "project"
        elif tool == "cron":
            assert json.loads(await server.hermes_cron(action="list"))["jobs"][0]["id"] == "job"
        else:
            assert (await config.test_dashboard()).success, state.events
    except httpx.HTTPStatusError:
        pytest.fail(f"HTTP sequence {state.events}")
    assert state.events == [200, 200]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["session", "stored"])
@pytest.mark.parametrize("body,issue", [({"ok": False}, True), ({"ok": 1}, True),
                                          ({"ok": True}, False), ("html", True)])
async def test_unconfirmed_login_stops_before_read(dashboard, tool, body, issue):
    state = dashboard()
    state.login, state.issue = body, issue
    if tool == "session":
        with pytest.raises(ValueError, match="BACKEND_UNEXPECTED_RESPONSE"):
            await server.hermes_session(action="list")
    else:
        assert not (await config.test_dashboard()).success
    assert state.events == [200]


@pytest.mark.asyncio
async def test_two_poll_cycles_and_expiry(dashboard, monkeypatch):
    state = dashboard("/dashboard")
    now = [1000]
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: now[0]))
    for cycle in range(2):
        sessions = json.loads(await server.hermes_session(action="list"))
        jobs = json.loads(await server.hermes_cron(action="list"))
        assert sessions["sessions"][0]["id"] == "project" and jobs["jobs"][0]["id"] == "job"
        assert state.events == [200, 200, 200] * (cycle + 1)
        now[0] += 900


@pytest.mark.asyncio
@pytest.mark.parametrize("refusals", [1, 2])
async def test_bounded_get_recovery(dashboard, refusals):
    state = dashboard("/dashboard")
    state.rejected = refusals
    if refusals == 2:
        with pytest.raises(httpx.HTTPStatusError):
            await server.hermes_cron(action="list")
    else:
        assert json.loads(await server.hermes_cron(action="list"))["jobs"][0]["id"] == "job"
    assert state.events == [200, 401, 200, 401 if refusals == 2 else 200]


@pytest.mark.asyncio
async def test_admin_proxy(dashboard, monkeypatch):
    from hermes_mcp_admin.routers import dashboard_proxy
    from hermes_mcp_admin import dashboard_auth
    state = dashboard("/dashboard")
    monkeypatch.setattr(dashboard_auth, "_cookie_cache", {})
    monkeypatch.setattr(dashboard_proxy, "get_config_store", config.get_config_store)
    assert (await dashboard_proxy.list_cron_jobs())[0]["id"] == "job"
    assert state.events == [200, 200]


@pytest.mark.asyncio
async def test_mcp_client_lists_and_rejects_missing_sessions(dashboard):
    from mcp.client import Client

    state = dashboard()
    async with Client(server.mcp, mode="legacy") as client:
        for tool, field, expected in (("hermes_session", "sessions", "project"), ("hermes_cron", "jobs", "job")):
            result = await client.call_tool(tool, {"action": "list"})
            assert not result.is_error
            assert json.loads(result.content[0].text)[field][0]["id"] == expected
        state.sessions = {}
        bad = await client.call_tool("hermes_session", {"action": "list"})
        assert bad.is_error and "BACKEND_UNEXPECTED_RESPONSE" in bad.content[0].text
    assert state.events == [200] * 4


@pytest.mark.asyncio
async def test_cookie_outside_api_path_is_never_forced(dashboard):
    state = dashboard("/dashboard")
    state.scope = "/dashboard/auth"
    with pytest.raises(httpx.HTTPStatusError):
        await server.hermes_session(action="list")
    assert state.events == [200, 401, 200, 401]


def test_config_changes_require_fresh_child_environment(monkeypatch):
    from hermes_mcp_admin.main import LAUNCH_POLICY
    from mcp_admin_core.process import _build_subprocess_env

    stored = {"dashboard_url": "https://fixture.invalid", "dashboard_username": "fixture",
              "dashboard_password": "synthetic-A"}
    def load():
        env = _build_subprocess_env(stored, {}, policy=LAUNCH_POLICY)
        for field in stored:
            key = "HERMES_" + field.upper()
            monkeypatch.setenv(key, env[key])
    load()
    stored["dashboard_password"] = "synthetic-B"
    assert server._get_connection()["dashboard_password"] == "synthetic-A"
    load()
    assert server._get_connection()["dashboard_password"] == "synthetic-B"
