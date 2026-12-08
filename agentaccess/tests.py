from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp.plugins.otp_totp.models import TOTPDevice
from oauth2_provider.models import AccessToken, Application

from ads.models import AdUrl
from core.asgi import mcp_application
from expenses.models import ExpenseClaim
from members.models import Member, MembershipType
from staticpages.models import StaticPage

from .admin_bridge import build_all_tool_specs
from .audit import get_client_ip_from_headers, record_audit_event
from .models import AgentAuditLog, PersonalToken, TokenHandleMapping
from .privacy import derive_handle, sanitize_arguments_for_audit
from .scopes import get_all_scope_descriptions, get_exposed_app_labels, parse_scope


async def _call_asgi(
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


def _mcp_post(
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

    body_bytes = raw_body if raw_body is not None else json.dumps(payload).encode('utf-8')
    headers['content-length'] = str(len(body_bytes))
    status, resp_headers, resp_body = asyncio.run(
        _call_asgi(mcp_application, method='POST', path='/mcp', headers=headers, body=body_bytes)
    )
    if 'application/json' in resp_headers.get('content-type', ''):
        return status, resp_headers, json.loads(resp_body.decode('utf-8'))
    return status, resp_headers, resp_body


def _make_member(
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


class ScopeAndPrivacyUnitTests(TestCase):
    def test_excluded_apps_have_no_scopes_or_tools(self):
        exposed_apps = set(get_exposed_app_labels())
        for forbidden in (
            'harassment',
            'feedback',
            'alumni',
            'admin',
            'auth',
            'sessions',
            'oauth2_provider',
            'agentaccess',
        ):
            self.assertNotIn(forbidden, exposed_apps)
        scopes = get_all_scope_descriptions()
        for forbidden in ('harassment', 'feedback', 'alumni', 'admin', 'auth', 'oauth2_provider'):
            self.assertNotIn(f'read:{forbidden}', scopes)
            self.assertNotIn(f'write:{forbidden}', scopes)
            self.assertNotIn(f'delete:{forbidden}', scopes)

        all_tools = build_all_tool_specs()
        for spec in all_tools.values():
            self.assertNotIn(spec.app_label, {'harassment', 'feedback', 'alumni', 'admin', 'auth', 'oauth2_provider'})

    def test_parse_scope_validation(self):
        self.assertEqual(parse_scope('read:staticpages'), ('read', 'staticpages'))
        self.assertEqual(parse_scope('write:news'), ('write', 'news'))
        self.assertEqual(parse_scope('delete:staticpages'), ('delete', 'staticpages'))
        self.assertIsNone(parse_scope('admin:staticpages'))
        self.assertIsNone(parse_scope('read:harassment'))
        self.assertIsNone(parse_scope('write:feedback'))
        self.assertIsNone(parse_scope('read:alumni'))
        self.assertIsNone(parse_scope('invalid'))

    def test_models_with_inlines_have_no_generic_writes(self):
        all_tools = build_all_tool_specs()
        # StaticPageNavAdmin has UrlInline; EventAdmin has inlines; Gallery AlbumAdmin has PhotoInline.
        for model_prefix in ('staticpages_staticpagenav', 'events_event', 'gallery_album'):
            self.assertIn(f'{model_prefix}_list', all_tools)
            self.assertIn(f'{model_prefix}_get', all_tools)
            self.assertNotIn(f'{model_prefix}_create', all_tools)
            self.assertNotIn(f'{model_prefix}_update', all_tools)
            self.assertNotIn(f'{model_prefix}_delete', all_tools)

    def test_handle_stability_non_linkability_and_no_pk_leak(self):
        member = _make_member(username='handle_subject', first_name='Secret', last_name='Person')
        owner = _make_member(username='handle_owner', superuser=True)
        tok1, _raw1 = PersonalToken.mint(member=owner, name='t1', scopes=['read:members'])
        tok2, _raw2 = PersonalToken.mint(member=owner, name='t2', scopes=['read:members'])

        h1_a = derive_handle(tok1.handle_key, 'members', 'member', member.pk)
        h1_b = derive_handle(tok1.handle_key, 'members', 'member', member.pk)
        h2 = derive_handle(tok2.handle_key, 'members', 'member', member.pk)

        self.assertEqual(h1_a, h1_b)
        self.assertNotEqual(h1_a, h2)
        self.assertTrue(h1_a.startswith('m_'))
        self.assertEqual(len(h1_a), 14)  # m_ + 12 hex chars
        # Cannot be derived from pk alone (differs from plain SHA-256 of pk)
        naive_hash = hashlib.sha256(f'members.member:{member.pk}'.encode()).hexdigest()[:12]
        self.assertNotEqual(h1_a, f'm_{naive_hash}')
        # Check pk is not literally embedded as prefix/suffix
        self.assertNotEqual(h1_a, f'm_{member.pk}')

    def test_audit_argument_redaction(self):
        summary = sanitize_arguments_for_audit(
            {
                'slug': 'om-oss',
                'email': 'secret@example.org',
                'phone': '+358401234567',
                'bank_account': 'FI2112345600000785',
                'password': 'super-secret-password',
                'content_sv': 'x' * 300,
            }
        )
        self.assertNotIn('secret@example.org', summary)
        self.assertNotIn('+358401234567', summary)
        self.assertNotIn('FI2112345600000785', summary)
        self.assertNotIn('super-secret-password', summary)
        self.assertNotIn('om-oss', summary)
        self.assertEqual(json.loads(summary), {})

    @override_settings(TRUST_CLOUDFLARE_CLIENT_IP=False)
    def test_audit_ip_uses_server_address_by_default(self):
        headers = {'x-forwarded-for': '192.0.2.1', 'x-real-ip': '192.0.2.2', 'cf-connecting-ip': '192.0.2.3'}
        self.assertEqual(get_client_ip_from_headers(headers, '192.0.2.4'), '192.0.2.4')
        self.assertIsNone(get_client_ip_from_headers(headers, 'not-an-address'))

    @override_settings(TRUST_CLOUDFLARE_CLIENT_IP=True)
    def test_audit_ip_accepts_only_valid_cloudflare_address(self):
        headers = {'cf-connecting-ip': '2001:0db8::1'}
        self.assertEqual(get_client_ip_from_headers(headers, '192.0.2.4'), '2001:db8::1')
        self.assertEqual(get_client_ip_from_headers({'cf-connecting-ip': 'unknown'}, '192.0.2.4'), '192.0.2.4')


class PersonalTokenProfileUITests(TestCase):
    def setUp(self):
        self.staff = _make_member(username='staff_user', staff=True)
        self.regular = _make_member(username='regular_user', staff=False)
        self.client = Client()

    def test_non_staff_forbidden_and_unauthenticated_redirected(self):
        url = reverse('agentaccess:tokens')
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('members:login'), resp['Location'])

        self.client.force_login(self.regular)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 403)

    def test_2fa_enrolled_staff_must_have_verified_session(self):
        TOTPDevice.objects.create(user=self.staff, name='default', confirmed=True)
        self.client.force_login(self.staff)
        resp = self.client.get(reverse('agentaccess:tokens'))
        self.assertEqual(resp.status_code, 302)
        self.assertIn(reverse('members:login'), resp['Location'])

    def test_mint_show_once_revoke_and_audit(self):
        self.client.force_login(self.staff)
        url = reverse('agentaccess:tokens')

        # Initial GET starts with nothing ticked and mentions pseudonymization.
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertNotContains(resp, 'checked')
        self.assertContains(resp, 'pseudonymiseras')

        # Mint token
        post_resp = self.client.post(
            url,
            {
                'name': 'Claude Code',
                'ttl_days': 90,
                'scopes': ['read:staticpages', 'write:staticpages'],
            },
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertIn('no-store', post_resp.headers['Cache-Control'])
        token_obj = PersonalToken.objects.get(member=self.staff, name='Claude Code')
        self.assertEqual(token_obj.scope_set, frozenset({'read:staticpages', 'write:staticpages'}))
        self.assertTrue(token_obj.is_active)

        # Shown only in the mint response, never on a subsequent GET.
        self.assertContains(post_resp, f'{token_obj.prefix}.')
        self.assertNotContains(self.client.get(url), f'{token_obj.prefix}.')

        # Mint audited
        self.assertTrue(
            AgentAuditLog.objects.filter(
                personal_token=token_obj,
                action=AgentAuditLog.ACTION_TOKEN_MINT,
                outcome=AgentAuditLog.OUTCOME_OK,
            ).exists()
        )

        # Revoke token
        revoke_resp = self.client.post(reverse('agentaccess:token_revoke', args=[token_obj.pk]))
        self.assertEqual(revoke_resp.status_code, 302)
        token_obj.refresh_from_db()
        self.assertTrue(token_obj.is_revoked)
        self.assertFalse(token_obj.is_active)
        self.assertTrue(
            AgentAuditLog.objects.filter(
                personal_token=token_obj,
                action=AgentAuditLog.ACTION_TOKEN_REVOKE,
                outcome=AgentAuditLog.OUTCOME_OK,
            ).exists()
        )

    @override_settings(MCP_ENABLED=False)
    def test_ships_dark_when_disabled(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse('agentaccess:tokens')).status_code, 404)
        self.assertEqual(self.client.get('/.well-known/oauth-authorization-server').status_code, 404)
        self.assertEqual(self.client.get('/.well-known/oauth-protected-resource/mcp').status_code, 404)
        status, _, _ = _mcp_post({'jsonrpc': '2.0', 'id': 1, 'method': 'server/discover'})
        self.assertEqual(status, 404)


class MCPEndpointAndAdminBridgeTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        cache.clear()
        self.superuser = _make_member(username='su_agent', superuser=True)
        self.editor = _make_member(
            username='editor_agent',
            staff=True,
            permissions=[
                'staticpages.view_staticpage',
                'staticpages.add_staticpage',
                'staticpages.change_staticpage',
                'staticpages.delete_staticpage',
                'ads.view_adurl',
                'ads.add_adurl',
                'ads.change_adurl',
                'ads.delete_adurl',
            ],
        )

    def test_post_only_and_bearer_only_rejects_session_cookie(self):
        status, headers, _ = asyncio.run(
            _call_asgi(
                mcp_application,
                method='GET',
                path='/mcp',
                headers={'host': 'testserver'},
            )
        )
        self.assertEqual(status, 405)
        self.assertEqual(headers.get('allow'), 'POST')

        # Even with a session cookie, missing Bearer token gets 401 with resource_metadata
        status, headers, _ = _mcp_post(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'server/discover'},
            extra_headers={'cookie': 'sessionid=fake-logged-in-session'},
        )
        self.assertEqual(status, 401)
        self.assertIn(
            'resource_metadata="https://testserver/.well-known/oauth-protected-resource/mcp"',
            headers['www-authenticate'],
        )

    def test_failed_success_audit_rolls_back_tool_write(self):
        token, raw_token = PersonalToken.mint(member=self.editor, name='cli', scopes=['write:ads'])

        def fail_success_audit(**kwargs):
            if kwargs['outcome'] == AgentAuditLog.OUTCOME_OK:
                raise RuntimeError('Audit storage unavailable')
            return record_audit_event(**kwargs)

        with (
            patch('agentaccess.mcp_server.record_audit_event', side_effect=fail_success_audit) as audit_write,
            self.assertLogs('date', level='ERROR') as logged,
        ):
            status, _, response = _mcp_post(
                {
                    'jsonrpc': '2.0',
                    'id': 1,
                    'method': 'tools/call',
                    'params': {'name': 'ads_adurl_create', 'arguments': {'data': {'ad_url': 'https://example.test/'}}},
                },
                token=raw_token,
                protocol_version='2025-06-18',
            )

        self.assertEqual(status, 200)
        self.assertTrue(response['result']['isError'])
        self.assertEqual(audit_write.call_args_list[0].kwargs['outcome'], AgentAuditLog.OUTCOME_OK, logged.output)
        self.assertFalse(AdUrl.objects.filter(ad_url='https://example.test/').exists())
        audit = AgentAuditLog.objects.get(personal_token=token)
        self.assertEqual(audit.tool, 'ads_adurl_create')
        self.assertEqual(audit.outcome, AgentAuditLog.OUTCOME_ERROR)

    def test_body_size_cap_returns_413(self):
        _, raw_token = PersonalToken.mint(member=self.editor, name='cli', scopes=['read:staticpages'])
        oversized = b'{"jsonrpc":"2.0","id":1,"method":"tools/list","pad":"' + (b'a' * (260 * 1024)) + b'"}'
        status, _, _ = _mcp_post({}, token=raw_token, raw_body=oversized)
        self.assertEqual(status, 413)

    def test_modern_2026_07_28_discover_and_tools_capability_only(self):
        tok, raw_token = PersonalToken.mint(member=self.editor, name='Claude Code', scopes=['read:staticpages'])
        meta = {
            'io.modelcontextprotocol/protocolVersion': '2026-07-28',
            'io.modelcontextprotocol/clientCapabilities': {},
            'io.modelcontextprotocol/clientInfo': {'name': 'claude-code', 'version': '2.0'},
        }
        status, headers, data = _mcp_post(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'server/discover', 'params': {'_meta': meta}},
            token=raw_token,
            protocol_version='2026-07-28',
        )
        self.assertEqual(status, 200, data)
        self.assertNotIn('mcp-session-id', headers)
        result = data['result']
        self.assertIn('2026-07-28', result['supportedVersions'])
        caps = result['capabilities']
        self.assertIn('tools', caps)
        self.assertNotIn('resources', caps)
        self.assertNotIn('prompts', caps)
        tok.refresh_from_db()
        self.assertIsNotNone(tok.last_used_at)

        # Also exercise stateless 2026-07-28 tools/list without initialize
        status, headers, list_data = _mcp_post(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {'_meta': meta}},
            token=raw_token,
            protocol_version='2026-07-28',
        )
        self.assertEqual(status, 200, list_data)
        self.assertNotIn('mcp-session-id', headers)
        tool_names = [t['name'] for t in list_data['result']['tools']]
        self.assertIn('staticpages_staticpage_list', tool_names)

    def test_2025_era_client_initialize_and_tools_list(self):
        _, raw_token = PersonalToken.mint(member=self.editor, name='Legacy Client', scopes=['read:staticpages'])
        status, _, init_data = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 1,
                'method': 'initialize',
                'params': {
                    'protocolVersion': '2025-06-18',
                    'capabilities': {},
                    'clientInfo': {'name': 'legacy-test', 'version': '1.0'},
                },
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertIn('result', init_data)
        self.assertIn('tools', init_data['result']['capabilities'])

        status, _, list_data = _mcp_post(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        tool_names = [t['name'] for t in list_data['result']['tools']]
        self.assertIn('staticpages_staticpage_list', tool_names)
        self.assertIn('staticpages_staticpage_get', tool_names)
        # Member does NOT have write:staticpages scope on token, nor news permissions
        self.assertNotIn('staticpages_staticpage_create', tool_names)
        self.assertNotIn('news_post_list', tool_names)
        # Verify annotations & outputSchema present on every advertised tool
        for tool in list_data['result']['tools']:
            self.assertIn('outputSchema', tool)
            self.assertIn('annotations', tool)
            self.assertTrue(tool['annotations']['readOnlyHint'])

    def test_staticpages_create_update_delete_logentry_and_step_up(self):
        _, rw_token = PersonalToken.mint(
            member=self.editor,
            name='Claude Code',
            scopes=['read:staticpages', 'write:staticpages'],
        )
        # Create a page with enabled languages
        status, _, resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 10,
                'method': 'tools/call',
                'params': {
                    'name': 'staticpages_staticpage_create',
                    'arguments': {
                        'slug': 'mcp-test-page',
                        'title_sv': 'Svensk titel',
                        'title_en': 'English title',
                        'content_sv': '<p>Hej världen</p>',
                        'content_en': '<p>Hello world</p>',
                        'members_only': False,
                    },
                },
            },
            token=rw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        result = resp['result']
        self.assertFalse(result['isError'])
        structured = result['structuredContent']
        self.assertEqual(structured['slug'], 'mcp-test-page')
        self.assertEqual(structured['action'], 'created')
        self.assertNotIn('content_sv', structured)  # write returns changed fields + id, not whole record

        # Verify page appears on the public site!
        web_client = Client()
        public_resp = web_client.get('/pages/mcp-test-page/')
        self.assertEqual(public_resp.status_code, 200)
        self.assertContains(public_resp, 'Svensk titel')

        # Update page via slug and verify LogEntry attributes member + client name
        status, _, upd_resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 11,
                'method': 'tools/call',
                'params': {
                    'name': 'staticpages_staticpage_update',
                    'arguments': {
                        'slug': 'mcp-test-page',
                        'title_en': 'Updated English title',
                    },
                },
            },
            token=rw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertFalse(upd_resp['result']['isError'])
        page = StaticPage.objects.get(slug='mcp-test-page')
        self.assertEqual(page.title_en, 'Updated English title')
        self.assertIsNotNone(page.modified_time)

        ct = ContentType.objects.get_for_model(StaticPage)
        entries = list(LogEntry.objects.filter(content_type=ct, object_id=str(page.pk)).order_by('action_time'))
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0].user_id, self.editor.pk)
        self.assertIn('Claude Code', entries[0].change_message)
        self.assertIn('Claude Code', entries[1].change_message)

        # Validation error parity: duplicate slug fails with validation_failed
        status, _, bad_resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 12,
                'method': 'tools/call',
                'params': {
                    'name': 'staticpages_staticpage_create',
                    'arguments': {
                        'slug': 'mcp-test-page',
                        'title_sv': 'Duplicate',
                    },
                },
            },
            token=rw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertTrue(bad_resp['result']['isError'])
        self.assertEqual(bad_resp['result']['structuredContent']['error']['code'], 'validation_failed')
        self.assertIn('slug', bad_resp['result']['structuredContent']['error']['details']['errors'])

        # Delete without delete:staticpages returns HTTP 403 insufficient_scope with WWW-Authenticate!
        status, headers, del_err = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 13,
                'method': 'tools/call',
                'params': {
                    'name': 'staticpages_staticpage_delete',
                    'arguments': {'id': page.pk},
                },
            },
            token=rw_token,
            protocol_version='2026-07-28',
        )
        self.assertEqual(status, 403)
        self.assertIn('error="insufficient_scope"', headers['www-authenticate'])
        self.assertIn('scope="delete:staticpages"', headers['www-authenticate'])
        self.assertEqual(del_err['error']['code'], 'insufficient_scope')
        self.assertTrue(StaticPage.objects.filter(pk=page.pk).exists())

        # Delete WITH delete:staticpages succeeds!
        _, del_token = PersonalToken.mint(member=self.editor, name='Cleanup Agent', scopes=['delete:staticpages'])
        status, _, del_ok = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 14,
                'method': 'tools/call',
                'params': {
                    'name': 'staticpages_staticpage_delete',
                    'arguments': {'id': page.pk},
                },
            },
            token=del_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertFalse(del_ok['result']['isError'])
        self.assertTrue(del_ok['result']['structuredContent']['deleted'])
        self.assertFalse(StaticPage.objects.filter(pk=page.pk).exists())

    def test_generic_crud_on_non_inline_model(self):
        _, raw_token = PersonalToken.mint(
            member=self.editor,
            name='Ads Bot',
            scopes=['read:ads', 'write:ads', 'delete:ads'],
        )
        # Create AdUrl
        status, _, create_resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 20,
                'method': 'tools/call',
                'params': {
                    'name': 'ads_adurl_create',
                    'arguments': {
                        'data': {'ad_url': 'https://example.com/banner.png', 'company_url': 'https://example.com'}
                    },
                },
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertFalse(create_resp['result']['isError'])
        ad_id = create_resp['result']['structuredContent']['id']
        self.assertTrue(AdUrl.objects.filter(pk=ad_id).exists())

        # Invalid URL fails with validation_failed
        status, _, bad = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 21,
                'method': 'tools/call',
                'params': {
                    'name': 'ads_adurl_update',
                    'arguments': {'id': ad_id, 'data': {'ad_url': 'not-a-url'}},
                },
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertTrue(bad['result']['isError'])
        self.assertEqual(bad['result']['structuredContent']['error']['code'], 'validation_failed')

    def test_live_permission_deactivation_staff_group_and_revocation_enforcement(self):
        tok, raw_token = PersonalToken.mint(
            member=self.editor,
            name='Live Check',
            scopes=['read:staticpages', 'read:news'],
        )
        # Member lacks news.view_post -> absent from tools/list and fails tools/call
        status, _, list_resp = _mcp_post(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        names = [t['name'] for t in list_resp['result']['tools']]
        self.assertIn('staticpages_staticpage_list', names)
        self.assertNotIn('news_post_list', names)

        status, _, call_resp = _mcp_post(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'news_post_list', 'arguments': {}}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertTrue(call_resp['result']['isError'])
        self.assertEqual(call_resp['result']['structuredContent']['error']['code'], 'permission_denied')

        # Remove both view_staticpage and change_staticpage (Django's has_view_permission
        # grants view when change is held) between calls -> immediate permission_denied.
        perms = Permission.objects.filter(
            content_type__app_label='staticpages',
            codename__in=['view_staticpage', 'change_staticpage'],
        )
        self.editor.user_permissions.remove(*perms)
        status, _, call_resp2 = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 3,
                'method': 'tools/call',
                'params': {'name': 'staticpages_staticpage_list', 'arguments': {}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertTrue(call_resp2['result']['isError'])
        self.assertEqual(call_resp2['result']['structuredContent']['error']['code'], 'permission_denied')

        # Remove from staff group -> immediate 401
        self.editor.groups.clear()
        status, _, _ = _mcp_post(
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

        # Re-add to staff group, then deactivate member -> immediate 401
        group = Group.objects.get(name='styrelse')
        self.editor.groups.add(group)
        self.editor.is_active = False
        self.editor.save(update_fields=['is_active'])
        status, _, _ = _mcp_post(
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

        # Reactivate member, then revoke token -> immediate 401
        self.editor.is_active = True
        self.editor.save(update_fields=['is_active'])
        tok.revoke()
        status, _, _ = _mcp_post(
            {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

    def test_members_pseudonymization_mapping_page_and_curated_actions(self):
        target = _make_member(
            username='private_member',
            email='private.person@abo.fi',
            first_name='Hemlig',
            last_name='Person',
            staff=False,
        )
        claim = ExpenseClaim.objects.create(
            recipient_name='Hemlig Person',
            description='Kaffe till mötet',
            amount=Decimal('19.50'),
            payment_method=ExpenseClaim.PAYMENT_CASH,
            submitted_by=target,
        )
        tok, raw_token = PersonalToken.mint(
            member=self.superuser,
            name='Board Assistant',
            scopes=['read:members', 'write:members', 'read:expenses'],
        )
        status, _, resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 30,
                'method': 'tools/call',
                'params': {'name': 'members_member_list', 'arguments': {}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        raw_json = json.dumps(resp)
        for pii in ('private.person@abo.fi', 'Hemlig', 'Person', 'private_member', '+358401234567', 'Hemgatan 1'):
            self.assertNotIn(pii, raw_json)

        expected_handle = derive_handle(tok.handle_key, 'members', 'member', target.pk)
        items = resp['result']['structuredContent']['items']
        matching = [item for item in items if item['handle'] == expected_handle]
        self.assertEqual(len(matching), 1)
        self.assertEqual(
            set(matching[0].keys()),
            {
                'handle',
                'membership_type',
                'is_active',
                'has_active_subscription',
                'groups',
                'year_of_admission',
                'archive_access_eligible',
            },
        )

        # Expense claim listing omits recipient_name, description, bank_account, and uses handle
        status, _, exp_resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 31,
                'method': 'tools/call',
                'params': {'name': 'expenses_expenseclaim_list', 'arguments': {}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        exp_json = json.dumps(exp_resp)
        self.assertNotIn('Hemlig Person', exp_json)
        self.assertNotIn('Kaffe till mötet', exp_json)
        exp_item = exp_resp['result']['structuredContent']['items'][0]
        self.assertEqual(exp_item['id'], claim.pk)
        self.assertEqual(exp_item['submitted_by_handle'], expected_handle)
        self.assertEqual(exp_item['amount'], '19.50')

        # Mapping page resolves handle to member name for token owner, but hides it from other staff
        owner_client = Client()
        owner_client.force_login(self.superuser)
        map_resp = owner_client.get(reverse('agentaccess:handles'), {'q': expected_handle})
        self.assertEqual(map_resp.status_code, 200)
        self.assertContains(map_resp, expected_handle)
        self.assertContains(map_resp, 'Hemlig Person')

        other_client = Client()
        other_client.force_login(self.editor)
        other_map = other_client.get(reverse('agentaccess:handles'), {'q': expected_handle})
        self.assertEqual(other_map.status_code, 200)
        self.assertNotContains(other_map, 'Hemlig Person')

        # Curated member_deactivate & member_activate by handle
        status, _, deact_resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 32,
                'method': 'tools/call',
                'params': {'name': 'member_deactivate', 'arguments': {'handle': expected_handle}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertFalse(deact_resp['result']['isError'])
        target.refresh_from_db()
        self.assertFalse(target.is_active)

        status, _, act_resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 33,
                'method': 'tools/call',
                'params': {'name': 'member_activate', 'arguments': {'handle': expected_handle}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        self.assertFalse(act_resp['result']['isError'])
        target.refresh_from_db()
        self.assertTrue(target.is_active)

        # Audit log stores the handle ONLY, never raw member PK or PII
        audit_row = AgentAuditLog.objects.filter(tool='member_deactivate').latest('created_at')
        self.assertEqual(audit_row.object_pk, expected_handle)
        self.assertNotIn('Hemlig', audit_row.argument_summary)
        self.assertTrue(TokenHandleMapping.objects.filter(personal_token=tok, handle=expected_handle).exists())

    @override_settings(MCP_RATE_LIMIT_PER_MINUTE=2)
    def test_rate_limiting_per_token(self):
        _, raw_token = PersonalToken.mint(member=self.editor, name='Fast Client', scopes=['read:staticpages'])
        for idx in range(2):
            status, _, _ = _mcp_post(
                {'jsonrpc': '2.0', 'id': idx + 1, 'method': 'tools/list', 'params': {}},
                token=raw_token,
                protocol_version='2025-06-18',
            )
            self.assertEqual(status, 200)

        status, headers, err_body = _mcp_post(
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 429)
        self.assertIn('retry-after', headers)
        self.assertEqual(err_body['error']['code'], 'rate_limited')
        self.assertTrue(AgentAuditLog.objects.filter(outcome=AgentAuditLog.OUTCOME_RATE_LIMITED).exists())

    def test_audit_log_admin_is_read_only(self):
        audit_admin = admin.site._registry[AgentAuditLog]
        from .admin_bridge import build_synthetic_request

        req = build_synthetic_request(self.superuser)
        self.assertFalse(audit_admin.has_add_permission(req))
        self.assertFalse(audit_admin.has_change_permission(req))
        self.assertFalse(audit_admin.has_delete_permission(req))

    def test_spoofed_mcp_headers_cannot_bypass_step_up_or_forge_discover_audit(self):
        _, raw_token = PersonalToken.mint(member=self.editor, name='Header Spoof Test', scopes=['read:staticpages'])
        # 2025-era body calls delete (out of scope), while spoofed headers claim read list tool
        status, headers, body = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 70,
                'method': 'tools/call',
                'params': {'name': 'staticpages_staticpage_delete', 'arguments': {'id': 1}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
            extra_headers={
                'mcp-method': 'tools/call',
                'mcp-name': 'staticpages_staticpage_list',
            },
        )
        self.assertEqual(status, 403)
        self.assertIn('error="insufficient_scope"', headers['www-authenticate'])
        self.assertIn('scope="delete:staticpages"', headers['www-authenticate'])
        self.assertEqual(body['error']['code'], 'insufficient_scope')

        # Spoofed Mcp-Method: server/discover header on a tools/list body must not log a discover event
        AgentAuditLog.objects.filter(action=AgentAuditLog.ACTION_DISCOVER).delete()
        status, _, _ = _mcp_post(
            {'jsonrpc': '2.0', 'id': 71, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
            extra_headers={'mcp-method': 'server/discover'},
        )
        self.assertEqual(status, 200)
        self.assertFalse(AgentAuditLog.objects.filter(action=AgentAuditLog.ACTION_DISCOVER).exists())

    def test_mcp_resource_url_system_check_rejects_non_canonical_urls(self):
        from .checks import check_mcp_configuration

        for bad_url, expected_id in (
            ('', 'agentaccess.E001'),
            ('https://example.org/mcp/', 'agentaccess.E003'),
            ('https://example.org/mcp?x=1', 'agentaccess.E002'),
            ('https://example.org/mcp#frag', 'agentaccess.E002'),
            ('https://user@example.org/mcp', 'agentaccess.E002'),
        ):
            with (
                self.subTest(bad_url=bad_url),
                override_settings(MCP_ENABLED=True, MCP_RESOURCE_URL=bad_url, DEBUG=False),
            ):
                errors = check_mcp_configuration(None)
                self.assertEqual([err.id for err in errors], [expected_id])

    def test_cursor_pagination_caps_at_50_and_walks_pages(self):
        for i in range(55):
            AdUrl.objects.create(ad_url=f'https://example.com/ad-{i}.png', company_url=f'https://example.com/{i}')
        _, raw_token = PersonalToken.mint(member=self.editor, name='Pager', scopes=['read:ads'])
        status, _, page1 = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 40,
                'method': 'tools/call',
                'params': {'name': 'ads_adurl_list', 'arguments': {'limit': 100}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        sc1 = page1['result']['structuredContent']
        self.assertEqual(sc1['count'], 50)
        self.assertIsNotNone(sc1['next_cursor'])

        status, _, page2 = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 41,
                'method': 'tools/call',
                'params': {'name': 'ads_adurl_list', 'arguments': {'cursor': sc1['next_cursor']}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        sc2 = page2['result']['structuredContent']
        self.assertEqual(sc2['count'], 5)
        self.assertIsNone(sc2['next_cursor'])

    @override_settings(
        MEMBER_ADMIN_RESTRICTED_GROUP='limited_staff',
        MEMBER_ADMIN_RESTRICTED_MEMBERSHIP_TYPE='Gulnäbb',
    )
    def test_restricted_member_admin_queryset_applies_over_mcp(self):
        freshman_type, _ = MembershipType.objects.get_or_create(name='Gulnäbb', defaults={'permission_profile': 1})
        ordinary_type, _ = MembershipType.objects.get_or_create(name='Ordinarie', defaults={'permission_profile': 2})
        gulis = _make_member(username='gulis_one', staff=False, membership_type=freshman_type)
        ordinary = _make_member(username='ordinary_one', staff=False, membership_type=ordinary_type)

        restricted_staff = _make_member(
            username='restricted_viewer',
            staff=True,
            membership_type=ordinary_type,
            permissions=['members.view_member'],
        )
        restricted_group, _ = Group.objects.get_or_create(name='limited_staff')
        restricted_staff.groups.add(restricted_group)

        tok, raw_token = PersonalToken.mint(member=restricted_staff, name='Restricted', scopes=['read:members'])
        status, _, resp = _mcp_post(
            {
                'jsonrpc': '2.0',
                'id': 50,
                'method': 'tools/call',
                'params': {'name': 'members_member_list', 'arguments': {}},
            },
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        handles = {item['handle'] for item in resp['result']['structuredContent']['items']}
        self.assertIn(derive_handle(tok.handle_key, 'members', 'member', gulis.pk), handles)
        self.assertNotIn(derive_handle(tok.handle_key, 'members', 'member', ordinary.pk), handles)


class OAuth2FlowAndMetadataTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        cache.clear()
        self.staff = _make_member(
            username='oauth_staff',
            staff=True,
            permissions=['staticpages.view_staticpage', 'staticpages.change_staticpage'],
        )
        self.client = Client()

    def test_discovery_metadata_endpoints(self):
        as_resp = self.client.get('/.well-known/oauth-authorization-server')
        self.assertEqual(as_resp.status_code, 200)
        as_meta = as_resp.json()
        self.assertEqual(as_meta['issuer'], 'https://testserver')
        self.assertEqual(as_meta['code_challenge_methods_supported'], ['S256'])
        self.assertTrue(as_meta['client_id_metadata_document_supported'])
        self.assertTrue(as_meta['authorization_response_iss_parameter_supported'])
        self.assertIn('registration_endpoint', as_meta)
        self.assertIn('read:staticpages', as_meta['scopes_supported'])

        rs_resp = self.client.get('/.well-known/oauth-protected-resource/mcp')
        self.assertEqual(rs_resp.status_code, 200)
        rs_meta = rs_resp.json()
        self.assertEqual(rs_meta['resource'], 'https://testserver/mcp')
        self.assertEqual(rs_meta['authorization_servers'], ['https://testserver'])
        self.assertEqual(rs_meta['bearer_methods_supported'], ['header'])

    def test_full_dcr_pkce_consent_scope_reduction_and_audience_binding(self):
        # 1. Dynamic Client Registration (RFC 7591)
        dcr_resp = self.client.post(
            '/o/register/',
            data=json.dumps(
                {
                    'client_name': 'Hosted MCP Connector',
                    'redirect_uris': ['https://connector.example.com/callback'],
                    'grant_types': ['authorization_code', 'refresh_token'],
                    'response_types': ['code'],
                    'token_endpoint_auth_method': 'none',
                }
            ),
            content_type='application/json',
        )
        self.assertEqual(dcr_resp.status_code, 201, dcr_resp.content)
        client_id = dcr_resp.json()['client_id']

        # 2. PKCE S256 challenge
        code_verifier = 'dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk-test-verifier-123456'
        digest = hashlib.sha256(code_verifier.encode('ascii')).digest()
        code_challenge = base64.urlsafe_b64encode(digest).rstrip(b'=').decode('ascii')

        self.client.force_login(self.staff)

        # Wrong resource indicator is rejected with invalid_target
        bad_params = urlencode(
            {
                'response_type': 'code',
                'client_id': client_id,
                'redirect_uri': 'https://connector.example.com/callback',
                'scope': 'read:staticpages write:staticpages',
                'state': 'state-bad',
                'code_challenge': code_challenge,
                'code_challenge_method': 'S256',
                'resource': 'https://evil.example.com/mcp',
            }
        )
        bad_auth_resp = self.client.get(f'/o/authorize/?{bad_params}')
        self.assertEqual(bad_auth_resp.status_code, 302)
        self.assertIn('error=invalid_target', bad_auth_resp['Location'])

        # 3. Valid GET consent screen (test under language middleware in English)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = 'en'
        auth_params = urlencode(
            {
                'response_type': 'code',
                'client_id': client_id,
                'redirect_uri': 'https://connector.example.com/callback',
                'scope': 'read:staticpages write:staticpages',
                'state': 'state-123',
                'code_challenge': code_challenge,
                'code_challenge_method': 'S256',
                'resource': 'https://testserver/mcp',
            }
        )
        consent_resp = self.client.get(f'/o/authorize/?{auth_params}')
        self.assertEqual(consent_resp.status_code, 200)
        self.assertContains(consent_resp, 'Hosted MCP Connector')
        self.assertContains(consent_resp, 'read:staticpages')
        self.assertContains(consent_resp, 'write:staticpages')

        # 4. Member unticks write:staticpages and approves ONLY read:staticpages!
        approve_resp = self.client.post(
            '/o/authorize/',
            data={
                'consent_id': consent_resp.context['consent_id'],
                'approved_scopes': ['read:staticpages'],
                'allow': 'true',
            },
        )
        self.assertEqual(approve_resp.status_code, 302, approve_resp.content)
        redirect_parts = urlsplit(approve_resp['Location'])
        query = parse_qs(redirect_parts.query)
        self.assertIn('code', query)
        self.assertEqual(query.get('state'), ['state-123'])
        # RFC 9207 iss parameter present
        self.assertEqual(query.get('iss'), ['https://testserver'])
        auth_code = query['code'][0]

        # 5. Exchange code for access token at /o/token/
        token_resp = self.client.post(
            '/o/token/',
            data={
                'grant_type': 'authorization_code',
                'code': auth_code,
                'redirect_uri': 'https://connector.example.com/callback',
                'client_id': client_id,
                'code_verifier': code_verifier,
                'resource': 'https://testserver/mcp',
            },
        )
        self.assertEqual(token_resp.status_code, 200, token_resp.content)
        token_json = token_resp.json()
        access_token_raw = token_json['access_token']
        self.assertEqual(token_json['scope'], 'read:staticpages')

        # Verify stored AccessToken is audience-bound to https://testserver/mcp
        stored = AccessToken.objects.get(token_checksum=hashlib.sha256(access_token_raw.encode('utf-8')).hexdigest())
        self.assertEqual(stored.resource, ['https://testserver/mcp'])

        # 6. Use OAuth token against /mcp
        status, _, list_resp = _mcp_post(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}},
            token=access_token_raw,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 200)
        tool_names = [t['name'] for t in list_resp['result']['tools']]
        self.assertIn('staticpages_staticpage_list', tool_names)
        self.assertNotIn('staticpages_staticpage_update', tool_names)

        # 7. Token bound to another audience (or empty audience) is rejected on /mcp!
        app = Application.objects.get(client_id=client_id)
        wrong_raw = 'wrong-audience-token-value-12345'
        AccessToken.objects.create(
            user=self.staff,
            application=app,
            token='',
            token_checksum=hashlib.sha256(wrong_raw.encode('utf-8')).hexdigest(),
            expires=timezone.now() + timedelta(hours=1),
            scope='read:staticpages',
            resource=['https://other-association.org/mcp'],
        )
        status, _, _ = _mcp_post(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
            token=wrong_raw,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

    def test_oauth_admin_pages_work_with_fixed_language_admin_site(self):
        superuser = _make_member(username='oauth_admin_su', superuser=True)
        self.client.force_login(superuser)
        for url_name in (
            'admin:oauth2_provider_application_changelist',
            'admin:oauth2_provider_accesstoken_changelist',
            'admin:agentaccess_agentauditlog_changelist',
            'admin:agentaccess_personaltoken_changelist',
        ):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200, url_name)
