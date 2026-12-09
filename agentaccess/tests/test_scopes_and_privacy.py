from __future__ import annotations

import hashlib
import json

from django.test import TestCase, override_settings

from agentaccess.admin_bridge import build_all_tool_specs
from agentaccess.audit import get_client_ip_from_headers
from agentaccess.bridge.schemas import grantable_scopes_for_member
from agentaccess.models import PersonalToken
from agentaccess.privacy import derive_handle, sanitize_arguments_for_audit
from agentaccess.scopes import get_all_scope_descriptions, get_exposed_app_labels, parse_scope

from .helpers import make_member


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

    @override_settings(BOOKING_ENABLED=False, EXPENSES_ENABLED=False)
    def test_disabled_app_capabilities_have_no_mcp_scopes_or_tools(self):
        staff = make_member(username='capability_admin', superuser=True)
        for scope in ('read:booking', 'read:expenses'):
            self.assertIsNone(parse_scope(scope))
            self.assertNotIn(scope, get_all_scope_descriptions())
            self.assertNotIn(scope, grantable_scopes_for_member(staff))
        self.assertFalse(any(spec.app_label in {'booking', 'expenses'} for spec in build_all_tool_specs().values()))

    def test_grantable_scopes_require_a_supported_tool_for_the_permission(self):
        staff = make_member(
            username='limited_tools',
            staff=True,
            permissions=['gallery.change_album', 'gallery.delete_album', 'members.change_member'],
        )
        # Album has inlines, so change permission implies view but neither generic write nor delete.
        # Members have a curated write tool even without generic write support.
        self.assertEqual(grantable_scopes_for_member(staff), {'read:gallery', 'read:members', 'write:members'})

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
        member = make_member(username='handle_subject', first_name='Secret', last_name='Person')
        owner = make_member(username='handle_owner', superuser=True)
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
