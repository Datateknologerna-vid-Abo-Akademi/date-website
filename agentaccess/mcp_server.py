from __future__ import annotations

import contextlib
import contextvars
import json
import logging
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import close_old_connections, transaction

from .audit import get_client_ip_from_headers, record_audit_event
from .auth import (
    ResolvedToken,
    build_www_authenticate,
    check_token_rate_limit,
    get_mcp_resource_url,
    verify_bearer_token_sync,
)
from .models import AgentAuditLog

if TYPE_CHECKING:
    import mcp_types as types
    from mcp.server.context import ServerRequestContext
    from mcp.server.lowlevel.server import Server
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
    from mcp.server.transport_security import TransportSecuritySettings
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger('date')

_current_token_var: contextvars.ContextVar[ResolvedToken | None] = contextvars.ContextVar(
    'agentaccess_current_token', default=None
)
_current_client_ip_var: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    'agentaccess_current_client_ip', default=None
)


def _sync_with_db_cleanup(fn, *args, **kwargs):
    close_old_connections()
    try:
        return fn(*args, **kwargs)
    finally:
        close_old_connections()


async def _run_db(fn, *args, **kwargs):
    return await sync_to_async(_sync_with_db_cleanup, thread_sensitive=True)(fn, *args, **kwargs)


def _build_tool_error_result(code: str, message: str, details: dict[str, Any] | None = None) -> types.CallToolResult:
    import mcp_types as types

    payload: dict[str, Any] = {'error': {'code': code, 'message': message}}
    if details:
        payload['error']['details'] = details
    return types.CallToolResult(
        content=[types.TextContent(type='text', text=json.dumps(payload, ensure_ascii=False))],
        structured_content=payload,
        is_error=True,
    )


async def _on_list_tools(
    ctx: ServerRequestContext[Any],
    params: types.PaginatedRequestParams | None,
) -> types.ListToolsResult:
    import mcp_types as types

    from .admin_bridge import list_visible_tools_for_token

    resolved = _current_token_var.get()
    if resolved is None:
        return types.ListToolsResult(tools=[])

    tools = await _run_db(list_visible_tools_for_token, resolved)
    await _run_db(
        record_audit_event,
        action=AgentAuditLog.ACTION_LIST_TOOLS,
        outcome=AgentAuditLog.OUTCOME_OK,
        member=resolved.member,
        personal_token=resolved.personal_token,
        oauth_token=resolved.oauth_token,
        client_name=resolved.client_name,
        tool='tools/list',
        ip_address=_current_client_ip_var.get(),
    )
    return types.ListToolsResult(tools=tools)


def _execute_audited_tool_sync(
    resolved: ResolvedToken,
    tool_name: str,
    arguments: dict[str, Any],
    ip_address: str | None,
) -> types.CallToolResult:
    import mcp_types as types

    from .admin_bridge import execute_tool_sync

    # ModelAdmin writes and their success audit must commit or roll back together.
    with transaction.atomic():
        result_payload, app_label, model_name, obj_ref, audit_action = execute_tool_sync(
            resolved=resolved,
            tool_name=tool_name,
            arguments=arguments,
        )
        record_audit_event(
            action=audit_action,
            outcome=AgentAuditLog.OUTCOME_OK,
            member=resolved.member,
            personal_token=resolved.personal_token,
            oauth_token=resolved.oauth_token,
            client_name=resolved.client_name,
            tool=tool_name,
            app_label=app_label,
            model_name=model_name,
            object_pk=obj_ref,
            arguments=arguments,
            ip_address=ip_address,
        )
        return types.CallToolResult(
            content=[types.TextContent(type='text', text=json.dumps(result_payload, ensure_ascii=False))],
            structured_content=result_payload,
            is_error=False,
        )


