from __future__ import annotations

import base64
import hashlib
import json
from datetime import timedelta
from urllib.parse import parse_qs, urlencode, urlsplit

from django.conf import settings
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from agentaccess.auth import token_matches_mcp_resource, verify_bearer_token_sync

from .helpers import make_member, mcp_post

RESOURCE = 'https://testserver/mcp'
CALLBACK = 'https://connector.example/callback'
VERIFIER = 'synthetic-pkce-verifier-for-local-django-tests-123'
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).decode().rstrip('=')
SCOPES = 'read:staticpages write:staticpages'


def _form_post(client, url, fields):
    return client.post(url, urlencode(fields, doseq=True), content_type='application/x-www-form-urlencoded')


def _access_token(raw):
    return AccessToken.objects.get(token_checksum=hashlib.sha256(raw.encode()).hexdigest())


class OAuth2FlowAndMetadataTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        cache.clear()
        self.staff = make_member(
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
        stored = AccessToken.objects.get(token_checksum=hashlib.sha256(access_token_raw.encode()).hexdigest())
        self.assertEqual(stored.resource, ['https://testserver/mcp'])

        # 6. Use OAuth token against /mcp
        status, _, list_resp = mcp_post(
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
            token_checksum=hashlib.sha256(wrong_raw.encode()).hexdigest(),
            expires=timezone.now() + timedelta(hours=1),
            scope='read:staticpages',
            resource=['https://other-association.org/mcp'],
        )
        status, _, _ = mcp_post(
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
            token=wrong_raw,
            protocol_version='2025-06-18',
        )
        self.assertEqual(status, 401)

    def test_oauth_admin_pages_work_with_fixed_language_admin_site(self):
        superuser = make_member(username='oauth_admin_su', superuser=True)
        self.client.force_login(superuser)
        for url_name in (
            'admin:oauth2_provider_application_changelist',
            'admin:oauth2_provider_accesstoken_changelist',
            'admin:agentaccess_agentauditlog_changelist',
            'admin:agentaccess_personaltoken_changelist',
        ):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200, url_name)


class OAuthEndpointTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.staff = make_member(
            username='oauth-test-staff',
            staff=True,
            permissions=['staticpages.view_staticpage', 'staticpages.change_staticpage'],
        )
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

    def test_consent_offers_only_requested_and_grantable_scopes(self):
        change = Permission.objects.get(codename='change_staticpage')
        self.staff.user_permissions.remove(change)
        page = self._consent(scope=f'{SCOPES} read:news')
        self.assertContains(page, 'value="read:staticpages"', count=1)
        self.assertNotContains(page, 'value="write:staticpages"')
        self.assertNotContains(page, 'value="read:news"')

        self.assertEqual(self._decide(page, approved_scopes=SCOPES.split()).status_code, 400)
        # Even a permission added after rendering requires a fresh consent page.
        self.staff.user_permissions.add(change)
        self.assertEqual(self._decide(page, approved_scopes=SCOPES.split()).status_code, 400)
        self.assertFalse(Grant.objects.exists())
        code = self._redirect_params(self._decide(page))['code'][0]
        self.assertEqual(self._exchange(code).json()['scope'], 'read:staticpages')

    def test_consent_rechecks_permissions_when_approved(self):
        page = self._consent()
        self.assertContains(page, 'value="write:staticpages"')
        self.staff.user_permissions.remove(Permission.objects.get(codename='change_staticpage'))
        rejected = self._decide(page, approved_scopes=SCOPES.split())
        self.assertNotContains(rejected, 'value="write:staticpages"', status_code=400)
        self.assertFalse(Grant.objects.exists())
        self.assertIn('code', self._redirect_params(self._decide(page)))

    def test_consent_with_no_grantable_scopes_can_only_be_cancelled(self):
        page = self._consent(scope='write:news')
        self.assertNotContains(page, 'name="allow"')
        self.assertNotContains(page, 'name="approved_scopes"')
        self.assertEqual(self._decide(page, approved_scopes=['write:news']).status_code, 400)
        self.assertEqual(self._redirect_params(self._decide(page, allow=''))['error'], ['access_denied'])
        self.assertFalse(Grant.objects.exists())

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

    def test_code_exchange_rejects_scopes_the_member_can_no_longer_grant(self):
        page = self._consent()
        code = self._redirect_params(self._decide(page, approved_scopes=SCOPES.split()))['code'][0]
        self.staff.user_permissions.remove(Permission.objects.get(codename='change_staticpage'))
        rejected = self._exchange(code)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json()['error'], 'invalid_grant')
        self.assertFalse(AccessToken.objects.exists())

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
