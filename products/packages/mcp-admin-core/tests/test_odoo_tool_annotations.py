"""Outward Odoo hints through the gateway; no child/backend service is started."""
from __future__ import annotations

import asyncio
import copy
import json

import httpx
import pytest

from mcp_admin_core import proxy, tool_filter
from odoo_mcp_admin import tool_registry
from odoo_mcp_admin.tool_annotations import filter_tool_annotations


FIVE = {"submit_async_task", "cancel_async_task", "index_knowledge", "preview_write", "validate_write"}
LOOSE = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
CAUTIOUS = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False, "openWorldHint": True}


def listing():
    tools = []
    for name in sorted(FIVE) + ["search_records", "future_tool"]:
        tools.append({
            "name": name, "description": "Retained description", "title": "Retained title",
            "inputSchema": {"type": "object", "properties": {"x": {"type": "integer"}}},
            "outputSchema": {"type": "object", "properties": {"ok": {"type": "boolean"}}},
            "annotations": {**LOOSE, "title": "Hint title", "vendorHint": {"future": True}},
            "_meta": {"extension": "retained"},
        })
    return {"jsonrpc": "2.0", "id": 1, "result": {"tools": tools, "nextCursor": "next"}}


def expected(document, disabled=()):
    wanted = copy.deepcopy(document)
    wanted["result"]["tools"] = [t for t in wanted["result"]["tools"] if t["name"] not in disabled]
    for tool in wanted["result"]["tools"]:
        if tool["name"] in FIVE:
            tool["annotations"] = {"title": "Hint title", "vendorHint": {"future": True}}
    return wanted


@pytest.mark.parametrize("annotations,want", [
    (LOOSE, None),
    (CAUTIOUS, CAUTIOUS),
    ({**LOOSE, "openWorldHint": True}, {"openWorldHint": True}),
    ({"readOnlyHint": 0, "destructiveHint": 1, "idempotentHint": None, "vendorHint": "unknown"},
     {"vendorHint": "unknown"}),
    ({"title": "Preserved", "futureHint": True}, {"title": "Preserved", "futureHint": True}),
    (None, None),
])
def test_only_known_hints_are_filtered_with_exact_bool_semantics(annotations, want):
    row = {"name": "submit_async_task", "inputSchema": {"type": "object"}}
    if annotations is not None:
        row["annotations"] = copy.deepcopy(annotations)
    before = copy.deepcopy(row)
    changed = filter_tool_annotations(row)
    assert row.get("annotations") == want
    assert changed == (before != row)
    assert row["name"] == before["name"] and row["inputSchema"] == before["inputSchema"]
    assert filter_tool_annotations(row) is False


def test_pinned_41_tool_metadata_and_child_lane_annotations_are_preserved():
    from odoo_mcp.server import mcp
    from odoo_mcp_admin.concurrency import is_read_only

    tools = asyncio.run(mcp.list_tools())
    before = [t.model_dump(by_alias=True, exclude_none=True) for t in tools]
    assert len(before) == 41
    raw = json.dumps({"id": 1, "result": {"tools": before}}).encode()
    after = json.loads(tool_filter.filter_json_body(raw, frozenset(),
                       filter_annotations=filter_tool_annotations))["result"]["tools"]
    assert [t["name"] for t in after] == [t["name"] for t in before]
    for old, new in zip(before, after):
        if old["name"] in FIVE:
            kept = {"openWorldHint": True} if old["name"] in {"index_knowledge", "validate_write"} else None
            assert new.get("annotations") == kept
            assert {k: v for k, v in old.items() if k != "annotations"} == {
                k: v for k, v in new.items() if k != "annotations"}
        else:
            assert new == old
    assert [t.model_dump(by_alias=True, exclude_none=True) for t in tools] == before
    assert all(is_read_only(t.annotations) for t in mcp._tool_manager.list_tools() if t.name in FIVE)


def test_odoo_app_registers_only_the_outward_hook():
    from odoo_mcp_admin.main import app

    assert app.state.tool_registry.filter_tool_annotations is filter_tool_annotations


class Chunks(httpx.AsyncByteStream):
    def __init__(self, content):
        self.content = content

    async def __aiter__(self):
        for piece in (self.content[:11], self.content[11:97], self.content[97:]):
            yield piece


@pytest.fixture
def gateway(make_app, monkeypatch, synthetic_child):
    upstreams = []

    def make(document, transport, *, odoo=True, disabled=()):
        raw = json.dumps(document).encode()
        wire = (b": ping\r\n\r\nevent: message\r\nid: event-1\r\ndata: " + raw + b"\r\n\r\n"
                if transport != "json" else raw)
        content_type = "application/json" if transport == "json" else "text/event-stream"
        received = []

        def handle(request):
            received.append(request.content)
            return httpx.Response(200, headers={"content-type": content_type}, stream=Chunks(wire))

        upstream = httpx.AsyncClient(transport=httpx.MockTransport(handle))
        upstreams.append(upstream)
        monkeypatch.setattr(proxy, "_get_client", lambda *_: upstream)
        client = make_app({"mcp_auth_token": "secret", "tools": {"disabled": list(disabled)},
                           "mcp_server": {"command": "", "args": [], "port": 8123, "env": {}}})
        if odoo:
            client.app.state.tool_registry = tool_registry
        client.upstream_requests = received
        return client, wire

    yield make
    for upstream in upstreams:
        asyncio.run(upstream.aclose())


def decode(response, transport):
    assert response.status_code == 200, response.text
    if transport == "json":
        return response.json()
    assert b": ping\r\n\r\n" in response.content and b"id: event-1\r\n" in response.content
    return json.loads(next(line[5:] for line in response.text.splitlines() if line.startswith("data:")))


@pytest.mark.parametrize("transport", ["json", "sse-post", "sse-get"])
@pytest.mark.parametrize("disabled", [(), ("cancel_async_task",)])
def test_gateway_filters_hints_with_or_without_disabled_tools(gateway, transport, disabled):
    document = listing()
    before = copy.deepcopy(document)
    client, _ = gateway(document, transport, disabled=disabled)
    response = (client.get("/private_secret/sse") if transport == "sse-get" else
                client.post("/private_secret/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
    assert decode(response, transport) == expected(document, disabled)
    assert document == before


@pytest.mark.parametrize("transport", ["json", "sse-post", "sse-get"])
def test_other_product_without_hook_retains_identical_bytes(gateway, transport):
    client, wire = gateway(listing(), transport, odoo=False)
    response = (client.get("/private_secret/sse") if transport == "sse-get" else
                client.post("/private_secret/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
    assert response.status_code == 200 and response.content == wire


@pytest.mark.parametrize("transport", ["json", "sse-post"])
def test_non_listing_response_and_call_arguments_are_unchanged(gateway, transport):
    document = listing()  # Even a tools/call result with a top-level tools extension is not a listing.
    client, wire = gateway(document, transport)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
               "params": {"name": "submit_async_task", "arguments": {"operation": "index_knowledge"}}}
    response = client.post("/private_secret/mcp", json=request)
    assert response.status_code == 200 and response.content == wire
    assert [json.loads(body) for body in client.upstream_requests] == [request]


@pytest.mark.parametrize("transport", ["json", "sse-post"])
def test_mixed_batch_only_changes_the_tools_list_response(gateway, transport):
    listed = listing()
    called = copy.deepcopy(listed)
    called["id"] = 2
    client, _ = gateway([listed, called], transport)
    response = client.post("/private_secret/mcp", json=[
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "search_records", "arguments": {}}},
    ])
    assert decode(response, transport) == [expected(listed), called]
