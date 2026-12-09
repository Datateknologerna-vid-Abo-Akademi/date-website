from __future__ import annotations

from copy import copy
from secrets import token_urlsafe
from urllib.parse import parse_qs, parse_qsl, urlsplit

from django.conf import settings
from django.http import Http404, HttpResponse, HttpResponseBadRequest, QueryDict
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from oauth2_provider.compat import login_not_required
from oauth2_provider.exceptions import OAuthToolkitError
from oauth2_provider.models import get_application_model, get_grant_model
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauth2_provider.views import (
    AuthorizationView,
    DynamicClientRegistrationManagementView,
    DynamicClientRegistrationView,
    OAuthProtectedResourceMetadataView,
    OAuthServerMetadataView,
    RevokeTokenView,
    TokenView,
)
from oauthlib.oauth2.rfc6749.errors import CustomOAuth2Error, InvalidGrantError

from .audit import get_client_ip_from_django_request, record_audit_event
from .auth import get_mcp_resource_url, token_matches_mcp_resource
from .bridge.schemas import grantable_scopes_for_member
from .models import AgentAuditLog
from .scopes import group_scopes_by_app
from .views import StaffAgentAccessMixin

_CONSENT_SESSION_KEY = 'agentaccess_pending_consents'
_CONSENT_TTL = 600
_MAX_PENDING_CONSENTS = 8


def _mcp_issuer_from_resource() -> str:
    resource_url = get_mcp_resource_url()
    if not resource_url:
        return ''
    parsed = urlsplit(resource_url)
    return f'{parsed.scheme}://{parsed.netloc}'


def _invalid_target(**kwargs):
    return CustomOAuth2Error(
        error='invalid_target',
        description='The resource indicator does not match the canonical MCP resource.',
        **kwargs,
    )


class MCPEnabledDCRPermission:
    """Allow RFC 7591 Dynamic Client Registration only when MCP_ENABLED is True."""

    def has_permission(self, request) -> bool:
        return bool(getattr(settings, 'MCP_ENABLED', False) and get_mcp_resource_url())


class AgentOAuth2Validator(OAuth2Validator):
    """OAuth2Validator enforcing staff ownership and strict RFC 8707 MCP resource binding."""

    def validate_user_match(self, id_token_hint, scopes, claims, request):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            return False
        return super().validate_user_match(id_token_hint, scopes, claims, request)

    def validate_grant_type(self, client_id, grant_type, client, request, *args, **kwargs):
        return grant_type in ('authorization_code', 'refresh_token') and super().validate_grant_type(
            client_id, grant_type, client, request, *args, **kwargs
        )

    def _create_authorization_code(self, request, code, expires=None):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            raise CustomOAuth2Error(error='access_denied', description='Staff account required.', request=request)
        if not token_matches_mcp_resource(request.resource):
            raise _invalid_target(request=request)
        return super()._create_authorization_code(request, code, expires=expires)

    def _check_and_set_request_resource(self, request):
        # OAuthlib exposes only the last resource through request.resource. Check
        # every original value, including explicitly blank and repeated values.
        original_params = parse_qsl(request.uri_query, keep_blank_values=True) + (request.decoded_body or [])
        indicators = [value for key, value in original_params if key == 'resource']
        if indicators and not token_matches_mcp_resource(indicators):
            raise _invalid_target(request=request)

        # Called by DOT after it authenticates the client and validates the
        # grant (including PKCE) or refresh token, before either is consumed.
        if request.grant_type == 'authorization_code':
            grant = get_grant_model().objects.filter(code=request.code, application=request.client).first()
            bound_resources = grant.resource if grant else None
        else:
            refresh = getattr(request, 'refresh_token_instance', None)
            bound_resources = refresh.resource if refresh else None
        if not token_matches_mcp_resource(bound_resources):
            raise _invalid_target(request=request)

        request.resource = [get_mcp_resource_url()]

    def save_bearer_token(self, token, request, *args, **kwargs):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            raise CustomOAuth2Error(error='access_denied', description='Staff account required.', request=request)
        if request.grant_type == 'authorization_code' and not set(request.scopes) <= grantable_scopes_for_member(user):
            raise InvalidGrantError(
                description='Account permissions changed. Authorize the client again.', request=request
            )
        return super().save_bearer_token(token, request, *args, **kwargs)


