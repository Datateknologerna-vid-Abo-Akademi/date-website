from __future__ import annotations

import base64
import hashlib
from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.contrib import admin
from django.contrib.auth.models import Group, Permission
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from members.models import Member

from .auth import token_matches_mcp_resource, verify_bearer_token_sync
from .models import PersonalToken, TokenHandleMapping

RESOURCE = 'https://testserver/mcp'
CALLBACK = 'https://connector.example/callback'
VERIFIER = 'synthetic-pkce-verifier-for-local-django-tests-123'
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip('=')
SCOPES = 'read:staticpages write:staticpages'


def _form_post(client, url, fields):
    return client.post(url, urlencode(fields, doseq=True), content_type='application/x-www-form-urlencoded')


def _access_token(raw):
    return AccessToken.objects.get(token_checksum=hashlib.sha256(raw.encode()).hexdigest())


class OAuthEndpointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = Member.objects.create_user(
            username='oauth-test-staff', email='oauth-staff@example.test', is_active=True
        )
        cls.staff.groups.add(Group.objects.get_or_create(name=settings.STAFF_GROUPS[0])[0])
        cls.app = Application.objects.create(
            name='Test connector',
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=CALLBACK,
        )

    def setUp(self):
        self.browser = Client(enforce_csrf_checks=True)
        self.browser.force_login(self.staff)
        self.machine = Client(enforce_csrf_checks=True)
        self.authorize_url = reverse('oauth2_provider:authorize')
        self.token_url = reverse('oauth2_provider:token')

    def _consent(self, **overrides):
        return self.browser.get(
            self.authorize_url,
            {
                'client_id': self.app.client_id,
                'response_type': 'code',
                'redirect_uri': CALLBACK,
                'scope': SCOPES,
                'state': 'synthetic-state',
                'code_challenge': CHALLENGE,
                'code_challenge_method': 'S256',
                **overrides,
            },
        )

    def _decide(self, page, **overrides):
        return self.browser.post(
            self.authorize_url,
            {
                'consent_id': page.context['consent_id'],
                'allow': 'true',
                'approved_scopes': ['read:staticpages'],
                'csrfmiddlewaretoken': self.browser.cookies[settings.CSRF_COOKIE_NAME].value,
                **overrides,
            },
        )

    def _exchange(self, code, **overrides):
        return _form_post(
            self.machine,
            self.token_url,
            {
                'grant_type': 'authorization_code',
                'client_id': self.app.client_id,
                'redirect_uri': CALLBACK,
                'code': code,
                'code_verifier': VERIFIER,
                **overrides,
            },
        )

    def _refresh(self, refresh, **overrides):
        return _form_post(
            self.machine,
            self.token_url,
            {'grant_type': 'refresh_token', 'client_id': self.app.client_id, 'refresh_token': refresh, **overrides},
        )

    def _redirect_params(self, response):
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response['Location'].startswith(f'{CALLBACK}?'))
        return parse_qs(urlsplit(response['Location']).query)

    def _approve(self, **overrides):
        consent = self._consent(**overrides)
        self.assertEqual(consent.status_code, 200)
        return self._redirect_params(self._decide(consent))['code'][0]

    def test_machine_registration_management_and_revocation_work_without_csrf(self):
        response = self.machine.post(
            reverse('oauth2_provider:dcr-register'),
            {
                'client_name': 'Synthetic registration',
                'redirect_uris': [CALLBACK],
                'grant_types': ['authorization_code', 'refresh_token'],
                'response_types': ['code'],
                'token_endpoint_auth_method': 'none',
            },
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 201)
        registration = response.json()
        management = reverse('oauth2_provider:dcr-register-management', args=[registration['client_id']])
        self.assertEqual(self.machine.delete(management).status_code, 401)
        authenticated = self.machine.delete(
            management, headers={'Authorization': f'Bearer {registration["registration_access_token"]}'}
        )
        self.assertEqual(authenticated.status_code, 204)

        issued = self._exchange(self._approve()).json()
        access = _access_token(issued['access_token'])
        linked_refresh = RefreshToken.objects.get(access_token=access)
        response = _form_post(
            self.machine,
            reverse('oauth2_provider:revoke-token'),
            {'client_id': self.app.client_id, 'token': issued['access_token']},
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(AccessToken.objects.filter(pk=access.pk).exists())
        linked_refresh.refresh_from_db()
        self.assertIsNotNone(linked_refresh.revoked)

    def test_consent_is_required_and_only_approved_scopes_are_issued(self):
        self.app.skip_authorization = True
        self.app.save(update_fields=['skip_authorization'])
        AccessToken.objects.create(
            application=self.app,
            user=self.staff,
            token='synthetic-current-access',  # noqa: S106 (test fixture)
            scope=SCOPES,
            resource=[RESOURCE],
            expires=timezone.now() + timedelta(hours=1),
        )
        page = self._consent(approval_prompt='auto')
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, 'write:staticpages')
        self.assertFalse(Grant.objects.exists())
        self.assertEqual(
            self.browser.post(self.authorize_url, {'consent_id': page.context['consent_id']}).status_code, 403
        )
        self.assertEqual(self._decide(page, consent_id='').status_code, 400)
        self.assertEqual(self._decide(page, approved_scopes=[]).status_code, 400)
        self.assertFalse(Grant.objects.exists())
        params = self._redirect_params(self._decide(page))
        self.assertEqual(params['state'], ['synthetic-state'])
        self.assertEqual(params['iss'], ['https://testserver'])
        self.assertEqual(self._decide(page).status_code, 400)
        grant = Grant.objects.get(code=params['code'][0])
        self.assertEqual(grant.scope, 'read:staticpages')
        self.assertEqual(grant.resource, [RESOURCE])

    def test_cancellation_and_unregistered_callback_do_not_issue_a_code(self):
        page = self._consent()
        self.assertEqual(self._redirect_params(self._decide(page, allow=''))['error'], ['access_denied'])
        rejected = self._consent(redirect_uri='https://unregistered.example/callback')
        self.assertEqual(rejected.status_code, 400)
        self.assertNotIn('Location', rejected)
        self.assertFalse(Grant.objects.exists())

    def test_authorize_requires_exact_resource_values(self):
        for resource in ('', f'{RESOURCE}/', f'{RESOURCE}?q=x', 'https://testserver:wrong/mcp'):
            with self.subTest(resource=resource):
                params = self._redirect_params(self._consent(resource=[resource, RESOURCE]))
                self.assertEqual(params['error'], ['invalid_target'])
                self.assertEqual(params['state'], ['synthetic-state'])
        page = self._consent(resource=[RESOURCE, RESOURCE])
        self.assertEqual(page.status_code, 200)
        params = self._redirect_params(self._decide(page, resource=[RESOURCE, '']))
        self.assertEqual(params['error'], ['invalid_target'])
        self.assertFalse(Grant.objects.exists())

    def test_code_exchange_validates_original_indicators_and_stored_binding(self):
        code = self._approve(resource=[RESOURCE, RESOURCE])
        for values in ([RESOURCE, ''], ['https://testserver:invalid/mcp', RESOURCE]):
            with self.subTest(values=values):
                rejected = self._exchange(code, resource=values)
                self.assertEqual(rejected.status_code, 400)
                self.assertEqual(rejected.json()['error'], 'invalid_target')
        for binding in ([], [RESOURCE, 'https://other.example/mcp']):
            with self.subTest(binding=binding):
                Grant.objects.filter(code=code).update(resource=binding)
                self.assertEqual(self._exchange(code, resource=RESOURCE).json()['error'], 'invalid_target')
        Grant.objects.filter(code=code).update(resource=[RESOURCE])
        valid = self._exchange(code, resource=[RESOURCE, RESOURCE])
        self.assertEqual(valid.status_code, 200)
        raw_access = valid.json()['access_token']
        self.assertEqual(_access_token(raw_access).resource, [RESOURCE])
        self.assertIsNotNone(verify_bearer_token_sync(raw_access))

    def test_refresh_validates_indicators_and_binding_before_rotation(self):
        issued = self._exchange(self._approve()).json()
        access = _access_token(issued['access_token'])
        refresh = RefreshToken.objects.get(access_token=access)
        self.assertEqual(refresh.resource, [RESOURCE])
        presented = issued['refresh_token']
        self.assertEqual(self._refresh(presented, resource=['', RESOURCE]).json()['error'], 'invalid_target')
        RefreshToken.objects.filter(pk=refresh.pk).update(resource=['https://other.example/mcp'])
        self.assertEqual(self._refresh(presented, resource=RESOURCE).json()['error'], 'invalid_target')
        refresh.refresh_from_db()
        self.assertIsNone(refresh.revoked)
        RefreshToken.objects.filter(pk=refresh.pk).update(resource=[RESOURCE])
        rotated = self._refresh(presented)
        self.assertEqual(rotated.status_code, 200)
        self.assertEqual(_access_token(rotated.json()['access_token']).resource, [RESOURCE])

    def test_bearer_audience_rejects_noncanonical_or_partially_matching_binding(self):
        for resources in ([], RESOURCE, [None], [RESOURCE, 'https://other.example/mcp'], [f'{RESOURCE}#']):
            with self.subTest(resources=resources):
                self.assertFalse(token_matches_mcp_resource(resources))
        self.assertTrue(token_matches_mcp_resource([RESOURCE]))

    def test_profile_lists_refreshable_connection_after_access_expiry_and_revokes_both(self):
        issued = self._exchange(self._approve()).json()
        access = _access_token(issued['access_token'])
        refresh = RefreshToken.objects.get(access_token=access)
        AccessToken.objects.filter(pk=access.pk).update(expires=timezone.now() - timedelta(hours=1))
        profile = self.browser.get(reverse('agentaccess:tokens'))
        revoke_url = reverse('agentaccess:oauth_token_revoke', args=[access.pk])
        self.assertContains(profile, revoke_url)
        self.assertEqual(
            self.browser.post(
                revoke_url, {'csrfmiddlewaretoken': self.browser.cookies[settings.CSRF_COOKIE_NAME].value}
            ).status_code,
            302,
        )
        self.assertFalse(AccessToken.objects.filter(pk=access.pk).exists())
        refresh.refresh_from_db()
        self.assertIsNotNone(refresh.revoked)
        self.assertEqual(self._refresh(issued['refresh_token']).json()['error'], 'invalid_grant')
        self.assertNotContains(self.browser.get(reverse('agentaccess:tokens')), revoke_url)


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
