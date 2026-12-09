"""Shared ASGI and fixture helpers for agentaccess test modules."""

from __future__ import annotations

import asyncio
import json

from django.contrib.auth.models import Group, Permission

from core.asgi import mcp_application
from members.models import Member, MembershipType


async def call_asgi(
    app,
    *,
    method: str = 'POST',
    path: str = '/mcp',
    headers: dict[str, str] | None = None,
    body: bytes = b'',
    client: tuple[str, int] = ('127.0.0.1', 12345),
) -> tuple[int, dict[str, str], bytes]:
    raw_headers = [(k.lower().encode('latin-1'), v.encode('latin-1')) for k, v in (headers or {}).items()]
    scope = {
        'type': 'http',
        'asgi': {'version': '3.0'},
        'http_version': '1.1',
        'method': method,
        'scheme': 'https',
        'path': path,
        'raw_path': path.encode('ascii'),
        'query_string': b'',
        'headers': raw_headers,
        'client': client,
        'server': ('testserver', 443),
    }
    sent_body = False

    async def receive():
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {'type': 'http.request', 'body': body, 'more_body': False}
        return {'type': 'http.disconnect'}

    status_code = 500
    response_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(message):
        nonlocal status_code
        if message['type'] == 'http.response.start':
            status_code = message['status']
            for k, v in message.get('headers', []):
                response_headers[k.decode('latin-1').lower()] = v.decode('latin-1')
        elif message['type'] == 'http.response.body':
            chunks.append(message.get('body', b''))

    await app(scope, receive, send)
    return status_code, response_headers, b''.join(chunks)


def mcp_post(
    payload: dict,
    *,
    token: str | None = None,
    protocol_version: str = '2026-07-28',
    extra_headers: dict[str, str] | None = None,
    host: str = 'testserver',
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, str], dict | bytes]:
    headers: dict[str, str] = {
        'host': host,
        'content-type': 'application/json',
        'accept': 'application/json, text/event-stream',
    }
    if protocol_version:
        headers['mcp-protocol-version'] = protocol_version
    if protocol_version == '2026-07-28' and 'method' in payload:
        headers['mcp-method'] = payload['method']
        if payload['method'] == 'tools/call' and isinstance(payload.get('params'), dict):
            name = payload['params'].get('name')
            if name:
                headers['mcp-name'] = name
    if token is not None:
        headers['authorization'] = f'Bearer {token}'
    if extra_headers:
        headers.update(extra_headers)

    body_bytes = raw_body if raw_body is not None else json.dumps(payload).encode()
    headers['content-length'] = str(len(body_bytes))
    status, resp_headers, resp_body = asyncio.run(
        call_asgi(mcp_application, method='POST', path='/mcp', headers=headers, body=body_bytes)
    )
    if 'application/json' in resp_headers.get('content-type', ''):
        return status, resp_headers, json.loads(resp_body.decode())
    return status, resp_headers, resp_body


def make_member(
    *,
    username: str,
    email: str | None = None,
    staff: bool = True,
    superuser: bool = False,
    first_name: str = 'Alice',
    last_name: str = 'Example',
    membership_type: MembershipType | None = None,
    permissions: list[str] | None = None,
) -> Member:
    if membership_type is None:
        membership_type, _ = MembershipType.objects.get_or_create(pk=1, defaults={'name': 'Ordinarie'})
    member = Member.objects.create_user(
        username=username,
        email=email or f'{username}@example.org',
        password='test-password-123',
        first_name=first_name,
        last_name=last_name,
        membership_type=membership_type,
        phone='+358401234567',
        address='Hemgatan 1',
        zip_code='20500',
        city='Åbo',
        year_of_admission=2023,
        archive_access_eligible=True,
        is_active=True,
        is_superuser=superuser,
    )
    if staff and not superuser:
        group, _ = Group.objects.get_or_create(name='styrelse')
        member.groups.add(group)
    if permissions:
        for perm_str in permissions:
            app_label, codename = perm_str.split('.', 1)
            perm = Permission.objects.get(content_type__app_label=app_label, codename=codename)
            member.user_permissions.add(perm)
    return member