class MCPEnabledViewMixin:
    """Return 404 on OAuth endpoints whenever MCP_ENABLED is False."""

    @method_decorator(login_not_required)
    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, 'MCP_ENABLED', False):
            raise Http404
        return super().dispatch(request, *args, **kwargs)  # type: ignore[misc]


class AgentOAuthServerMetadataView(MCPEnabledViewMixin, OAuthServerMetadataView):
    """RFC 8414 Authorization Server Metadata anchored to this site's issuer."""


class AgentOAuthProtectedResourceMetadataView(MCPEnabledViewMixin, OAuthProtectedResourceMetadataView):
    """RFC 9728 Protected Resource Metadata for https://<host>/mcp."""

    def get_resource(self, request):
        resource = get_mcp_resource_url()
        if resource:
            return resource
        return super().get_resource(request)

    def get_authorization_servers(self, request):
        issuer = _mcp_issuer_from_resource()
        if issuer:
            return [issuer]
        return super().get_authorization_servers(request)


class AgentTokenView(MCPEnabledViewMixin, TokenView):
    def create_token_response(self, request):
        uri, headers, body, status = super().create_token_response(request)
        # DOT's fallback for errors raised during token validation/storage may
        # supply JSON without the grant handler's usual response headers.
        headers.setdefault('Content-Type', 'application/json')
        headers.setdefault('Cache-Control', 'no-store')
        headers.setdefault('Pragma', 'no-cache')
        return uri, headers, body, status


class AgentRevokeTokenView(MCPEnabledViewMixin, RevokeTokenView):
    pass


class AgentDynamicClientRegistrationView(MCPEnabledViewMixin, DynamicClientRegistrationView):
    pass


class AgentDynamicClientRegistrationManagementView(MCPEnabledViewMixin, DynamicClientRegistrationManagementView):
    pass


