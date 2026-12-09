from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from agentaccess.models import AgentAuditLog, PersonalToken, TokenHandleMapping
from members.models import Member

from .helpers import make_member, mcp_post


class PersonalTokenProfileUITests(TestCase):
    def setUp(self):
        self.staff = make_member(
            username='staff_user',
            staff=True,
            permissions=['staticpages.view_staticpage', 'staticpages.change_staticpage'],
        )
        self.regular = make_member(username='regular_user', staff=False)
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

    def test_read_only_staff_can_only_select_and_mint_read_scope(self):
        self.staff.user_permissions.remove(Permission.objects.get(codename='change_staticpage'))
        self.client.force_login(self.staff)
        url = reverse('agentaccess:tokens')
        page = self.client.get(url)
        self.assertContains(page, 'value="read:staticpages"', count=1)
        for scope in ('write:staticpages', 'delete:staticpages', 'read:news'):
            self.assertNotContains(page, f'value="{scope}"')
            rejected = self.client.post(
                url, {'name': 'Read-only', 'ttl_days': 90, 'scopes': ['read:staticpages', scope]}
            )
            self.assertEqual(rejected.status_code, 400)
            self.assertFalse(PersonalToken.objects.exists())
        minted = self.client.post(url, {'name': 'Read-only', 'ttl_days': 90, 'scopes': ['read:staticpages']})
        self.assertEqual(minted.status_code, 200)
        self.assertEqual(PersonalToken.objects.get().scope_set, {'read:staticpages'})

    def test_staff_without_grantable_scopes_sees_no_creation_form(self):
        self.staff.user_permissions.clear()
        self.client.force_login(self.staff)
        page = self.client.get(reverse('agentaccess:tokens'))
        self.assertContains(page, 'Ditt konto har inga behörighetsområden')
        self.assertNotContains(page, 'name="scopes"')
        self.assertNotContains(page, 'name="ttl_days"')

    def test_personal_token_defaults_to_ten_days(self):
        self.client.force_login(self.staff)
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = 'en'
        page = self.client.get(reverse('agentaccess:tokens'))
        self.assertContains(page, 'Default is 10 days, maximum 365 days.')
        self.assertIn('value="10"', str(page.context['form']['ttl_days']))

        token, _ = PersonalToken.mint(member=self.staff, name='Default expiry', scopes=['read:staticpages'])
        self.assertAlmostEqual(
            (token.expires_at - token.created_at).total_seconds(), timedelta(days=10).total_seconds(), delta=1
        )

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
        status, _, _ = mcp_post({'jsonrpc': '2.0', 'id': 1, 'method': 'server/discover'})
        self.assertEqual(status, 404)


class ProfileCredentialTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = Member.objects.create_user(
            username='profile-test-staff', email='staff@example.test', is_active=True
        )
        cls.staff.groups.add(Group.objects.get_or_create(name=settings.STAFF_GROUPS[0])[0])
        cls.target = Member.objects.create_user(username='profile-test-target', email='target@example.test')

    def setUp(self):
        self.client.force_login(self.staff)

    def test_pat_is_shown_only_in_no_store_post_response(self):
        self.staff.user_permissions.add(Permission.objects.get(codename='view_staticpage'))
        url = reverse('agentaccess:tokens')
        minted = self.client.post(url, {'name': 'Synthetic PAT', 'ttl_days': 90, 'scopes': ['read:staticpages']})
        self.assertEqual(minted.status_code, 200)
        raw = minted.context['minted_token']
        self.assertContains(minted, raw)
        self.assertIn('no-store', minted['Cache-Control'])
        self.assertIsNotNone(PersonalToken.verify_raw_token(raw))
        self.assertNotIn(raw, str(dict(self.client.session)))
        self.assertNotContains(self.client.get(url), raw)

    def test_handle_name_requires_current_member_admin_queryset_and_object_permission(self):
        personal, _ = PersonalToken.mint(member=self.staff, name='Synthetic handle owner', scopes=['read:members'])
        mapping = TokenHandleMapping.objects.create(
            member=self.staff,
            personal_token=personal,
            handle='m_synthetic',
            target_app_label='members',
            target_model_name='member',
            target_pk=str(self.target.pk),
            target_member=self.target,
        )
        url = reverse('agentaccess:handles')
        denied = self.client.get(url)
        self.assertContains(denied, mapping.handle)
        self.assertNotContains(denied, self.target.username)
        self.assertNotContains(denied, f'#{self.target.pk}')
        permission = Permission.objects.get(content_type__app_label='members', codename='view_member')
        self.staff.user_permissions.add(permission)
        self.assertContains(self.client.get(url), self.target.username)
        member_admin = admin.site.get_model_admin(Member)
        with patch.object(member_admin, 'get_queryset', return_value=Member.objects.none()):
            self.assertNotContains(self.client.get(url), self.target.username)
        with patch.object(member_admin, 'has_view_permission', return_value=False) as object_permission:
            self.assertNotContains(self.client.get(url), self.target.username)
        self.assertEqual(object_permission.call_args.args[1], self.target)
