from __future__ import annotations

import json
from decimal import Decimal

from django.contrib.admin.models import LogEntry
from django.contrib.auth.models import Group, Permission
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.test import Client, TransactionTestCase, override_settings
from django.urls import reverse

from ads.models import AdUrl
from agentaccess.models import AgentAuditLog, PersonalToken, TokenHandleMapping
from agentaccess.privacy import derive_handle
from expenses.models import ExpenseClaim
from members.models import MembershipType
from staticpages.models import StaticPage

from .helpers import make_member, mcp_post


class MCPAdminBridgeToolsTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        cache.clear()
        self.superuser = make_member(username='su_agent', superuser=True)
        self.editor = make_member(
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

    def test_staticpages_create_update_delete_logentry_and_step_up(self):
        _, rw_token = PersonalToken.mint(
            member=self.editor,
            name='Claude Code',
            scopes=['read:staticpages', 'write:staticpages'],
        )
        # Create a page with enabled languages
        status, _, resp = mcp_post(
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
        status, _, upd_resp = mcp_post(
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
        status, _, bad_resp = mcp_post(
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
        status, headers, del_err = mcp_post(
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
        status, _, del_ok = mcp_post(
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
        status, _, create_resp = mcp_post(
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
        status, _, bad = mcp_post(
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
        status, _, list_resp = mcp_post(
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        names = [t['name'] for t in list_resp['result']['tools']]
        self.assertIn('staticpages_staticpage_list', names)
        self.assertNotIn('news_post_list', names)

        status, _, call_resp = mcp_post(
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
        status, _, call_resp2 = mcp_post(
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
        status, _, _ = mcp_post(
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
        status, _, _ = mcp_post(
            {'jsonrpc': '2.0', 'id': 5, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

        # Reactivate member, then revoke token -> immediate 401
        self.editor.is_active = True
        self.editor.save(update_fields=['is_active'])
        tok.revoke()
        status, _, _ = mcp_post(
            {'jsonrpc': '2.0', 'id': 6, 'method': 'tools/list', 'params': {}},
            token=raw_token,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

    def test_members_pseudonymization_mapping_page_and_curated_actions(self):
        target = make_member(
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
        status, _, resp = mcp_post(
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
        status, _, exp_resp = mcp_post(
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
        status, _, deact_resp = mcp_post(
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

        status, _, act_resp = mcp_post(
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

    def test_cursor_pagination_caps_at_50_and_walks_pages(self):
        for i in range(55):
            AdUrl.objects.create(ad_url=f'https://example.com/ad-{i}.png', company_url=f'https://example.com/{i}')
        _, raw_token = PersonalToken.mint(member=self.editor, name='Pager', scopes=['read:ads'])
        status, _, page1 = mcp_post(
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

        status, _, page2 = mcp_post(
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
        gulis = make_member(username='gulis_one', staff=False, membership_type=freshman_type)
        ordinary = make_member(username='ordinary_one', staff=False, membership_type=ordinary_type)

        restricted_staff = make_member(
            username='restricted_viewer',
            staff=True,
            membership_type=ordinary_type,
            permissions=['members.view_member'],
        )
        restricted_group, _ = Group.objects.get_or_create(name='limited_staff')
        restricted_staff.groups.add(restricted_group)

        tok, raw_token = PersonalToken.mint(member=restricted_staff, name='Restricted', scopes=['read:members'])
        status, _, resp = mcp_post(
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