def _audit_failed_tool_sync(
    resolved: ResolvedToken,
    tool_name: str,
    arguments: dict[str, Any],
    ip_address: str | None,
    outcome: str,
) -> None:
    from .admin_bridge import resolve_tool_meta_by_name

    # Failure records are written outside the rolled-back tool transaction.
    spec = resolve_tool_meta_by_name(tool_name)
    record_audit_event(
        action=spec.audit_action if spec is not None else AgentAuditLog.ACTION_ACTION,
        outcome=outcome,
        member=resolved.member,
        personal_token=resolved.personal_token,
        oauth_token=resolved.oauth_token,
        client_name=resolved.client_name,
        tool=spec.name if spec is not None else 'tools/call',
        app_label=spec.app_label if spec is not None else '',
        model_name=spec.model_name if spec is not None else '',
        arguments=arguments,
        ip_address=ip_address,
    )


async def _on_call_tool(
    ctx: ServerRequestContext[Any],
    params: types.CallToolRequestParams,
) -> types.CallToolResult:
    from .admin_bridge import ToolExecutionError

    resolved = _current_token_var.get()
    if resolved is None:
        return _build_tool_error_result('permission_denied', 'Authentication required.')

    call = (resolved, params.name, dict(params.arguments or {}), _current_client_ip_var.get())
    try:
        return await _run_db(_execute_audited_tool_sync, *call)
    except ToolExecutionError as exc:
        result = _build_tool_error_result(exc.code, exc.message, exc.details)
        outcome = exc.audit_outcome
    except Exception:
        logger.exception('Unexpected error executing MCP tool')
        result = _build_tool_error_result('error', 'Internal error executing tool.')
        outcome = AgentAuditLog.OUTCOME_ERROR

    try:
        await _run_db(_audit_failed_tool_sync, *call, outcome)
    except Exception:
        logger.exception('Failed to audit unsuccessful MCP call')
    return result


def build_mcp_server() -> Server[Any]:
    """Create the MCP v2 low-level Server declaring the tools capability only."""
    from mcp.server.lowlevel.server import Server

    association = getattr(settings, 'CONTENT_VARIABLES', {}).get('ASSOCIATION_NAME_SHORT', 'DaTe')
    return Server(
        name=f'{association.lower()}-mcp',
        version='1.0.0',
        title=f'{association} Agent Access (MCP)',
        instructions=(
            'Authenticated admin bridge scoped to the token owner. '
            'Personal data is pseudonymized with per-token handles.'
        ),
        on_list_tools=_on_list_tools,
        on_call_tool=_on_call_tool,
    )


def build_transport_security_settings() -> TransportSecuritySettings:
    from mcp.server.transport_security import TransportSecuritySettings

    allowed_hosts: list[str] = []
    allowed_origins: list[str] = []

    resource_url = get_mcp_resource_url()
    if resource_url:
        parsed = urlsplit(resource_url)
        if parsed.netloc:
            allowed_hosts.append(parsed.netloc)
            if parsed.hostname and parsed.hostname != parsed.netloc:
                allowed_hosts.append(parsed.hostname)
            allowed_origins.append(f'{parsed.scheme}://{parsed.netloc}')

    for host in getattr(settings, 'ALLOWED_HOSTS', ()):
        if host and host != '*' and host not in allowed_hosts:
            allowed_hosts.append(host)
            allowed_hosts.append(f'{host}:*')

    for origin in getattr(settings, 'CSRF_TRUSTED_ORIGINS', ()):
        if origin and origin not in allowed_origins:
            allowed_origins.append(origin)

    if not allowed_hosts:
        allowed_hosts = ['localhost', 'localhost:*', '127.0.0.1', '127.0.0.1:*', 'testserver']

    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
        allowed_origins=allowed_origins,
    )


