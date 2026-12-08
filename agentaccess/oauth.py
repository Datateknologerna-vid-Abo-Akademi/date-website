from __future__ import annotations

from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.utils.translation import gettext as _
from oauth2_provider.exceptions import OAuthToolkitError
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
from oauthlib.oauth2.rfc6749.errors import CustomOAuth2Error

from .audit import get_client_ip_from_django_request, record_audit_event
from .auth import get_mcp_resource_url, token_matches_mcp_resource
from .models import AgentAuditLog
from .scopes import group_scopes_by_app, validate_scope_list
from .views import check_staff_session_access


def _mcp_issuer_from_resource() -> str:
    resource_url = get_mcp_resource_url()
    if not resource_url:
        return ''
    parsed = urlsplit(resource_url)
    if parsed.scheme and parsed.netloc:
        return f'{parsed.scheme}://{parsed.netloc}'
    return ''


class MCPEnabledDCRPermission:
    """Allow RFC 7591 Dynamic Client Registration only when MCP_ENABLED is True."""

    def has_permission(self, request) -> bool:
        return bool(getattr(settings, 'MCP_ENABLED', False) and get_mcp_resource_url())


class AgentOAuth2Validator(OAuth2Validator):
    """OAuth2Validator enforcing staff ownership and strict RFC 8707 MCP resource binding."""

    def _enforce_mcp_resource(self, request) -> list[str]:
        resource_url = get_mcp_resource_url()
        if not resource_url:
            raise CustomOAuth2Error(
                error='invalid_target',
                description='MCP resource URL is not configured on this server.',
            )
        requested = getattr(request, 'resource', None)
        if not requested:
            return [resource_url]
        if isinstance(requested, str):
            requested_list = requested.split()
        else:
            requested_list = list(requested)
        if not requested_list:
            return [resource_url]
        for uri in requested_list:
            if not token_matches_mcp_resource([uri]):
                raise CustomOAuth2Error(
                    error='invalid_target',
                    description=f'Resource {uri!r} is not supported by this server.',
                )
        return [resource_url]

    def validate_user_match(self, id_token_hint, scopes, claims, request):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            return False
        return super().validate_user_match(id_token_hint, scopes, claims, request)

    def _create_authorization_code(self, request, code, expires=None):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            raise CustomOAuth2Error(error='access_denied', description='Staff account required.')
        request.resource = self._enforce_mcp_resource(request)
        return super()._create_authorization_code(request, code, expires=expires)

    def _create_access_token(self, expires, request, token, source_refresh_token=None):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            raise CustomOAuth2Error(error='access_denied', description='Staff account required.')
        request.resource = self._enforce_mcp_resource(request)
        return super()._create_access_token(expires, request, token, source_refresh_token=source_refresh_token)

    def _create_refresh_token(self, request, refresh_token_code, access_token, previous_refresh_token):
        request.resource = self._enforce_mcp_resource(request)
        return super()._create_refresh_token(request, refresh_token_code, access_token, previous_refresh_token)

    def save_bearer_token(self, token, request, *args, **kwargs):
        user = getattr(request, 'user', None)
        if user is None or not user.is_active or not user.is_staff:
            raise CustomOAuth2Error(error='access_denied', description='Staff account required.')
        request.resource = self._enforce_mcp_resource(request)
        return super().save_bearer_token(token, request, *args, **kwargs)


class MCPEnabledViewMixin:
    """Return 404 on OAuth endpoints whenever MCP_ENABLED is False."""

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
    pass


class AgentRevokeTokenView(MCPEnabledViewMixin, RevokeTokenView):
    pass


class AgentDynamicClientRegistrationView(MCPEnabledViewMixin, DynamicClientRegistrationView):
    pass


class AgentDynamicClientRegistrationManagementView(MCPEnabledViewMixin, DynamicClientRegistrationManagementView):
    pass


