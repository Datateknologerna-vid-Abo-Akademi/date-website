from __future__ import annotations

import asyncio
from unittest.mock import patch

from django.contrib import admin
from django.core.cache import cache
from django.test import TransactionTestCase, override_settings

from ads.models import AdUrl
from agentaccess.admin_bridge import build_synthetic_request
from agentaccess.audit import record_audit_event
from agentaccess.checks import check_mcp_configuration
from agentaccess.models import AgentAuditLog, PersonalToken
from core.asgi import mcp_application

from .helpers import call_asgi, make_member, mcp_post


class MCPProtocolAndSecurityTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        cache.clear()
        self.superuser = make_member(username='su_proto', superuser=True)
        self.editor = make_member(
            username='editor_proto',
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
            call_asgi(
                mcp_application,
                method='GET',
                path='/mcp',
                headers={'host': 'testserver'},
            )
        )
        self.assertEqual(status, 405)
        self.assertEqual(headers.get('allow'), 'POST')

        # Even with a session cookie, missing Bearer token gets 401 with resource_metadata
        status, headers, _ = mcp_post(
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
            status, _, response = mcp_post(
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
        status, _, _ = mcp_post({}, token=raw_token, raw_body=oversized)
        self.assertEqual(status, 413)

    def test_modern_2026_07_28_discover_and_tools_capability_only(self):
        tok, raw_token = PersonalToken.mint(member=self.editor, name='Claude Code', scopes=['read:staticpages'])
        meta = {
            'io.modelcontextprotocol/protocolVersion': '2026-07-28',
            'io.modelcontextprotocol/clientCapabilities': {},
            'io.modelcontextprotocol/clientInfo': {'name': 'claude-code', 'version': '2.0'},
        }
        status, headers, data = mcp_post(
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
        status, headers, list_data = mcp_post(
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
        status, _, init_data = mcp_post(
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

        status, _, list_data = mcp_post(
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

    @override_settings(MCP_RATE_LIMIT_PER_MINUTE=2)
    def test_rate_limiting_per_token(self):
        _, raw_token = PersonalToken.mint(member=self.editor, name='Fast Client', scopes=['read:staticpages'])
        for idx in range(2):
            status, _, _ = mcp_post(
                {'jsonrpc': '2.0', 'id': idx + 1, 'method': 'tools/list', 'params': {}},
                token=raw_token,
                protocol_version='2025-06-18',
            )
            self.assertEqual(status, 200)

        status, headers, err_body = mcp_post(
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
        req = build_synthetic_request(self.superuser)
        self.assertFalse(audit_admin.has_add_permission(req))
        self.assertFalse(audit_admin.has_change_permission(req))
        self.assertFalse(audit_admin.has_delete_permission(req))

    def test_spoofed_mcp_headers_cannot_bypass_step_up_or_forge_discover_audit(self):
        _, raw_token = PersonalToken.mint(member=self.editor, name='Header Spoof Test', scopes=['read:staticpages'])
        # 2025-era body calls delete (out of scope), while spoofed headers claim read list tool
        status, headers, body = mcp_post(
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
        status, _, _ = mcp_post(
            {'jsonrpc': '2.0', 'id': 71, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
            extra_headers={'mcp-method': 'server/discover'},
        )
        self.assertEqual(status, 200)
        self.assertFalse(AgentAuditLog.objects.filter(action=AgentAuditLog.ACTION_DISCOVER).exists())

    def test_mcp_resource_url_system_check_rejects_non_canonical_urls(self):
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