@method_decorator([csrf_protect, never_cache], name='dispatch')
class AgentAuthorizationView(StaffAgentAccessMixin, AuthorizationView):
    """Always ask a staff member to approve the validated OAuth request."""

    template_name = 'oauth2_provider/authorize.html'

    def _pending_consents(self, request):
        now = timezone.now().timestamp()
        return {
            key: value for key, value in request.session.get(_CONSENT_SESSION_KEY, {}).items() if value['expires'] > now
        }

    def _validate_consent_request(self, request):
        scopes, credentials = self.validate_authorization_request(request)
        # Only use a redirect URI after the OAuth toolkit has validated it.
        indicators = request.GET.getlist('resource')
        canonical = get_mcp_resource_url()
        if not canonical or (indicators and not token_matches_mcp_resource(indicators)):
            raise OAuthToolkitError(
                error=_invalid_target(state=credentials.get('state')),
                redirect_uri=credentials['redirect_uri'],
            )
        credentials['resource'] = [canonical]
        return scopes, credentials

    def _render_consent(self, application, consent_id, scopes, selected, validation_error=None):
        return self.render_to_response(
            self.get_context_data(
                application=application,
                consent_id=consent_id,
                scope_groups=group_scopes_by_app(scopes),
                available_scopes=scopes,
                selected_scopes=selected,
                mcp_resource_url=get_mcp_resource_url(),
                validation_error=validation_error,
            ),
            status=400 if validation_error else 200,
        )

    def get(self, request, *args, **kwargs):
        # Use the inherited protocol validation, not AuthorizationView.get():
        # it can issue a code without displaying the consent form.
        try:
            scopes, credentials = self._validate_consent_request(request)
        except OAuthToolkitError as error:
            return self.error_response(error, application=None)
        application = get_object_or_404(get_application_model(), client_id=credentials['client_id'])
        prompt = request.GET.get('prompt', '').split()
        if 'none' in prompt:
            return self.error_response(
                OAuthToolkitError(
                    error=CustomOAuth2Error(error='consent_required', state=credentials.get('state')),
                    redirect_uri=credentials['redirect_uri'],
                ),
                application,
            )
        if 'login' in prompt:
            return self.handle_prompt_login()

        offered = grantable_scopes_for_member(request.user).intersection(scopes)
        pending = self._pending_consents(request)
        consent_id = token_urlsafe()
        pending[consent_id] = {
            'expires': timezone.now().timestamp() + _CONSENT_TTL,
            'query': request.GET.urlencode(),
            'member': str(request.user.pk),
            'scopes': sorted(offered),
            'resource': credentials['resource'],
        }
        request.session[_CONSENT_SESSION_KEY] = dict(list(pending.items())[-_MAX_PENDING_CONSENTS:])
        return self._render_consent(application, consent_id, offered, offered)

    def post(self, request, *args, **kwargs):
        consent_id = request.POST.get('consent_id')
        pending = self._pending_consents(request)
        consent = pending.get(consent_id)
        if not consent or consent['member'] != str(request.user.pk):
            return HttpResponseBadRequest()

        # Revalidate the original request, not OAuth parameters supplied by the
        # browser on submission. Only the decision and scope selection are new.
        original = copy(request)
        original.method = 'GET'
        original.META = {**request.META, 'QUERY_STRING': consent['query']}
        original.GET = QueryDict(consent['query'])
        original.POST = QueryDict()
        try:
            scopes, credentials = self._validate_consent_request(original)
        except OAuthToolkitError as error:
            return self.error_response(error, application=None)
        application = get_object_or_404(get_application_model(), client_id=credentials['client_id'])
        indicators = request.GET.getlist('resource') + request.POST.getlist('resource')
        if not token_matches_mcp_resource(consent['resource']) or (
            indicators and not token_matches_mcp_resource(indicators)
        ):
            return self.error_response(
                OAuthToolkitError(
                    error=_invalid_target(state=credentials.get('state')),
                    redirect_uri=credentials['redirect_uri'],
                ),
                application,
            )
        allow = request.POST.getlist('allow') == ['true']
        approved = set(request.POST.getlist('approved_scopes'))
        offered = set(scopes) & set(consent['scopes'])
        if allow:
            offered &= grantable_scopes_for_member(request.user)
        if allow and (not approved or not approved <= offered):
            validation_error = (
                _('Du kan inte ge alla valda behörighetsområden. Välj bland alternativen som visas.')
                if approved
                else _('Välj minst ett behörighetsområde eller klicka på Avbryt.')
            )
            return self._render_consent(application, consent_id, offered, approved & offered, validation_error)

        del pending[consent_id]
        request.session[_CONSENT_SESSION_KEY] = pending
        try:
            uri, headers, body, status = self.create_authorization_response(
                request=original, scopes=' '.join(sorted(approved)), credentials=credentials, allow=allow
            )
        except OAuthToolkitError as error:
            return self.error_response(error, application)
        if not uri:
            return HttpResponse(body or '', status=status, headers=headers)

        redirect = urlsplit(uri)
        query = parse_qs(redirect.query)
        fragment = parse_qs(redirect.fragment)
        if ('code' in query or 'code' in fragment) and not ('error' in query or 'error' in fragment):
            record_audit_event(
                action=AgentAuditLog.ACTION_TOKEN_MINT,
                outcome=AgentAuditLog.OUTCOME_OK,
                member=request.user,
                client_name=credentials['client_id'],
                tool='oauth.authorize',
                app_label='agentaccess',
                model_name='grant',
                arguments={'scopes': sorted(approved)},
                ip_address=get_client_ip_from_django_request(request),
            )
        return self.redirect(uri, application)