class AgentAuthorizationView(MCPEnabledViewMixin, AuthorizationView):
    """OAuth 2.1 consent view enforcing staff + 2FA and grouped scope reduction."""

    template_name = 'oauth2_provider/authorize.html'

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, 'MCP_ENABLED', False):
            raise Http404
        ok, reason = check_staff_session_access(request)
        if not ok:
            if reason in ('login', 'verify_2fa'):
                return redirect_to_login(request.get_full_path(), login_url=settings.LOGIN_URL)
            raise PermissionDenied
        return super(AuthorizationView, self).dispatch(request, *args, **kwargs)

    def _validate_requested_resources(
        self,
        resource_list: list[str],
        state: str | None,
        redirect_uri: str,
        application,
    ):
        expected = get_mcp_resource_url()
        if not expected:
            error = OAuthToolkitError(
                error=CustomOAuth2Error(
                    error='invalid_target',
                    description='MCP resource URL is not configured.',
                    state=state,
                ),
                redirect_uri=redirect_uri,
            )
            return None, self.error_response(error, application)

        if not resource_list:
            return [expected], None

        for uri in resource_list:
            if not token_matches_mcp_resource([uri]):
                error = OAuthToolkitError(
                    error=CustomOAuth2Error(
                        error='invalid_target',
                        description=f'Unsupported resource indicator: {uri}',
                        state=state,
                    ),
                    redirect_uri=redirect_uri,
                )
                return None, self.error_response(error, application)
        return [expected], None

    def get(self, request, *args, **kwargs):
        resource_list = request.GET.getlist('resource') if 'resource' in request.GET else []
        if resource_list:
            for uri in resource_list:
                if not token_matches_mcp_resource([uri]):
                    # Let parent validate client/redirect first so error redirect is safe.
                    try:
                        _scopes, credentials = self.validate_authorization_request(request)
                    except OAuthToolkitError as auth_error:
                        return self.error_response(auth_error, application=None)
                    target_error = OAuthToolkitError(
                        error=CustomOAuth2Error(
                            error='invalid_target',
                            description=f'Unsupported resource indicator: {uri}',
                            state=credentials.get('state'),
                        ),
                        redirect_uri=credentials['redirect_uri'],
                    )
                    return self.error_response(target_error, application=None)
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scopes = list(context.get('scopes') or [])
        if not scopes and 'form' in context:
            raw_scope = context['form']['scope'].value() or ''
            scopes = raw_scope.split()
        requested_scopes = validate_scope_list(scopes)
        context['scope_groups'] = group_scopes_by_app(requested_scopes)
        context['requested_scopes'] = set(requested_scopes)
        context['mcp_resource_url'] = get_mcp_resource_url()
        return context

    def form_valid(self, form):
        allow = form.cleaned_data.get('allow')
        requested_scopes = set(validate_scope_list((form.cleaned_data.get('scope') or '').split()))

        # Ensure the resource is always bound to this deployment's MCP_RESOURCE_URL.
        resource_raw = (form.cleaned_data.get('resource') or '').strip()
        resource_list = resource_raw.split() if resource_raw else []
        if resource_list and not all(token_matches_mcp_resource([uri]) for uri in resource_list):
            form.add_error(None, _('Ogiltig målresurs för denna MCP-server.'))
            return self.form_invalid(form)
        form.cleaned_data['resource'] = get_mcp_resource_url()

        if allow:
            # Allow the member to untick any subset of the requested scopes, never escalate.
            if self.request.POST.get('scopes_submitted'):
                approved = sorted(set(self.request.POST.getlist('approved_scopes')) & requested_scopes)
            elif 'approved_scopes' in self.request.POST:
                approved = sorted(set(self.request.POST.getlist('approved_scopes')) & requested_scopes)
            else:
                approved = sorted(requested_scopes)
            if not approved:
                form.add_error(None, _('Välj minst ett behörighetsområde eller klicka på Avbryt.'))
                return self.form_invalid(form)
            form.cleaned_data['scope'] = ' '.join(approved)
            record_audit_event(
                action=AgentAuditLog.ACTION_TOKEN_MINT,
                outcome=AgentAuditLog.OUTCOME_OK,
                member=self.request.user,
                client_name=form.cleaned_data.get('client_id', ''),
                tool='oauth.authorize',
                app_label='agentaccess',
                model_name='grant',
                arguments={'scopes': approved},
                ip_address=get_client_ip_from_django_request(self.request),
            )

        return super().form_valid(form)