async def _send_json_response(
    send: Send,
    status: int,
    payload: dict[str, Any],
    *,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode()
    headers: list[tuple[bytes, bytes]] = [
        (b'content-type', b'application/json'),
        (b'content-length', str(len(body)).encode('ascii')),
        (b'cache-control', b'no-store'),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    await send({'type': 'http.response.start', 'status': status, 'headers': headers})
    await send({'type': 'http.response.body', 'body': body})


def _extract_headers(scope: Scope) -> dict[str, str]:
    headers: dict[str, str] = {}
    for raw_k, raw_v in scope.get('headers', ()):
        k = raw_k.decode('latin-1').lower()
        v = raw_v.decode('latin-1')
        if k in headers:
            headers[k] = f'{headers[k]}, {v}'
        else:
            headers[k] = v
    return headers


def _extract_tool_call_name(headers: dict[str, str], body: bytes) -> tuple[str | None, str | None]:
    """Return ``(method, tool_name)`` from the JSON-RPC body, falling back to routing headers.

    The JSON-RPC body is authoritative so spoofed ``Mcp-Method`` / ``Mcp-Name``
    headers on a 2025-era request cannot bypass step-up 403 checks or forge
    ``server/discover`` audit entries.
    """
    if body:
        try:
            decoded = json.loads(body)
        except ValueError, RecursionError:
            decoded = None
        if isinstance(decoded, dict):
            body_method = decoded.get('method')
            if isinstance(body_method, str):
                body_tool: str | None = None
                if body_method == 'tools/call':
                    params = decoded.get('params')
                    if isinstance(params, dict) and isinstance(params.get('name'), str):
                        body_tool = params['name']
                return body_method, body_tool
            return None, None
        return None, None
    method = headers.get('mcp-method')
    tool_name = headers.get('mcp-name') if method == 'tools/call' else None
    return method, tool_name


class MCPASGIApplication:
    """ASGI dispatcher that serves ``/mcp`` ahead of Django and delegates everything else.

    Handles:
    - ``MCP_ENABLED`` feature gate (404 when disabled)
    - POST-only enforcement (405 Allow: POST)
    - 256 KB body cap (413)
    - Bearer-only authentication (never accepts session cookies)
    - Per-token rate limiting (60 req/min default -> 429)
    - Step-up ``403 insufficient_scope`` with missing scope in ``WWW-Authenticate``
    - Stateless JSON responses supporting both 2026-07-28 and 2025-era MCP clients
    """

    def __init__(self, fallback_app: ASGIApp, *, mount_path: str = '/mcp') -> None:
        self.fallback_app = fallback_app
        self.mount_path = mount_path.rstrip('/')
        self._server: Server[Any] | None = None
        self._manager: StreamableHTTPSessionManager | None = None
        self._lifespan_stack: contextlib.AsyncExitStack | None = None

    def _get_server(self) -> Server[Any]:
        if self._server is None:
            self._server = build_mcp_server()
        return self._server

    def _create_manager(self) -> StreamableHTTPSessionManager:
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

        max_body = int(getattr(settings, 'MCP_MAX_REQUEST_BODY_BYTES', 256 * 1024))
        return StreamableHTTPSessionManager(
            app=self._get_server(),
            event_store=None,
            json_response=True,
            stateless=True,
            security_settings=build_transport_security_settings(),
            max_request_body_size=max_body,
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        scope_type = scope['type']

        if scope_type == 'lifespan':
            await self._handle_lifespan(scope, receive, send)
            return

        if scope_type != 'http' or scope.get('path') != self.mount_path:
            await self.fallback_app(scope, receive, send)
            return

        await self._handle_mcp_http(scope, receive, send)

    async def _handle_lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        # Run our session manager alongside ASGI server lifespan (Uvicorn / Gunicorn).
        while True:
            message = await receive()
            msg_type = message['type']
            if msg_type == 'lifespan.startup':
                if getattr(settings, 'MCP_ENABLED', False):
                    try:
                        self._lifespan_stack = contextlib.AsyncExitStack()
                        self._manager = self._create_manager()
                        await self._lifespan_stack.enter_async_context(self._manager.run())
                    except Exception as exc:
                        logger.exception('Failed to start MCP session manager')
                        await send({'type': 'lifespan.startup.failed', 'message': str(exc)})
                        return
                await send({'type': 'lifespan.startup.complete'})
            elif msg_type == 'lifespan.shutdown':
                try:
                    if self._lifespan_stack is not None:
                        await self._lifespan_stack.aclose()
                finally:
                    self._lifespan_stack = None
                    self._manager = None
                await send({'type': 'lifespan.shutdown.complete'})
                return

    async def _handle_mcp_http(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not await self._check_endpoint_and_method(scope, send):
            return

        headers = _extract_headers(scope)
        client_tuple = scope.get('client')
        remote_addr = client_tuple[0] if client_tuple else None
        client_ip = get_client_ip_from_headers(headers, remote_addr)
        max_body = int(getattr(settings, 'MCP_MAX_REQUEST_BODY_BYTES', 256 * 1024))

        if not await self._check_content_length(headers, max_body, send):
            return

        resolved = await self._authenticate_request(headers, send)
        if resolved is None:
            return

        if not await self._enforce_rate_limit(resolved, client_ip, send):
            return

        body_bytes = await self._read_bounded_body(receive, max_body, send)
        if body_bytes is None:
            return

        rpc_method, tool_name = _extract_tool_call_name(headers, body_bytes)
        if not await self._enforce_step_up_scope(rpc_method, tool_name, resolved, client_ip, send):
            return

        if rpc_method == 'server/discover':
            await self._audit_discover(resolved, client_ip)

        await self._dispatch_to_sdk(scope, body_bytes, resolved, client_ip, send)

    async def _check_endpoint_and_method(self, scope: Scope, send: Send) -> bool:
        if not getattr(settings, 'MCP_ENABLED', False):
            await _send_json_response(send, 404, {'error': {'code': 'not_found', 'message': 'Not found'}})
            return False

        method = scope.get('method', 'GET').upper()
        if method != 'POST':
            await _send_json_response(
                send,
                405,
                {'error': {'code': 'method_not_allowed', 'message': 'POST required'}},
                extra_headers=[(b'allow', b'POST')],
            )
            return False
        return True

    async def _check_content_length(self, headers: dict[str, str], max_body: int, send: Send) -> bool:
        content_length = headers.get('content-length')
        if content_length is not None:
            try:
                if int(content_length) > max_body:
                    await _send_json_response(
                        send,
                        413,
                        {'error': {'code': 'payload_too_large', 'message': 'Request body exceeds limit.'}},
                    )
                    return False
            except ValueError:
                pass
        return True

    async def _authenticate_request(self, headers: dict[str, str], send: Send) -> ResolvedToken | None:
        # Strict Bearer-only authentication (never session cookies).
        auth_header = headers.get('authorization', '')
        if not auth_header.lower().startswith('bearer '):
            www_auth = build_www_authenticate(error='invalid_token', description='Bearer token required')
            await _send_json_response(
                send,
                401,
                {'error': {'code': 'unauthorized', 'message': 'Bearer token required.'}},
                extra_headers=[(b'www-authenticate', www_auth.encode('latin-1'))],
            )
            return None

        raw_token = auth_header[7:].strip()
        resolved = await _run_db(verify_bearer_token_sync, raw_token)
        if resolved is None:
            www_auth = build_www_authenticate(error='invalid_token', description='Invalid or expired bearer token')
            await _send_json_response(
                send,
                401,
                {'error': {'code': 'unauthorized', 'message': 'Invalid or expired bearer token.'}},
                extra_headers=[(b'www-authenticate', www_auth.encode('latin-1'))],
            )
            return None
        return resolved

    async def _enforce_rate_limit(self, resolved: ResolvedToken, client_ip: str | None, send: Send) -> bool:
        allowed, retry_after = await sync_to_async(check_token_rate_limit, thread_sensitive=False)(
            resolved.rate_limit_key
        )
        if not allowed:
            await _run_db(
                record_audit_event,
                action=AgentAuditLog.ACTION_ACTION,
                outcome=AgentAuditLog.OUTCOME_RATE_LIMITED,
                member=resolved.member,
                personal_token=resolved.personal_token,
                oauth_token=resolved.oauth_token,
                client_name=resolved.client_name,
                ip_address=client_ip,
            )
            await _send_json_response(
                send,
                429,
                {'error': {'code': 'rate_limited', 'message': 'Rate limit exceeded.'}},
                extra_headers=[(b'retry-after', str(retry_after).encode('ascii'))],
            )
            return False
        return True

    async def _read_bounded_body(self, receive: Receive, max_body: int, send: Send) -> bytes | None:
        body_chunks = bytearray()
        while True:
            msg = await receive()
            if msg['type'] != 'http.request':
                break
            chunk = msg.get('body', b'')
            if len(body_chunks) + len(chunk) > max_body:
                await _send_json_response(
                    send,
                    413,
                    {'error': {'code': 'payload_too_large', 'message': 'Request body exceeds limit.'}},
                )
                return None
            body_chunks.extend(chunk)
            if not msg.get('more_body', False):
                break
        return bytes(body_chunks)

    async def _enforce_step_up_scope(
        self,
        rpc_method: str | None,
        tool_name: str | None,
        resolved: ResolvedToken,
        client_ip: str | None,
        send: Send,
    ) -> bool:
        if rpc_method != 'tools/call' or not tool_name:
            return True

        from .admin_bridge import resolve_tool_meta_by_name

        spec = resolve_tool_meta_by_name(tool_name)
        if spec is None or spec.required_scope in resolved.scopes:
            return True

        www_auth = build_www_authenticate(
            error='insufficient_scope',
            description=f'Missing required scope: {spec.required_scope}',
            scope=spec.required_scope,
        )
        await _run_db(
            record_audit_event,
            action=spec.audit_action,
            outcome=AgentAuditLog.OUTCOME_INSUFFICIENT_SCOPE,
            member=resolved.member,
            personal_token=resolved.personal_token,
            oauth_token=resolved.oauth_token,
            client_name=resolved.client_name,
            tool=tool_name,
            app_label=spec.app_label,
            model_name=spec.model_name,
            ip_address=client_ip,
        )
        await _send_json_response(
            send,
            403,
            {
                'error': {
                    'code': 'insufficient_scope',
                    'message': f'Missing required scope: {spec.required_scope}',
                    'required_scope': spec.required_scope,
                }
            },
            extra_headers=[(b'www-authenticate', www_auth.encode('latin-1'))],
        )
        return False

    async def _audit_discover(self, resolved: ResolvedToken, client_ip: str | None) -> None:
        await _run_db(
            record_audit_event,
            action=AgentAuditLog.ACTION_DISCOVER,
            outcome=AgentAuditLog.OUTCOME_OK,
            member=resolved.member,
            personal_token=resolved.personal_token,
            oauth_token=resolved.oauth_token,
            client_name=resolved.client_name,
            tool='server/discover',
            ip_address=client_ip,
        )

    async def _dispatch_to_sdk(
        self,
        scope: Scope,
        body_bytes: bytes,
        resolved: ResolvedToken,
        client_ip: str | None,
        send: Send,
    ) -> None:
        body_sent = False

        async def replay_receive() -> Message:
            nonlocal body_sent
            if not body_sent:
                body_sent = True
                return {'type': 'http.request', 'body': body_bytes, 'more_body': False}
            return {'type': 'http.disconnect'}

        token_ctx = _current_token_var.set(resolved)
        ip_ctx = _current_client_ip_var.set(client_ip)
        try:
            if self._manager is not None:
                await self._manager.handle_request(scope, replay_receive, send)
            else:
                # Fallback when invoked without ASGI lifespan (e.g. direct ASGI tests).
                ephemeral = self._create_manager()
                async with ephemeral.run():
                    await ephemeral.handle_request(scope, replay_receive, send)
        finally:
            _current_token_var.reset(token_ctx)
            _current_client_ip_var.reset(ip_ctx)
