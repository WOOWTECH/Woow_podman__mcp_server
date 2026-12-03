"""MCP reverse proxy — replaces the nginx auth proxy.

Routes ``/private_{token}/{path}`` requests to the MCP server on
localhost, validating the token against the config store.  Supports
streaming responses required by the MCP protocol (SSE, chunked).
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import os
import re
import time
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette._utils import get_route_path
from starlette.requests import ClientDisconnect

from . import gateway_pool, protocol_era, request_body, request_budget, session_reclaim, setup_status, tool_filter, operation_policy
from .mcp_access import AccessChanged, AccessLease, LeasedResponse, LeasedStreamingResponse
from .config import get_config_store
from .launch_policy import coerce_port
from .process import get_process_manager
from .profiles import DEFAULT_PROFILE, current_profile_id
from .request_limits import RequestLimitError

logger = logging.getLogger(__name__)

router = APIRouter(tags=["mcp-proxy"])

#: ``tools/call`` 從收到請求到「工具結果送完」的總期限（秒）。Cloudflare 對單一請求的原點回應上限是
#: 120 秒，超過就回一頁 HTML 的 524，工具也沒有任何伺服器端上限或提示（DATA-OMCP-007-3：
#: search_records 讀 14 個 JS asset 的 datas 要 125 秒）。在這之前先由 proxy 回 JSON-RPC 錯誤，
#: 用戶端拿到可讀的指引。``MCP_TOOL_CALL_TIMEOUT=0`` 關閉。
#:
#: 期限同時涵蓋回應標頭與回應本體：Streamable HTTP 子行程（mcp FastMCP 預設 ``json_response=False``，
#: odoo-mcp 也是）收到 ``tools/call`` 會**立刻**回 ``200 text/event-stream`` 標頭，工具結果之後才以
#: SSE 事件送達——只等標頭的期限永遠不會觸發。SSE 回應在期限到時改送一個 JSON-RPC 錯誤事件並結束串流
#: （``SseToolsFilter`` 只吐完整事件，所以錯誤事件不會插在半個事件中間）。
TOOL_CALL_TIMEOUT = float(os.environ.get("MCP_TOOL_CALL_TIMEOUT", "110"))
#: JSON-RPC 2.0 實作定義的伺服器錯誤區間（-32000 ~ -32099）。
TOOL_TIMEOUT_ERROR_CODE = -32001
#: 閘道自己產生的其他錯誤（同一區間；不用 -32002，那是 MCP 的 resource not found）：
#: 這個帳號送往子行程的連線或串流名額已滿（gateway_pool.py）。
GATEWAY_BUSY_ERROR_CODE = -32003
#: 子行程在處理這個請求途中斷線（當掉、被 kill）。
CHILD_INTERRUPTED_ERROR_CODE = -32004
#: 回應送到一半時 MCP token 被輪替或撤銷（mcp_access.LeasedStreamingResponse 補的結尾）。
ACCESS_CHANGED_ERROR_CODE = -32005
#: 名額已滿時請用戶端多久之後再試（秒，Retry-After）。
BUSY_RETRY_AFTER_SECONDS = 5
STREAM_LIMIT_RETRY_AFTER_SECONDS = 30
#: 子行程在處理這個請求途中斷線，而且它已經停止（當掉、被 kill、重啟、被擋下）。
CHILD_INTERRUPTED_MESSAGE = (
    "The MCP server process stopped while handling this request (it restarts automatically). The operation may "
    "or may not have completed; check before retrying. (MCP 子行程在處理這個請求時中斷（會自動重新啟動），"
    "這個操作可能已完成也可能沒有，請先確認再重試。)"
)
#: 連線中斷，但子行程仍在執行（連線被它或中間的什麼關掉）：不能說子行程停止了。
CHILD_CONNECTION_MESSAGE = (
    "The connection to the MCP server was interrupted while handling this request, but the MCP server process is "
    "still running. The operation may or may not have completed; check before retrying. (閘道與 MCP 子行程之間的"
    "連線在處理這個請求時中斷，但子行程仍在執行；這個操作可能已完成也可能沒有，請先確認再重試。)"
)
#: 連線中斷後，等管理程序確認子行程有沒有結束的最長時間：連線的斷開與 process 的收屍、pipe 的 EOF 只差幾毫秒，
#: 先看到哪個不一定。只有「連線斷了、子行程看起來還活著」時才會等滿這麼久。
CHILD_EXIT_GRACE_SECONDS = 0.25
ACCESS_CHANGED_MESSAGE = (
    "The MCP token was rotated or revoked while this request was running, so the gateway stopped the response. "
    "Reconnect with the current MCP URL. (處理這個請求時 MCP token 已被輪替或撤銷，閘道已停止這個回應；"
    "請用目前的 MCP 網址重新連線。)"
)
#: 用戶端在請求內容送完之前就斷線（上傳中斷），或在排隊等名額時就關掉連線時記下的狀態碼（nginx 的 499 Client Closed Request）。
#: 用戶端已經不在，沒有人收得到這個回應，uvicorn 對已斷線的連線也不記 access 行（沙盒與本機實測 0 行 499）；
#: 看得出來的只有閘道記的那一行 WARNING。
CLIENT_CLOSED_REQUEST = 499
INITIALIZE_READY_TIMEOUT = 10.0
INITIALIZE_READY_WAITERS = 32
# There is no authenticated loopback peer identity or per-generation address.
# Keep automatic session DELETE and initialize replay off until that boundary
# has a reviewed fence. This is not configurable by requests or environment.
_AUTOMATIC_RECLAIM_EXPERIMENTAL = False


class _ChildNotReady(Exception):
    """The captured managed child changed or did not become ready."""


class _ChildUnroutable(Exception):
    """No identity-verified managed generation owns the child port: nothing is forwarded (blocker 3).

    Answered exactly like an unreachable child (setup placeholder, 502 or 503), without connecting.
    """


def _same_generation(left, right) -> bool:
    return left[0] is right[0] and left[1] is right[1]


def _dispose_unclaimed_initialize(task):
    """Join a late transport without releasing its managed generation early."""
    if task.cancelled():
        return
    try:
        response = task.result()
    except BaseException:
        return
    async def close():
        try:
            await response.aclose()
        except Exception:
            pass
    asyncio.create_task(close())


async def _client_disconnect(request):
    while (await request.receive()).get('type') != 'http.disconnect':
        pass


def _check_initialize_generation(pm, generation):
    proc, changed = generation
    current_proc, current_changed = pm.initialize_generation()
    if (changed.is_set() or proc is None or proc.returncode is not None
            or current_proc is not proc or current_changed is not changed):
        raise _ChildNotReady


async def _generation_send(pm, generation, lease, send):
    """Fence each side-effecting initialize/reclaim I/O against managed replacement."""
    if not pm.begin_initialize_dispatch(generation):
        raise _ChildNotReady
    try:
        lease.check()
        response = await send()
        try:
            _check_initialize_generation(pm, generation)
        except _ChildNotReady:
            await response.aclose()
            raise
        return response
    except asyncio.CancelledError:
        _check_initialize_generation(pm, generation)
        raise
    finally:
        pm.end_initialize_dispatch()


async def _bounded_initialize_send(lease, send, timeout, request, hints=None):
    operation = asyncio.create_task(lease.run(send()))
    disconnect = asyncio.create_task(_client_disconnect(request))
    try:
        done, _ = await asyncio.wait((operation, disconnect), timeout=max(0.0, timeout),
                                     return_when=asyncio.FIRST_COMPLETED)
        if disconnect in done:
            raise ClientDisconnect
        if operation not in done:
            if hints is not None and hints.queued and hints.limits is not None:
                # 期限到時請求還排在名額後面（沒有送出）：這是「名額用滿」，不是「子行程還沒好」——與一般名額滿相同的
                # 回答與 WARNING（以前這裡一律回 503 not ready，而且沒有任何 log）。
                raise gateway_pool.report_wait_expired(hints.limits, hints.waited())
            raise _ChildNotReady
        return operation.result()
    except BaseException:
        if not operation.done():
            operation.cancel()
        operation.add_done_callback(_dispose_unclaimed_initialize)
        raise
    finally:
        disconnect.cancel()
        await asyncio.gather(disconnect, return_exceptions=True)


async def _bounded_setup_fields(store, lease, deadline):
    """Read-only setup lookup; at most one abandoned lookup per store.

    A cancellation-resistant lookup must not extend an initialize deadline or
    allow an unbounded number of background lookups. None means unknown.
    """
    _require_lease(lease)
    prior = getattr(store, "_initialize_setup_lookup", None)
    if prior is not None and not prior.done():
        return None
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        return None
    operation = asyncio.create_task(setup_status.missing_fields(store))
    store._initialize_setup_lookup = operation
    def finished(task):
        if getattr(store, "_initialize_setup_lookup", None) is task:
            store._initialize_setup_lookup = None
        if not task.cancelled():
            task.exception()
    operation.add_done_callback(finished)
    revoked = asyncio.create_task(lease.changed.wait())
    try:
        done, _ = await asyncio.wait((operation, revoked), timeout=remaining,
                                     return_when=asyncio.FIRST_COMPLETED)
        _require_lease(lease)
        if operation not in done:
            return None
        return operation.result()
    finally:
        revoked.cancel()
        if not operation.done():
            operation.cancel()


async def _wait_for_initialize_ready(pm, lease, request, deadline):
    """Wait for an existing probe, without owning or cancelling that probe."""
    capture = getattr(pm, 'initialize_generation', None)
    task = getattr(pm, '_configuration_task', None)
    if not capture:
        return None
    if getattr(pm, 'is_running', False) and capture()[1].is_set():
        raise _ChildNotReady
    if not getattr(pm, '_verifying_configuration', False) or task is None:
        if (getattr(pm, 'is_running', False) and getattr(pm, '_attempted_revision', None) is not None
                and getattr(pm, '_applied_revision', None) != pm._attempted_revision):
            raise _ChildNotReady
        return None
    generation = capture()
    proc, changed = generation
    revision = pm._attempted_revision
    if proc is None or proc.returncode is not None or changed.is_set() or revision is None:
        raise _ChildNotReady
    if pm._initialize_waiters >= INITIALIZE_READY_WAITERS:
        raise _ChildNotReady
    pm._initialize_waiters += 1

    async def wait():
        shared = asyncio.shield(task)
        invalidated = asyncio.create_task(changed.wait())
        disconnect = asyncio.create_task(_client_disconnect(request))
        try:
            remaining = max(0.0, deadline - asyncio.get_running_loop().time())
            done, _ = await asyncio.wait((shared, invalidated, disconnect), timeout=remaining,
                                         return_when=asyncio.FIRST_COMPLETED)
            if disconnect in done:
                raise ClientDisconnect
            if not done or invalidated in done or shared.cancelled():
                raise _ChildNotReady
            try:
                await shared
            except Exception:
                raise _ChildNotReady from None
            lease.check()
            current_proc, current_event = pm.initialize_generation()
            if (changed.is_set() or current_proc is not proc or current_event is not changed or proc.returncode is not None
                    or pm._attempted_revision != revision or pm._applied_revision != revision):
                raise _ChildNotReady
            return generation
        finally:
            shared.cancel()
            invalidated.cancel()
            disconnect.cancel()
            await asyncio.gather(shared, invalidated, disconnect, return_exceptions=True)

    try:
        return await lease.run(wait())
    finally:
        pm._initialize_waiters -= 1


async def _wait_for_forwardable(pm, routable, port, lease, request, deadline):
    """A just-spawned generation whose OS identity check is still running: wait for it (bounded).

    Before blocker 3 such a request was forwarded as soon as anything listened on the port. Now it is
    forwarded only after the manager verified the listener; waiting here keeps a request that arrives right
    after a (re)start from failing with 502 a few milliseconds before the check passes. Returns when the
    generation is forwardable or there is nothing to wait for (stopped, changed, check finished, deadline);
    the send itself checks again.
    """
    proc, changed = pm.initialize_generation()
    if (routable(port) is not None or proc is None or proc.returncode is not None or changed.is_set()
            or not getattr(pm, '_verifying_configuration', False)):
        return

    async def verified():
        while (routable(port) is None and pm._verifying_configuration and pm._process is proc
               and proc.returncode is None and not changed.is_set()):
            await asyncio.sleep(0.02)

    waiter = asyncio.create_task(lease.run(verified()))
    disconnect = asyncio.create_task(_client_disconnect(request))
    try:
        remaining = max(0.0, deadline - asyncio.get_running_loop().time())
        done, _ = await asyncio.wait((waiter, disconnect), timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
        if disconnect in done:
            raise ClientDisconnect
        if waiter in done:
            waiter.result()  # AccessChanged when the token changed meanwhile
    finally:
        waiter.cancel()
        disconnect.cancel()
        await asyncio.gather(waiter, disconnect, return_exceptions=True)


def _tool_timeout_errors(rpc) -> list[dict]:
    msgs = [m for m in tool_filter.messages(rpc) if m.get("method") == "tools/call"]
    text = (
        f"Tool call exceeded {int(TOOL_CALL_TIMEOUT)} seconds and was stopped by the gateway "
        "(Cloudflare drops requests after 120 s). Retry with a smaller limit, fewer fields "
        "(avoid binary fields such as 'datas'), or a narrower filter. "
        f"(工具呼叫超過 {int(TOOL_CALL_TIMEOUT)} 秒，已由閘道中止；請縮小 limit、減少欄位"
        "（避免 datas 等二進位欄位）或收窄條件後重試。)"
    )
    return [
        {"jsonrpc": "2.0", "id": m.get("id"), "error": {"code": TOOL_TIMEOUT_ERROR_CODE, "message": text}}
        for m in msgs
    ]


def _tool_timeout_response(rpc) -> JSONResponse:
    errors = _tool_timeout_errors(rpc)
    return JSONResponse(errors if isinstance(rpc, list) else errors[0])


def _tool_timeout_sse(rpc) -> bytes:
    """期限到時插進 SSE 串流的錯誤事件（每個 tools/call 一個 JSON-RPC 回應）。"""
    return b"".join(
        b"event: message\ndata: " + json.dumps(err, ensure_ascii=False).encode() + b"\n\n"
        for err in _tool_timeout_errors(rpc)
    )


def _request_ids(rpc) -> list:
    """要回覆的請求的 id（通知與回應不必回）。只看 POST 的 JSON-RPC 內容；GET／DELETE 傳 None。"""
    return [m["id"] for m in tool_filter.messages(rpc)
            if isinstance(m.get("method"), str) and m.get("id") is not None]


def _carries_no_request(method: str, rpc) -> bool:
    """POST 的內容裡沒有任何 JSON-RPC 請求，全部是通知（有 method、沒有 id）或用戶端對伺服器請求的回應（有 id、有
    result／error、沒有 method）：子行程只會回 202，沒有東西要回覆。這種 POST 用保留名額（gateway_pool.GatewayHints）。

    看不懂的內容（不是 JSON、不是物件、空 batch、兩者都不是的訊息）不算：照一般請求處理。"""
    if method != "POST" or rpc is None or _request_ids(rpc):
        return False
    items = rpc if isinstance(rpc, list) else [rpc]
    if not items:
        return False
    for message in items:
        if not isinstance(message, dict):
            return False
        if "method" in message:
            if not isinstance(message["method"], str):
                return False
        elif "id" not in message or not ("result" in message or "error" in message):
            return False
    return True


def _rpc_error(rpc_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}}


def _rpc_errors(rpc, ids, code: int, message: str):
    """每個 id 一則 JSON-RPC 錯誤：batch 回 list、單一請求回 dict。"""
    errors = [_rpc_error(rpc_id, code, message) for rpc_id in ids]
    return errors if isinstance(rpc, list) else errors[0]


def _gateway_error(rpc, *, status: int, code: int, message: str, retry_after: int | None = None,
                   ok_with_ids: bool = False) -> JSONResponse:
    """閘道自己回答的錯誤（請求沒有拿到子行程的回應）：帶得出請求 id 就逐一帶上，否則 id 為 null。

    ``ok_with_ids``：請求本身沒問題、session 也還在（例如名額已滿）時，有 id 就回 HTTP 200＋JSON-RPC 錯誤——與
    request_body.py 相同的理由：MCP Python SDK 1.x client 遇到非 2xx 會讓整個 session 拋例外，這樣只有這次呼叫失敗。
    只用在 Streamable HTTP：legacy SSE 的 ``/messages/`` 回應走 GET 串流，POST 只看狀態碼（與 request_body 相同）。
    """
    ids = _request_ids(rpc)
    if ids:
        payload = _rpc_errors(rpc, ids, code, message)
        if ok_with_ids:
            status = 200
    else:
        payload = _rpc_error(None, code, message)
    headers = {"Cache-Control": "no-store"}
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return JSONResponse(payload, status_code=status, headers=headers)


def _busy_message(exc: httpx.PoolTimeout) -> str:
    """名額用滿的回應文字（``exc`` 是 transport 的 :class:`gateway_pool.GatewayBusy`，或 httpx 自己的共用池逾時）。

    連線數寫「逾時或排隊已滿的那一組名額」自己的：一般名額是連線上限（預設 64），通知保留名額是保留數（8，見
    :data:`gateway_pool.NOTIFICATION_RESERVE`）；以前保留名額逾時也寫連線上限（獨立審查 N8）。"""
    limits = getattr(exc, "limits", None)
    if limits is None:  # httpx 自己的共用池（保險用的上限）也滿了
        return ("All gateway connections to the MCP server are in use, so this request was not sent. Retry shortly. "
                "(閘道送往 MCP 子行程的連線都在使用中，這個請求沒有送出，請稍後再試。)")
    connections = getattr(exc, "connections", limits.max_connections)
    if getattr(exc, "reserved", False):
        english, chinese = "gateway connections reserved for notifications", "保留給通知、送往 MCP 子行程的"
    else:
        english, chinese = "gateway connections", "送往 MCP 子行程的"
    if isinstance(exc, gateway_pool.GatewayQueueFull):
        return (f"{limits.max_queue} requests of this MCP URL are already waiting for one of its "
                f"{connections} {english}, so this request was not queued or sent. Retry shortly. "
                f"(這個 MCP 網址已經有 {limits.max_queue} 個請求在排隊等 {connections} 條{chinese}"
                "連線，這個請求沒有排隊也沒有送出，請稍後再試。)")
    waited = getattr(exc, "waited", None) or limits.pool_timeout
    return (f"All {connections} {english} of this MCP URL are in use; waited "
            f"{waited:g} s without a free one, so this request was not sent. Retry shortly. "
            f"(這個 MCP 網址{chinese} {connections} 條連線都在使用中，等了 {waited:g} 秒"
            "仍沒有空出來，這個請求沒有送出，請稍後再試。)")


def _stream_limit_message(limits: gateway_pool.GatewayLimits) -> str:
    return (f"This MCP URL already has {limits.max_streams} open event streams (GET), the per-profile limit. Close "
            "MCP clients that are no longer used, or retry later; requests (POST) still work. "
            f"(這個 MCP 網址已經開著 {limits.max_streams} 條事件串流（GET），是每個帳號的上限；請關閉不再使用的 MCP "
            "用戶端或稍後再試，一般請求（POST）不受影響。)")


_SSE_EVENT_BOUNDARY = re.compile(rb"\r\n\r\n|\n\n|\r\r")
#: 判斷 SSE 事件是不是某個請求的回應時，最多整段解析這麼大的事件；更大的只看開頭與結尾（MCP Python SDK 與 TS SDK
#: 序列化的欄位順序），看不出來就當成還沒回應（寧可多送一則同 id 的錯誤，也不要讓用戶端一直等）。
_RESPONSE_PARSE_LIMIT = 64 * 1024
_ID = rb'(-?\d+|"(?:[^"\\]|\\.)*")'
_HEAD_WITH_ID = re.compile(rb'\s*\{\s*"jsonrpc"\s*:\s*"2\.0"\s*,\s*"id"\s*:\s*' + _ID + rb'\s*,\s*"(?:result|error)"\s*:')
_HEAD_RESULT = re.compile(rb'\s*\{\s*"(?:result|error)"\s*:')
_TAIL_ID = re.compile(rb'"id"\s*:\s*' + _ID + rb'\s*\}\s*\Z')


def _id_key(rpc_id) -> str:
    return json.dumps(rpc_id)


def _answered_ids(chunk: bytes) -> list[str]:
    """這段 SSE（完整事件）裡回應了哪些請求 id（:func:`_id_key` 形式）。"""
    keys = []
    for event in _SSE_EVENT_BOUNDARY.split(chunk):
        data = b"\n".join(line[5:].lstrip(b" ") for line in event.splitlines() if line.startswith(b"data:"))
        if not data:
            continue
        if len(data) <= _RESPONSE_PARSE_LIMIT:
            for message in tool_filter.messages(tool_filter.parse_jsonrpc(data)):
                if "id" in message and "method" not in message and ("result" in message or "error" in message):
                    keys.append(_id_key(message["id"]))
            continue
        match = _HEAD_WITH_ID.match(data, 0, 512)
        if match is None and _HEAD_RESULT.match(data, 0, 64):
            tail = data[-512:]
            position = tail.rfind(b'"id"')
            match = _TAIL_ID.match(tail, position) if position >= 0 else None
        if match is not None:
            try:
                keys.append(_id_key(json.loads(match.group(1))))
            except ValueError:
                pass
    return keys


async def _child_stopped(pm, generation) -> bool:
    """轉發途中連線斷了：這個請求送去的子行程是不是已經停止（結束、重啟換了世代、被擋下）。

    ``generation`` 是轉發當下通過身分檢查的 ``(process, 世代事件)``（沒有就取管理程序現在的）。連線的斷開與管理程序看到
    process 結束只差幾毫秒、先後不一定，所以現在看不出停止時，最多再等 :data:`CHILD_EXIT_GRACE_SECONDS` 看世代有沒有失效。
    沒有世代資訊可比的舊介面替身，維持原本的說法（停止）。用輪詢而不是等世代事件：事件綁在第一次等它的事件迴圈上。
    """
    capture = getattr(pm, "initialize_generation", None)
    if generation is None and capture is not None:
        generation = capture()
    if generation is None:
        return True
    proc, changed = generation

    def stopped() -> bool:
        return (proc is None or proc.returncode is not None or changed.is_set()
                or (capture is not None and capture()[0] is not proc))

    loop = asyncio.get_running_loop()
    deadline = loop.time() + CHILD_EXIT_GRACE_SECONDS
    while not stopped():
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(0.02)
    return True


class _Interruption:
    """轉發中的回應被中途切斷（子行程斷線、token 換掉）時，閘道補給用戶端的結尾。

    只記「已經交給下游」的內容：``stream_body`` 在 ``yield`` 之後（下游送完、要下一段時）才呼叫 :meth:`delivered`。
    SSE：每個還沒看到回應的請求補一則 JSON-RPC 錯誤事件（用戶端不必等到自己的逾時）；JSON：本體一個位元組都還沒送時
    回 JSON-RPC 錯誤本體，送了一部分就只能結束（不能在半個 JSON 後面接東西）。GET 串流沒有請求 id，不補任何東西。
    """

    def __init__(self, rpc, *, sse: bool) -> None:
        self._batch = isinstance(rpc, list)
        self._sse = sse
        self._pending = {_id_key(rpc_id): rpc_id for rpc_id in _request_ids(rpc)}
        self._bytes = 0

    def delivered(self, chunk: bytes) -> None:
        self._bytes += len(chunk)
        if self._sse and self._pending:
            for key in _answered_ids(chunk):
                self._pending.pop(key, None)

    def tail(self, code: int, message: str) -> bytes:
        pending = list(self._pending.values())
        if self._sse:
            return b"".join(b"event: message\ndata: " + json.dumps(_rpc_error(rpc_id, code, message),
                                                                    ensure_ascii=False).encode() + b"\n\n"
                            for rpc_id in pending)
        if self._bytes == 0 and pending:
            errors = [_rpc_error(rpc_id, code, message) for rpc_id in pending]
            return json.dumps(errors if self._batch else errors[0], ensure_ascii=False).encode()
        return b""


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    mapped = getattr(address, "ipv4_mapped", None)
    return address.is_loopback or (mapped is not None and mapped.is_loopback)


#: WHATWG URL（瀏覽器、fetch）把 ``%2e``（不分大小寫）也當成 ``.``：``%2e``、``.%2e``、``%2e.``、``%2e%2e`` 都是點段；
#: RFC 3986 的解析器只認字面的。兩邊看法不同的寫法都先消掉，輸出裡才不會留下只有一邊看得出來的點段。
_DOT_SEGMENTS = frozenset({".", "%2e"})
_DOUBLE_DOT_SEGMENTS = frozenset({"..", ".%2e", "%2e.", "%2e%2e"})


def _remove_dot_segments(path: str) -> str:
    """RFC 3986 §5.2.4：去掉 ``.``／``..``（含 ``%2e`` 的寫法，見 :data:`_DOT_SEGMENTS`），停在根目錄（不會爬出子行程的根）。"""
    output: list[str] = []
    segments = path.split("/")[1:]
    for index, segment in enumerate(segments):
        last = index == len(segments) - 1
        lowered = segment.lower() if len(segment) <= 6 else segment
        if lowered in _DOT_SEGMENTS:
            if last:
                output.append("")
        elif lowered in _DOUBLE_DOT_SEGMENTS:
            if output:
                output.pop()
            if last:
                output.append("")
        else:
            output.append(segment)
    return "/" + "/".join(output)


def _relative_reference(base_path: str, target_path: str) -> str:
    """同一個路徑空間裡，從 ``base_path``（用戶端現在的位置）到 ``target_path`` 的相對參照。"""
    base_dirs = base_path.split("/")[1:-1]
    target = target_path.split("/")[1:]
    target_dirs, last = target[:-1], target[-1]
    common = 0
    while common < len(base_dirs) and common < len(target_dirs) and base_dirs[common] == target_dirs[common]:
        common += 1
    reference = "/".join([".."] * (len(base_dirs) - common) + target_dirs[common:] + [last])
    if not reference or reference.startswith("/") or ":" in reference.split("/", 1)[0]:
        reference = "./" + reference
    return reference


def _external_location(location: str, client_path: str, child_path: str, prefix: str) -> str:
    """子行程回的 ``Location`` 指向它自己（``http://127.0.0.1:<port>/…`` 或 ``/…``）時，改寫成相對參照（P3-c）。

    ``/private_<token>`` 底下的位置完全對應子行程的根路徑：子行程的 ``/a/b`` ＝用戶端的 ``<prefix>/a/b``。所以先在子行程
    的路徑空間算出目標（消掉 ``.``／``..``，爬不出根），接上 *prefix*（``/private_<token>``），再算出**從用戶端實際送出
    的路徑 *client_path*（不是轉給子行程的路徑）**出發的相對參照。有尾端路徑時 ``private_<token>`` 一定是共同的前綴，
    所以回應裡既沒有內部位址，也沒有 token；裸網址 ``/private_<token>``（沒有斜線）時，用戶端站在 token 那一段「檔案」上，
    要留在前綴內就一定得寫出那一段——這是唯一會帶 token 的情況（只回給送出這個 token 的同一個用戶端）。以前拿轉給子行程的
    路徑當基準，裸網址的 ``Location: mcp`` 會被用戶端解析成 ``/mcp``，跳出前綴；``/mcp/`` 轉成 ``/mcp`` 也有一樣的落差。

    指向其他主機的網址原樣保留。本來就是相對路徑的參照：用戶端站的目錄與子行程相同（``client_path == prefix + child_path``）
    時原樣保留（解析結果相同）；不同（裸網址、``/mcp/`` 轉成 ``/mcp``）時先照子行程的位置解析再改寫。

    改寫的輸出對 RFC 3986 與 WHATWG 兩種用戶端都不會離開 *prefix*：路徑裡的反斜線編成 ``%5C``、``%2e`` 的點段與字面的點段
    一樣先消掉（見 :func:`_remove_dot_segments`）。
    """
    try:
        parts = urlsplit(location)
    except ValueError:
        return location
    if parts.scheme or parts.netloc:
        if parts.scheme.lower() not in ("http", "https", "") or not _is_loopback(parts.hostname):
            return location
        target = parts.path or "/"
    elif parts.path.startswith("/"):
        target = parts.path
    elif not parts.path or client_path == prefix + child_path:
        return location  # 只有 query／fragment，或用戶端的目錄與子行程相同：解析結果一樣，原樣保留
    else:
        target = child_path.rsplit("/", 1)[0] + "/" + parts.path
    reference = _relative_reference(client_path, prefix + _remove_dot_segments(target))
    # WHATWG 用戶端把路徑裡的 ``\`` 當成 ``/``：``\\evil.example/x`` 會被解析成 ``//evil.example/x``（換主機）、
    # ``a\..\..\x`` 會爬出前綴。一律編成 ``%5C``（獨立審查 N7）；寫實的 Location 沒有反斜線，輸出不變。query 與 fragment 不動。
    reference = reference.replace("\\", "%5C")
    if parts.query:
        reference += "?" + parts.query
    if parts.fragment:
        reference += "#" + parts.fragment
    return reference


# Shared client with long timeout for MCP streaming calls
_client: httpx.AsyncClient | None = None


class _PolicyRefused(Exception):
    """A fresh product policy refused the call before upstream I/O began."""
    def __init__(self, errors, batch):
        self.payload = errors if batch else errors[0]


def _get_client(timeout: float = 86400) -> httpx.AsyncClient:
    """所有帳號共用的 client：一個連線池，但每個帳號有自己的連線／串流名額、等名額有上限（gateway_pool.py，QA-1）。"""
    global _client  # noqa: PLW0603
    if _client is None:
        _client = gateway_pool.new_client(timeout)
    return _client


_budget: request_budget.RequestBudget | None = None


def init_budget() -> request_budget.RequestBudget:
    """建立全帳號共用的請求內容位元組預算（request_budget.py）。

    ``create_app`` 在啟動時呼叫（LaunchPolicy 已設好）：環境變數與帳號數、子行程記憶體在這時讀，不合法的環境變數的 WARNING
    也在啟動時出現（容器 stdout 與 Logs 頁），不是等到第一個請求（第二輪 P2-C）。"""
    global _budget  # noqa: PLW0603
    _budget = request_budget.RequestBudget()
    return _budget


def _get_budget() -> request_budget.RequestBudget:
    """目前的預算；``create_app`` 之外（測試、自行組裝）第一次用到才建。"""
    return _budget if _budget is not None else init_budget()


def _parse_unlimited(request: Request, body: bytes, guard, *, legacy_sse: bool):
    """沒有自己宣告 ``McpRequestLimits`` 的產品（n8n、Headscale 以外）解析 JSON-RPC。

    解析前先過結構守門（``create_app`` 設的 ``app.state.mcp_structure_limits``：容器深度與元素個數）：位元組預算只算 body 的
    位元組，16 MiB 的 ``[[],[],…]`` 解析後會多出數百 MiB；守門只掃描、不建立物件。超過就拒收（不轉發、不含內容），
    其餘行為與原本的 ``tool_filter.parse_jsonrpc`` 完全相同（不是 JSON 就是 None，照樣轉給子行程）。"""
    if request.method != "POST":
        return None
    if guard is not None and body:
        reason = guard.structure_reason(body)
        if reason is not None:
            raise request_body.too_complex(body, reason, legacy_sse=legacy_sse)
    return tool_filter.parse_jsonrpc(body)


_ID_WINDOW = 4096


def _declared_length(request: Request) -> int | None:
    """``Content-Length``（不合法或沒有就是 None，改成邊讀邊計）。"""
    try:
        value = int(request.headers.get("content-length", ""))
    except ValueError:
        return None
    return value if value >= 0 else None


def _count_stream(request: Request, reservation: request_budget.Reservation, cap: int) -> None:
    """沒有 ``Content-Length``（chunked）的請求：每讀一段就向預算登記，超過就停止讀取（拋 :class:`BudgetExceeded`）。

    只換這個請求自己的 ``stream``，讀取內容的函式（``read_body``）不必知道預算的存在。"""
    original = request.stream

    async def stream():
        total = 0
        head = b""
        async for chunk in original():
            total += len(chunk)
            if len(head) < _ID_WINDOW:
                head += chunk[:_ID_WINDOW - len(head)]
            try:
                reservation.grow(total, cap=cap)
            except request_budget.BudgetExceeded as exc:
                exc.head = head
                raise
            yield chunk

    request.stream = stream  # type: ignore[method-assign]


def _watch_idle(request: Request, seconds: float, total_seconds: float | None = None) -> None:
    """已登記預算的請求讀取內容時，連續 *seconds* 秒沒有新位元組、或整個上傳超過 *total_seconds* 秒，就拋 :class:`BodyIdleTimeout`
    （由 ``mcp_proxy`` 歸還預算並回覆）。

    只換這個請求自己的 ``stream``。閒置逾時是「兩段內容之間」的空檔；整體期限（第二輪審查 F5）擋住「每隔不到閒置上限就送 1 位元組」
    的涓流：沒有它，一個登記 16 MiB 的涓流連線可以永遠占著全域預算，讓其他帳號超過約 7 MiB 的請求持續被拒。正常上傳（15 MiB 在
    預設 300 秒內，約 400 kbps 以上）不受影響。"""
    original = request.stream

    async def stream():
        chunks = original().__aiter__()
        deadline = None if total_seconds is None else time.monotonic() + total_seconds
        try:
            while True:
                wait, by_total = seconds, False
                if deadline is not None:
                    remaining = max(0.0, deadline - time.monotonic())
                    wait, by_total = (remaining, True) if remaining < seconds else (seconds, False)
                try:
                    chunk = await asyncio.wait_for(chunks.__anext__(), wait)
                except StopAsyncIteration:
                    return
                except asyncio.TimeoutError:
                    raise request_budget.BodyIdleTimeout(total_seconds if by_total else seconds, total=by_total) from None
                yield chunk
        finally:
            aclose = getattr(chunks, "aclose", None)
            if aclose is not None:
                await aclose()

    request.stream = stream  # type: ignore[method-assign]


def _idle_timeout_response(exc: request_budget.BodyIdleTimeout, *, rpc=None) -> JSONResponse:
    if exc.total:
        message = (f"The request body was not fully received within {exc.seconds:g} seconds, so this request was dropped and its "
                   "share of the request body budget was released. Retry on a faster connection or send smaller requests. "
                   f"(請求內容在 {exc.seconds:g} 秒內沒有收完，這個請求已放棄，佔用的請求內容預算已歸還，請在較快的連線重試或改送較小的請求。)")
    else:
        message = (f"No request body data arrived for {exc.seconds:g} seconds, so this request was dropped and its share of the "
                   "request body budget was released. Retry. "
                   f"(請求內容連續 {exc.seconds:g} 秒沒有收到任何資料，這個請求已放棄，佔用的請求內容預算已歸還，請重試。)")
    response = _gateway_error(rpc, status=408, code=GATEWAY_BUSY_ERROR_CODE, message=message, retry_after=BUSY_RETRY_AFTER_SECONDS)
    response.headers["Connection"] = "close"
    return response


def _budget_message(exc: request_budget.BudgetExceeded) -> str:
    mib = f"{exc.limit / (1024 * 1024):g}"
    if exc.scope == "profile":
        english, chinese = "this MCP URL", "這個 MCP 網址"
    else:
        english, chinese = "this MCP server (all of its URLs together)", "這台 MCP 伺服器（所有網址合計）"
    return (f"{english} is already holding {mib} MiB of request bodies, the limit, so this request was not read or sent. "
            f"Retry shortly, or send smaller requests. ({chinese}目前處理中的請求內容已達上限 {mib} MiB，"
            "這個請求沒有讀取也沒有送出，請稍後再試，或改送較小的請求。)")


async def _refuse_over_budget(request: Request, exc: request_budget.BudgetExceeded, *, declared: int | None,
                              legacy_sse: bool, profile_id: str) -> Response:
    """預算放不下這個請求：與「佇列已滿」一致的忙碌回應（POST 帶得出 id 就 200＋-32003＋id＋Retry-After，否則 503＋Retry-After）。

    宣告大小（``Content-Length``）的請求在讀取之前就拒絕，但先把內容讀掉丟棄（不保留，只留頭尾找 id；最多一個單筆上限，
    見 request_body.read_body 同樣的理由：先回應並關連線，送完才讀回應的用戶端會看到連線重設）。chunked 的請求已經停止讀取。"""
    head, tail = exc.head, b""
    if declared is not None:
        try:
            async for chunk in request.stream():
                if len(head) < _ID_WINDOW:
                    head += chunk[:_ID_WINDOW - len(head)]
                tail = (tail + chunk[-_ID_WINDOW:])[-_ID_WINDOW:]
        except ClientDisconnect:
            return Response(status_code=CLIENT_CLOSED_REQUEST)
        except request_budget.BodyIdleTimeout:
            pass  # 拒絕的請求內容送到一半停了：不再等，照樣回拒絕
    ident = request_body._request_id(head, tail) if request.method == "POST" else None
    rpc = None if ident is None else {"jsonrpc": "2.0", "id": ident, "method": "unread"}
    gateway_pool._report(profile_id, "bytes",
                         "請求內容位元組預算已用完（%s 上限 %d 位元組），新的大請求不讀取、直接拒絕（%s、%s）",
                         "每帳號" if exc.scope == "profile" else "全域", exc.limit,
                         request_budget.PER_PROFILE_ENV, request_budget.TOTAL_ENV)
    return _gateway_error(rpc, status=503, code=GATEWAY_BUSY_ERROR_CODE, message=_budget_message(exc),
                          retry_after=BUSY_RETRY_AFTER_SECONDS, ok_with_ids=not legacy_sse)


async def _read_stream_disabled(store):
    disabled, _ = operation_policy.read_policy(await store.get("tools", {}))
    return disabled


def _require_lease(lease) -> None:
    """閘道自己回答之前再確認一次 token 沒有在這段期間被輪替或撤銷。"""
    try:
        lease.check()
    except AccessChanged:
        raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")


def _is_initialize(request: Request, rpc) -> bool:
    """單一的 initialize 請求（上游 isInitializeRequest 也只認單一訊息，不認 batch）。"""
    return request.method == "POST" and isinstance(rpc, dict) and rpc.get("method") == "initialize"


def _observe_session(sessions, request: Request, rpc, session_id, generation, upstream_resp) -> None:
    """依上游回應更新 session 紀錄：initialize 成功開始記錄；DELETE 成功或上游回 404 就移除。"""
    status = upstream_resp.status_code
    if _is_initialize(request, rpc) and 200 <= status < 300:
        sessions.created(upstream_resp.headers.get("mcp-session-id"), generation)
    elif session_id and (status == 404 or (request.method == "DELETE" and 200 <= status < 300)):
        sessions.forget(session_id)


async def _buffered(upstream_resp, lease) -> tuple[httpx.Response, bytes]:
    """把上游回應整個讀完（429 這種小回應），回傳可以照原樣交給用戶端的複本與內容。"""
    try:
        raw = await lease.run(upstream_resp.aread())
    finally:
        await upstream_resp.aclose()
    replay = httpx.Response(
        upstream_resp.status_code,
        headers=[(key, value) for key, value in upstream_resp.headers.multi_items()
                 if key.lower() not in ("content-encoding", "content-length", "transfer-encoding")],
        content=raw,
    )
    return replay, raw


async def _reclaim_and_retry(upstream_resp, send_upstream, *, lease, store, sessions, generation, client, pm,
                             upstream_url, forward_headers):
    """上游對 initialize 回 429：是「session 名額已滿」就回收最久沒活動的閒置 session，再重試。

    呼叫前 token 已驗證（只有通過 MCP token 驗證的請求才會走到這裡）。回傳要交給用戶端的上游回應：重試的結果，
    或（不是名額已滿／沒有可回收的 session／額度用完）最後一個 429 的內容。重試又拿到「名額已滿」＝剛釋放的名額
    被沒有經過回收鎖的 initialize 先用掉了：用同一份 DELETE 額度再回收下一個。見 session_reclaim.py。
    """
    replay, raw = await _buffered(upstream_resp, lease)
    if not sessions.is_session_limit(upstream_resp.status_code, raw):
        return replay
    lifetime = sessions.lifetime(await store.get("connection", {}))
    delete_url = upstream_url.split("?", 1)[0]
    delete_headers = {"host": forward_headers["host"], "accept": "application/json, text/event-stream"}
    if forward_headers.get("authorization"):
        delete_headers["authorization"] = forward_headers["authorization"]

    async def delete(session_id: str) -> int:
        delete_request = client.build_request(
            "DELETE", delete_url, headers={**delete_headers, "mcp-session-id": session_id},
            timeout=session_reclaim.DELETE_TIMEOUT_SECONDS,
        )
        response = await lease.run(_generation_send(pm, generation, lease, lambda: client.send(delete_request)))
        await response.aclose()
        return response.status_code

    async with sessions.serialized():
        budget = sessions.budget()
        while True:
            lease.check()
            _check_initialize_generation(pm, generation)
            reclaimed = await sessions.reclaim(delete, generation, lifetime, budget=budget)
            _check_initialize_generation(pm, generation)
            if not reclaimed:
                return replay
            lease.check()
            retried = await lease.run(send_upstream())
            if retried.status_code != 429:
                return retried
            replay, raw = await _buffered(retried, lease)
            if not sessions.is_session_limit(retried.status_code, raw):
                return replay
            logger.info("%s session 名額在回收與重試之間被別的 initialize 用掉了，再回收下一個", sessions.label)


@router.api_route(
    "/private_{token}/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
    include_in_schema=False,
)
async def mcp_proxy(token: str, path: str, request: Request) -> StreamingResponse:
    """Validate the URL-path token and reverse-proxy to the MCP server.

    請求內容的位元組預算（request_budget.py）在這裡開、在這裡結：任何路徑（回應、拒絕、例外、取消）離開時都 ``finish``；
    已經送往子行程的請求，預算再等到子行程的回應結束（transport detach）才真正歸還。"""
    reservation = _get_budget().open(current_profile_id() or DEFAULT_PROFILE)
    try:
        return await _mcp_proxy(token, path, request, reservation)
    finally:
        reservation.finish()


async def _mcp_proxy(token: str, path: str, request: Request, reservation: request_budget.Reservation) -> StreamingResponse:
    store = get_config_store()
    try:
        lease = await AccessLease.acquire(store, token)
    except AccessChanged:
        raise HTTPException(status_code=403, detail="Invalid or revoked MCP auth token")

    # Build upstream URL
    mcp_cfg = await store.get("mcp_server", {})
    mcp_port = mcp_cfg.get("port", 8000)
    # P3-c：結尾多一個斜線（/private_<token>/mcp/）也是 Streamable HTTP 端點，與下面判斷 streamable／initialize 的寫法一致。
    # 以前原樣轉給子行程，Starlette 回 307 轉到 http://127.0.0.1:<子行程 port>/mcp：露出內部位址，用戶端也連不上。
    upstream_path = "mcp" if path.strip("/") == "mcp" else path
    upstream_url = f"http://127.0.0.1:{mcp_port}/{upstream_path}"

    # Forward query string
    if request.url.query:
        upstream_url += f"?{request.url.query}"

    # Build headers — forward most, drop hop-by-hop + DNS-rebinding-sensitive。
    # FastMCP 子行程的 TransportSecurityMiddleware（DNS-rebinding 保護）同時驗 Host 與
    # Origin。本 proxy 是受信任的 in-container loopback client：
    #   - Host：改寫成 127.0.0.1:{mcp_port}（見下；pattern 需帶 port，裸 "localhost" 回 421）。
    #   - Origin：外部瀏覽器型 MCP client 會送 https://<host>（非 loopback）→ 子行程回 403
    #     Invalid Origin header（與 Host 的 421 分開）。loopback 子行程不該以瀏覽器 Origin
    #     判信任，故 drop（不放進 skip 後再轉發）；FastMCP 對「缺 Origin」短路放行
    #     （transport_security.py:_validate_origin `if not origin: return True`）。
    #     ⇒ 外層 McpOriginMiddleware 必須先依部署 allowlist 驗證外部 Origin；這裡仍不透傳給子行程。
    forward_headers = {}
    # Caller-provided profile hints and bearer credentials must never select or
    # authenticate the backend. URL token -> saved profile -> saved credentials.
    skip = {"host", "origin", "connection", "transfer-encoding", "keep-alive",
            "authorization", "x-mcp-profile"}
    for key, value in request.headers.items():
        if key.lower() not in skip:
            forward_headers[key] = value
    forward_headers["host"] = f"127.0.0.1:{mcp_port}"

    # Add bearer token if configured (n8n proxy pattern)
    proxy_cfg = await store.get("proxy", {})
    bearer = proxy_cfg.get("bearer_token")
    if bearer:
        forward_headers["authorization"] = f"Bearer {bearer}"

    # 輸入界線：先完成 token 驗證，且所有 proxy 路徑都在轉發前套用。n8n 用產品自己的界線（McpRequestLimits：
    # 4 MiB＋參數元素／深度）；其他產品用共用的請求內容上限（16 MiB，與 Python 子行程的 SDK 上限相同，
    # 見 request_body.py）——超過就不轉發、不整包放進記憶體，回可讀的 JSON-RPC 錯誤（知道請求 id 時
    # 200＋帶 id，client 只有這次呼叫失敗；否則 413）。legacy SSE 的 POST（/messages/）只看狀態碼。
    legacy_sse = path.startswith("messages")
    limits = getattr(request.app.state, "mcp_request_limits", None)
    declared = _declared_length(request)
    cap = limits.max_bytes if limits else request_body.MAX_REQUEST_BODY_BYTES
    try:
        if declared is None or declared > request_budget.SMALL_REQUEST_BYTES:
            _watch_idle(request, _get_budget().limits.body_idle_seconds, _get_budget().limits.body_total_seconds)
        if declared is None:
            _count_stream(request, reservation, cap)
        elif declared > 0:
            reservation.grow(declared, cap=cap)  # 讀取之前就向預算登記；放不下就不讀
        body = await lease.run(limits.read_body(request) if limits else
                               request_body.read_body(request, legacy_sse=legacy_sse))
        rpc = limits.parse_and_check(body, legacy_sse=legacy_sse) if limits else _parse_unlimited(
            request, body, getattr(request.app.state, "mcp_structure_limits", None), legacy_sse=legacy_sse)
    except request_budget.BudgetExceeded as exc:
        return await _refuse_over_budget(request, exc, declared=declared, legacy_sse=legacy_sse,
                                         profile_id=reservation.profile_id)
    except request_budget.BodyIdleTimeout as exc:
        if exc.total:
            gateway_pool._report(reservation.profile_id, "body-total",
                                 "請求內容 %g 秒內沒有收完，放棄這個請求並歸還預算（%s）", exc.seconds, request_budget.BODY_TOTAL_ENV)
        else:
            gateway_pool._report(reservation.profile_id, "body-idle",
                                 "請求內容連續 %g 秒沒有收到資料，放棄這個請求並歸還預算（%s）",
                                 exc.seconds, request_budget.BODY_IDLE_ENV)
        return _idle_timeout_response(exc)
    except RequestLimitError as exc:
        # 結構守門／編碼拒收／超過單筆上限都記一行節流 WARNING（每帳號每情況每 60 秒一行，其餘計入 suppressed），維運才看得到
        # 哪個帳號一直送病態內容；只有情況與不含內容的短原因，不含請求內容或 token（P2-D，沙盒發現 3）。
        gateway_pool._report(reservation.profile_id, "body-" + exc.kind, "拒收請求內容（%s，HTTP %d）：%s",
                             exc.kind, exc.status, exc.log_reason)
        return JSONResponse(exc.payload, status_code=exc.status)
    except AccessChanged:
        raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
    except ClientDisconnect:
        # 用戶端在請求內容送完之前就斷線（上傳中斷、網路斷掉、Cloudflare 那端放棄）：不是伺服器錯誤，也沒有東西要轉發。
        # 以前一路拋到 uvicorn，記成 ERROR「Exception in ASGI application」加 190 行 traceback（正式站 145、194）。
        # 這裡只記一行 warning：方法與 token 之後的路徑（不含 token），不帶 traceback。
        logger.warning("用戶端在請求內容送完之前中斷連線（%s /%s），沒有轉發", request.method, path)
        return Response(status_code=CLIENT_CLOSED_REQUEST)

    # 子行程沒在跑時由閘道回答的佔位 MCP（setup_status.py）：佔位 session 是閘道自己發的，不轉發、不經 Tool Manager。
    # 子行程真的起來（在聽 port）之後回 404，用戶端依規格重新 initialize，拿到真的 session 與完整工具。
    streamable = not legacy_sse and path.strip("/") == "mcp"
    if streamable and setup_status.owns_session(request.headers.get("mcp-session-id")):
        answer = await setup_status.placeholder_session_answer(request, rpc, store=store, port=coerce_port(mcp_port))
        _require_lease(lease)
        return answer

    # 名額已滿時的 session 回收（宣告了 SessionReclaimer 的產品，目前是 n8n；見 session_reclaim.py）：只記錄
    # Streamable HTTP 的 /mcp。帶 Mcp-Session-Id 的 POST／DELETE 從這裡（token 已驗過）開始算進行中，回應送完才結束。
    # GET 的 SSE 串流不算使用中、也不算活動：與上游一樣（上游只在 POST 更新 lastAccess，開著 GET 串流的 session 照樣
    # 逾時清掉），而真的 Claude Code 連上後一直開著 GET 串流，算使用中的話執行中的 Claude Code 永遠回收不到。
    sessions = getattr(getattr(request, "state", None), "session_reclaimer",
                       getattr(request.app.state, "session_reclaimer", None))
    if not streamable:
        sessions = None
    session_id = request.headers.get("mcp-session-id") if sessions is not None else None
    pm = get_process_manager()
    capture = getattr(pm, 'initialize_generation', None)
    managed_generation = capture() if capture and pm.is_running else None
    # Blocker 3: a manager forwards only to the generation whose listener passed its OS identity check.
    # (Objects without this hook are duck-typed test doubles of the old interface.)
    routable = getattr(pm, 'forward_generation', None)
    generation = managed_generation if managed_generation is not None else (pm.child_pid if sessions is not None else None)
    finish = sessions.begin(session_id, generation) if sessions is not None and request.method != "GET" else None
    try:
        response = await _relay(
            request, path, token, store=store, lease=lease, body=body, rpc=rpc, legacy_sse=legacy_sse,
            limits=limits, forward_headers=forward_headers, upstream_url=upstream_url, proxy_cfg=proxy_cfg,
            sessions=sessions, session_id=session_id, generation=generation, pm=pm,
            managed_generation=managed_generation, routable=routable, child_port=coerce_port(mcp_port),
            reservation=reservation,
        )
    except BaseException:
        if finish is not None:
            finish()
        raise
    if finish is not None:
        if isinstance(response, (LeasedResponse, LeasedStreamingResponse)):
            response.on_close = finish  # 回應（含 SSE 串流）送完或用戶端斷線時才結束
        else:
            finish()
    return response


async def _relay(request: Request, path: str, token: str, *, store, lease, body, rpc, legacy_sse, limits,
                 forward_headers, upstream_url, proxy_cfg, sessions, session_id, generation, pm, managed_generation,
                 routable=None, child_port=None, reservation=None):
    """token 已驗、請求已讀完之後：協定世代、停用的工具／操作、轉發上游與回應處理。

    *routable*（``McpProcessManager.forward_generation``）在每次上游送出之前同步檢查：只有通過 OS 身分檢查、
    還是目前世代的子行程收得到請求；否則一律不轉發（blocker 3）。
    """
    # #78：MCP 2026-07-28 世代專屬方法（server/discover、subscriptions/listen）由閘道回 -32601、不轉發，
    # 讓自動協商的 client（Claude.ai 會先送 server/discover）退回 2025 世代的 initialize 握手（見 protocol_era.py）。
    modern = protocol_era.modern_only_message(rpc) if request.method == "POST" and not legacy_sse else None
    if modern is not None:
        try:
            lease.check()
        except AccessChanged:
            raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
        reply = protocol_era.method_not_found(modern)
        if reply is None:
            return Response(status_code=202, headers={"Cache-Control": "no-store"})
        return JSONResponse(reply, headers={"Cache-Control": "no-store"})

    # #1384：Tool Manager 停用的工具在 proxy 層強制擋下（子行程本身不認 tools.disabled）
    tools_config = await store.get("tools", {})
    disabled, _ = operation_policy.read_policy(tools_config)
    registry = getattr(request.app.state, "tool_registry", None)
    canonical_arguments = getattr(registry, "normalize_arguments", None) is not None
    filter_annotations = getattr(registry, "filter_tool_annotations", None)

    def check_wire_size(value):
        # n8n canonical escaping/batch rewriting may grow an accepted UTF-8
        # request. Apply its existing bound to the actual final wire bytes too.
        if canonical_arguments and limits and len(value) > limits.max_bytes:
            raise RequestLimitError(f"MCP request exceeds {limits.max_bytes} bytes",
                                    rpc_id=rpc.get("id") if isinstance(rpc, dict) else None)

    blocked_tools = tool_filter.disabled_calls(rpc, disabled)
    blocked_ops = operation_policy.disabled_operation_calls(rpc, tools_config, registry)
    if canonical_arguments and tool_filter.requests_method(rpc, "tools/call"):
        # n8n's child can replace output-wrapped arguments. Never authorize a
        # canonical call and then forward the original, differently interpreted
        # bytes. Bounds/auth have already run; other products keep their bytes.
        body = operation_policy.canonical_call_bytes(rpc)
        forward_headers.pop("content-length", None)
    denied_ops = {id(message) for message in blocked_ops}
    denied = {id(message) for message in blocked_tools} | denied_ops
    blocked = [message for message in tool_filter.messages(rpc) if id(message) in denied]
    if blocked:
        try:
            lease.check()
        except AccessChanged:
            raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
        all_blocked = len(blocked) == len(tool_filter.messages(rpc))
        if all_blocked and not path.startswith("messages"):
            errors = [operation_policy.operation_error(message) if id(message) in denied_ops
                      else tool_filter.disabled_error(message) for message in blocked]
            return JSONResponse(errors if isinstance(rpc, list) else errors[0])
        # Legacy SSE replies on the GET stream. An empty tool name cannot name
        # a registered MCP tool; preserve IDs and the other batch members.
        body = operation_policy.rewrite_blocked_calls(rpc, blocked, canonical=canonical_arguments)
        forward_headers.pop("content-length", None)
    wants_tools_list = rpc is not None and tool_filter.requests_method(rpc, "tools/list")
    annotation_ids = tuple(m["id"] for m in tool_filter.messages(rpc)
                           if m.get("method") == "tools/list" and "id" in m)

    try:
        check_wire_size(body)
    except RequestLimitError as exc:
        return JSONResponse(exc.payload, status_code=exc.status)
    client = _get_client(proxy_cfg.get("timeout", 86400))

    loop = asyncio.get_running_loop()
    deadline = (
        loop.time() + TOOL_CALL_TIMEOUT
        if TOOL_CALL_TIMEOUT > 0 and rpc is not None and tool_filter.requests_method(rpc, "tools/call")
        else None
    )

    single_initialize = not legacy_sse and path.strip('/') == 'mcp' and _is_initialize(request, rpc)
    forwarded = None  # the verified generation this request was actually sent to
    try:
        startup_deadline = loop.time() + INITIALIZE_READY_TIMEOUT
        startup_generation = (await _wait_for_initialize_ready(pm, lease, request, startup_deadline)
                              if single_initialize else None)
        if startup_generation is not None and startup_generation != managed_generation:
            raise _ChildNotReady
        if single_initialize and managed_generation is None:
            # Never forward into an unowned or newly started process. Preserve
            # the setup placeholder only while a real manager reports stopped.
            if getattr(pm, 'initialize_generation', None) and not pm.is_running:
                missing = await _bounded_setup_fields(store, lease, startup_deadline)
                _require_lease(lease)
                if missing is not None and not pm.is_running:
                    return setup_status.answer(request, rpc, missing)
            raise _ChildNotReady
        fenced_generation = managed_generation if single_initialize else None
        if not single_initialize and routable is not None and getattr(pm, 'is_running', False):
            await _wait_for_forwardable(pm, routable, child_port, lease, request,
                                        startup_deadline if deadline is None else min(deadline, startup_deadline))

        # 給 transport 的資訊（gateway_pool.GatewayHints）：只有 POST 裡沒有任何請求（通知、用戶端的回應）才走保留名額；
        # 排隊等名額時監看用戶端斷線（斷線就不送，避免用戶端已經放棄的寫入在名額空出後才被執行）。啟動中的 initialize
        # 自己已經在 _bounded_initialize_send 監看斷線，不重複。
        hints = gateway_pool.GatewayHints(
            notification=_carries_no_request(request.method, rpc),
            reservation=reservation,
            gone=None if startup_generation is not None else (lambda: _client_disconnect(request)),
        )

        async def send_upstream():
            nonlocal forwarded
            current_body = body
            if canonical_arguments and tool_filter.requests_method(rpc, "tools/call"):
                # AccessLease schedules I/O in a task. A policy save can win
                # that scheduling boundary; re-read inside it, not from the
                # child's possibly stale env. Normalization is idempotent.
                latest = await store.get("tools", {})
                latest_disabled, _ = operation_policy.read_policy(latest)
                latest_tools = tool_filter.disabled_calls(rpc, latest_disabled)
                latest_ops = operation_policy.disabled_operation_calls(rpc, latest, registry)
                op_ids = {id(m) for m in latest_ops}
                ids = {id(m) for m in latest_tools} | op_ids
                latest_blocked = [m for m in tool_filter.messages(rpc) if id(m) in ids]
                if latest_blocked and len(latest_blocked) == len(tool_filter.messages(rpc)) and not path.startswith("messages"):
                    raise _PolicyRefused([
                        operation_policy.operation_error(m) if id(m) in op_ids else tool_filter.disabled_error(m)
                        for m in latest_blocked], isinstance(rpc, list))
                current_body = (operation_policy.rewrite_blocked_calls(rpc, latest_blocked, canonical=True) if latest_blocked
                                else operation_policy.canonical_call_bytes(rpc))
                forward_headers.pop("content-length", None)
            check_wire_size(current_body)
            lease.check()
            if routable is not None:
                # Synchronously before the send: never a stale, fenced, unverified or foreign listener.
                target = routable(child_port)
                if target is None or (fenced_generation is not None and not _same_generation(target, fenced_generation)):
                    raise _ChildNotReady if fenced_generation is not None else _ChildUnroutable
                forwarded = target
            upstream_req = client.build_request(
                method=request.method, url=upstream_url, headers=forward_headers,
                content=current_body if current_body else None,
            )
            hints.attach(upstream_req)
            if fenced_generation is None:
                return await client.send(upstream_req, stream=True)
            return await _generation_send(pm, fenced_generation, lease,
                                          lambda: client.send(upstream_req, stream=True))

        if startup_generation is not None:
            upstream_resp = await _bounded_initialize_send(lease, send_upstream, startup_deadline - loop.time(), request,
                                                           hints)
        elif deadline is not None:
            upstream_resp = await asyncio.wait_for(
                lease.run(send_upstream()), timeout=deadline - loop.time()
            )
        else:
            upstream_resp = await lease.run(send_upstream())
        if (_AUTOMATIC_RECLAIM_EXPERIMENTAL and startup_generation is None
                and fenced_generation is not None and sessions is not None and upstream_resp.status_code == 429
                and _is_initialize(request, rpc)):
            upstream_resp = await _reclaim_and_retry(
                upstream_resp, send_upstream, lease=lease, store=store, sessions=sessions, generation=generation,
                client=client, pm=pm, upstream_url=upstream_url, forward_headers=forward_headers,
            )
        if fenced_generation is not None:
            try:
                _check_initialize_generation(pm, fenced_generation)
            except _ChildNotReady:
                await upstream_resp.aclose()
                raise
    except RequestLimitError as exc:
        return JSONResponse(exc.payload, status_code=exc.status)
    except _PolicyRefused as exc:
        try:
            lease.check()
        except AccessChanged:
            raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
        return JSONResponse(exc.payload)
    except _ChildNotReady:
        if single_initialize:
            # A child may exit while checking a fresh, incomplete setup. Give
            # the caller the local setup session without forwarding anything;
            # a configured generation change still fails closed with 503.
            missing = await _bounded_setup_fields(store, lease, startup_deadline)
            if missing:
                _require_lease(lease)
                return setup_status.answer(request, rpc, missing)
        _require_lease(lease)
        raise HTTPException(503, detail="MCP child is not ready; reconnect after checking its status")
    except ClientDisconnect:
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except gateway_pool.ClientAbandoned:
        # 用戶端在排隊等名額時就把那個 POST 的連線關掉了（TCP 斷線，或 HTTP 用戶端因逾時、被中止而關連線）：請求沒有送給子行程、
        # 也不會再送（transport 已記一行 WARNING）。MCP Python SDK 預設的關閉路徑（terminate_on_close=True：先送 DELETE 並等回應）
        # 與 SDK 層級的逾時、取消都不會關連線，不會走到這裡，見 docs/mcp-gateway-limits.md 的「已知限制與後續」。
        # 用戶端已經不在：這個 499 沒有人收得到，uvicorn 也不記 access 行，只有那一行 WARNING 看得出來。
        return Response(status_code=CLIENT_CLOSED_REQUEST)
    except AccessChanged:
        raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
    except asyncio.TimeoutError:
        logger.warning("tools/call exceeded %ss; returned a JSON-RPC timeout error", TOOL_CALL_TIMEOUT)
        return _tool_timeout_response(rpc)
    except (httpx.ConnectError, _ChildUnroutable) as exc:
        if isinstance(exc, httpx.ConnectError) and forwarded is not None:
            # A verified child stopped accepting: re-check who owns the port before anyone else can take it.
            recheck = getattr(pm, "peer_unreachable", None)
            if recheck is not None:
                await recheck(forwarded, child_port)
        # 子行程沒在跑（開機因缺連線設定 exit、當掉、自動重啟中）：Streamable HTTP 由閘道回答最小 MCP 伺服器，說明原因與
        # 去哪裡設定（setup_status.py；缺必要連線欄位時「在跑」的只是看門狗的重啟嘗試，一樣回設定步驟）。其他路徑
        # （legacy SSE）照舊 503＋可讀原因（#1350）；子行程在跑但連不上（啟動窗口等）維持 502。
        if not legacy_sse and path.strip("/") == "mcp":
            if single_initialize:
                missing = await _bounded_setup_fields(store, lease, startup_deadline)
                _require_lease(lease)
                if missing is None:
                    raise HTTPException(503, detail="MCP child is not ready; reconnect after checking its status")
                answer = (setup_status.answer(request, rpc, missing) if missing or not pm.is_running else None)
            else:
                answer = await setup_status.unreachable_answer(request, rpc, store=store)
            if answer is not None:
                _require_lease(lease)
                return answer
            # Do not replay a startup connection failure: a child may have
            # been replaced. A client retry is a fresh authenticated request.
            pm = get_process_manager()
            if (_is_initialize(request, rpc) and pm.is_running
                    and getattr(pm, "_verifying_configuration", False)):
                _require_lease(lease)
                raise HTTPException(503, detail="MCP child is starting; retry initialization",
                                    headers={"Retry-After": "1"})
        elif not get_process_manager().is_running:
            raise HTTPException(
                503,
                detail=(
                    "MCP server is not running — open the admin page to check the connection "
                    "settings (MCP 子行程未運行，請至管理頁檢查連線設定並儲存)"
                ),
            )
        raise HTTPException(502, detail="MCP server not reachable")
    except gateway_pool.StreamLimitReached as exc:
        # 這個帳號開著的 GET 串流已達上限（QA-1）：不等、不轉發。串流沒有 JSON-RPC id，用戶端只看狀態碼與說明。
        _require_lease(lease)
        return _gateway_error(rpc, status=429, code=GATEWAY_BUSY_ERROR_CODE, message=_stream_limit_message(exc.limits),
                              retry_after=STREAM_LIMIT_RETRY_AFTER_SECONDS)
    except httpx.PoolTimeout as exc:
        # 這個帳號的連線名額（或保險用的共用池）在期限內都沒有空出來：請求沒有送出，不是子行程逾時（QA-1）。
        _require_lease(lease)
        return _gateway_error(rpc, status=503, code=GATEWAY_BUSY_ERROR_CODE, message=_busy_message(exc),
                              retry_after=BUSY_RETRY_AFTER_SECONDS, ok_with_ids=not legacy_sse)
    except httpx.TimeoutException:
        raise HTTPException(504, detail="MCP server timed out")
    except httpx.TransportError as exc:
        # 連上了，子行程卻在回應標頭之前斷線（當掉、被 kill：httpx.ReadError、RemoteProtocolError、WriteError）。
        # 以前沒接住：uvicorn 回 500 並記約 163 行 traceback（2026-11-13 多帳號實測 res R2c，P3-b）。現在記一行
        # warning（方法與 token 之後的路徑，不含 token、不帶 traceback），回 502＋JSON-RPC 錯誤（帶得出 id 就帶）。
        _require_lease(lease)
        stopped = await _child_stopped(pm, forwarded)
        logger.warning("轉發途中子行程的連線中斷（%s /%s，%s，子行程%s），回 502", request.method, path, type(exc).__name__,
                       "已停止" if stopped else "仍在執行")
        return _gateway_error(rpc, status=502, code=CHILD_INTERRUPTED_ERROR_CODE,
                              message=CHILD_INTERRUPTED_MESSAGE if stopped else CHILD_CONNECTION_MESSAGE)

    if sessions is not None:
        _observe_session(sessions, request, rpc, session_id, generation, upstream_resp)

    if upstream_resp.status_code == 413 and request.method == "POST":
        # 子行程拒收過大的請求（mcp SDK 回純文字 "Request body too large"，client 只看到看不懂的 413）：
        # 換成可讀的 JSON-RPC 錯誤，帶得到 id 就讓 client 只這次呼叫失敗；子行程的內容不轉出。
        await upstream_resp.aclose()
        try:
            lease.check()
        except AccessChanged:
            raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
        content, status = request_body.child_refusal(rpc, legacy_sse=legacy_sse)
        return JSONResponse(content, status_code=status)

    # Stream response back — disable buffering for SSE
    resp_headers = dict(upstream_resp.headers)
    for h in ("transfer-encoding", "content-encoding", "content-length"):
        resp_headers.pop(h, None)
    resp_headers["x-accel-buffering"] = "no"
    if "location" in resp_headers:
        # P3-c：子行程的轉址指向它自己（http://127.0.0.1:<port>/…）：改成相對參照，不露出內部位址、也不放進 token。
        resp_headers["location"] = _external_location(resp_headers["location"], get_route_path(request.scope),
                                                      urlsplit(upstream_url).path, f"/private_{token}")

    content_type = upstream_resp.headers.get("content-type") or ""
    # 回應被中途切斷時閘道補的結尾（子行程斷線或 token 換掉；見 _Interruption）。legacy SSE 的 POST（/messages/）
    # 回應走 GET 串流，這個 POST 的回應內容用戶端不看，不補。
    interruption = _Interruption(rpc if request.method == "POST" and not legacy_sse else None,
                                 sse=content_type.startswith("text/event-stream"))

    def access_changed_tail() -> bytes:
        return interruption.tail(ACCESS_CHANGED_ERROR_CODE, ACCESS_CHANGED_MESSAGE)

    if wants_tools_list and (disabled or filter_annotations is not None) and content_type.startswith("application/json"):
        # tools/list 的 JSON 回應有界，整包讀完後移除被停用的工具
        try:
            raw = await lease.run(upstream_resp.aread())
            lease.check()
        except AccessChanged:
            raise HTTPException(403, detail="MCP access changed; reconnect using the current shared token")
        except httpx.TransportError as exc:
            _require_lease(lease)
            stopped = await _child_stopped(pm, forwarded)
            logger.warning("轉發途中子行程的連線中斷（%s /%s，%s，子行程%s），回 502", request.method, path,
                           type(exc).__name__, "已停止" if stopped else "仍在執行")
            return _gateway_error(rpc, status=502, code=CHILD_INTERRUPTED_ERROR_CODE,
                                  message=CHILD_INTERRUPTED_MESSAGE if stopped else CHILD_CONNECTION_MESSAGE)
        finally:
            await upstream_resp.aclose()
        return LeasedResponse(
            tool_filter.filter_json_body(raw, disabled, filter_annotations=filter_annotations,
                                        annotation_ids=annotation_ids),
            lease=lease,
            status_code=upstream_resp.status_code,
            headers=resp_headers,
            media_type=content_type,
            interrupted=access_changed_tail,
        )

    # legacy SSE：子行程的 endpoint 事件是 loopback 根路徑（/messages/?session_id=…），
    # 對外要補上 /private_<token>，否則 client 的 POST 打到 admin 根路徑（DATA-NMCP-005／AI-HMCP-002）
    sse_filter = (
        tool_filter.SseToolsFilter(
            lambda: _read_stream_disabled(store),
            endpoint_prefix=f"{request.scope.get('root_path', '')}/private_{token}",
            filter_annotations=filter_annotations if wants_tools_list or request.method == "GET" else None,
            annotation_ids=None if request.method == "GET" else annotation_ids,
        )
        if content_type.startswith("text/event-stream")
        else None
    )

    # 只有 SSE 能在串流中途補一個 JSON-RPC 錯誤事件；JSON 回應的標頭本來就等結果算完才送（上面已計時）。
    body_deadline = deadline if sse_filter is not None else None

    async def stream_body():
        chunks = upstream_resp.aiter_bytes()
        try:
            while True:
                try:
                    if body_deadline is None:
                        chunk = await lease.run(chunks.__anext__())
                    else:
                        chunk = await asyncio.wait_for(
                            lease.run(chunks.__anext__()), timeout=max(body_deadline - loop.time(), 0)
                        )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    logger.warning(
                        "tools/call exceeded %ss while streaming; sent a JSON-RPC timeout error", TOOL_CALL_TIMEOUT
                    )
                    yield _tool_timeout_sse(rpc)
                    return
                except httpx.TransportError as exc:
                    # 標頭已送出後子行程斷線（當掉、被 kill）：狀態碼改不了。SSE 補每個還沒得到回應的請求一則 JSON-RPC
                    # 錯誤事件（SseToolsFilter 只吐完整事件，不會插在半個事件中間；沒送完的半個事件丟掉），JSON 本體還沒送出
                    # 任何位元組時回 JSON-RPC 錯誤，然後正常結束。以前一路拋到 uvicorn（約 163 行 traceback，P3-b）。
                    lease.check()
                    stopped = await _child_stopped(pm, forwarded)
                    logger.warning("子行程的回應在轉發途中中斷（%s /%s，%s，子行程%s），已結束這個回應",
                                   request.method, path, type(exc).__name__, "已停止" if stopped else "仍在執行")
                    tail = interruption.tail(CHILD_INTERRUPTED_ERROR_CODE,
                                             CHILD_INTERRUPTED_MESSAGE if stopped else CHILD_CONNECTION_MESSAGE)
                    if tail:
                        yield tail
                    return
                if sse_filter is not None:
                    chunk = await sse_filter.feed(chunk)
                    if not chunk:
                        continue
                lease.check()
                yield chunk
                interruption.delivered(chunk)  # 下游送完這一段、要下一段時才到這裡
            if sse_filter is not None:
                rest = sse_filter.flush()
                if rest:
                    lease.check()
                    yield rest
                    interruption.delivered(rest)
        finally:
            # AccessChanged 不在這裡吞掉：交給 LeasedStreamingResponse 補閘道的結尾（403 或 JSON-RPC 錯誤），
            # 不要讓回應看起來是完整地結束了。
            await upstream_resp.aclose()

    if fenced_generation is not None:
        # The outer ASGI boundary checks this again immediately before sending
        # headers; BaseHTTPMiddleware can schedule other tasks in between.
        request.scope.setdefault('state', {})['_mcp_initialize_guard'] = (pm, fenced_generation, lease)
    return LeasedStreamingResponse(
        stream_body(),
        lease=lease,
        upstream=upstream_resp,
        status_code=upstream_resp.status_code,
        headers=resp_headers,
        media_type=upstream_resp.headers.get("content-type"),
        interrupted=access_changed_tail,
    )


# Bare /private_TOKEN (no trailing path) also needs to work
@router.api_route(
    "/private_{token}",
    methods=["GET", "POST"],
    include_in_schema=False,
)
async def mcp_proxy_root(token: str, request: Request) -> StreamingResponse:
    """Proxy root path (no trailing slash)."""
    return await mcp_proxy(token, "", request)
