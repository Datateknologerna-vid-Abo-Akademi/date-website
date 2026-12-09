from __future__ import annotations

from django.conf import settings
from django.contrib import admin, messages
from django.contrib.admin.exceptions import NotRegistered
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.translation import gettext as _
from django.views import View
from django.views.decorators.cache import never_cache
from oauth2_provider.models import get_access_token_model, refresh_token_expire_timedelta, revoke_access_token

from members.models import Member
from members.two_factor import member_has_2fa

from .audit import get_client_ip_from_django_request, record_audit_event
from .bridge.schemas import grantable_scopes_for_member
from .forms import PersonalTokenCreateForm
from .models import AgentAuditLog, PersonalToken, TokenHandleMapping
from .scopes import group_scopes_by_app


def check_staff_session_access(request) -> tuple[bool, str]:
    """Match FixedLanguageAdminSite.has_permission: active staff + verified 2FA if enrolled."""
    user = request.user
    if not user.is_authenticated:
        return False, 'login'
    if not user.is_active or not user.is_staff:
        return False, 'forbidden'
    if member_has_2fa(user) and not user.is_verified():
        return False, 'verify_2fa'
    return True, 'ok'


class StaffAgentAccessMixin:
    """Gate profile agent-access views on MCP_ENABLED, active staff, and 2FA verification."""

    def dispatch(self, request, *args, **kwargs):
        if not getattr(settings, 'MCP_ENABLED', False):
            raise Http404
        ok, reason = check_staff_session_access(request)
        if not ok:
            if reason in ('login', 'verify_2fa'):
                return redirect_to_login(request.get_full_path(), login_url=settings.LOGIN_URL)
            raise PermissionDenied
        return super().dispatch(request, *args, **kwargs)


class TokenListAndMintView(StaffAgentAccessMixin, View):
    template_name = 'agentaccess/tokens.html'

    def _build_context(self, request, form: PersonalTokenCreateForm, minted_token: str | None = None):
        AccessToken = get_access_token_model()
        personal_tokens = PersonalToken.objects.filter(member=request.user).order_by('-created_at')
        now = timezone.now()
        refresh_lifetime = refresh_token_expire_timedelta()
        refreshable = Q(refresh_token__isnull=False, refresh_token__revoked__isnull=True)
        if refresh_lifetime:
            refreshable &= Q(expires__gt=now - refresh_lifetime)
        oauth_tokens = (
            AccessToken.objects.select_related('application')
            .filter(Q(expires__gt=now) | refreshable, user=request.user)
            .order_by('-created')
        )
        selected_scopes = set(form['scopes'].value() or [])
        return {
            'form': form,
            'scope_groups': group_scopes_by_app(form.available_scopes),
            'available_scopes': form.available_scopes,
            'selected_scopes': selected_scopes,
            'personal_tokens': personal_tokens,
            'oauth_tokens': oauth_tokens,
            'minted_token': minted_token,
            'mcp_resource_url': getattr(settings, 'MCP_RESOURCE_URL', ''),
        }

    def get(self, request):
        form = PersonalTokenCreateForm(available_scopes=grantable_scopes_for_member(request.user))
        return render(request, self.template_name, self._build_context(request, form))

    @method_decorator(never_cache)
    def post(self, request):
        available_scopes = grantable_scopes_for_member(request.user)
        form = PersonalTokenCreateForm(request.POST, available_scopes=available_scopes)
        if not form.is_valid():
            return render(request, self.template_name, self._build_context(request, form), status=400)

        token_obj, raw_token = PersonalToken.mint(
            member=request.user,
            name=form.cleaned_data['name'],
            scopes=form.cleaned_data['scopes'],
            ttl_days=form.cleaned_data['ttl_days'],
        )
        record_audit_event(
            action=AgentAuditLog.ACTION_TOKEN_MINT,
            outcome=AgentAuditLog.OUTCOME_OK,
            member=request.user,
            personal_token=token_obj,
            client_name=token_obj.name,
            tool='token.mint',
            app_label='agentaccess',
            model_name='personaltoken',
            object_pk=token_obj.prefix,
            arguments={'scopes': sorted(token_obj.scope_set), 'ttl_days': form.cleaned_data['ttl_days']},
            ip_address=get_client_ip_from_django_request(request),
        )
        return render(
            request,
            self.template_name,
            self._build_context(
                request, PersonalTokenCreateForm(available_scopes=available_scopes), minted_token=raw_token
            ),
        )


class PersonalTokenRevokeView(StaffAgentAccessMixin, View):
    def post(self, request, pk: int):
        token_obj = get_object_or_404(PersonalToken, pk=pk, member=request.user)
        if not token_obj.is_revoked:
            token_obj.revoke()
            record_audit_event(
                action=AgentAuditLog.ACTION_TOKEN_REVOKE,
                outcome=AgentAuditLog.OUTCOME_OK,
                member=request.user,
                personal_token=token_obj,
                client_name=token_obj.name,
                tool='token.revoke',
                app_label='agentaccess',
                model_name='personaltoken',
                object_pk=token_obj.prefix,
                ip_address=get_client_ip_from_django_request(request),
            )
            messages.success(request, _('Agentnyckeln har återkallats.'))
        return redirect(reverse('agentaccess:tokens'))


class OAuthTokenRevokeView(StaffAgentAccessMixin, View):
    def post(self, request, pk: int):
        AccessToken = get_access_token_model()
        token_obj = get_object_or_404(AccessToken, pk=pk, user=request.user)
        app_name = token_obj.application.name if token_obj.application_id else 'oauth'
        record_audit_event(
            action=AgentAuditLog.ACTION_TOKEN_REVOKE,
            outcome=AgentAuditLog.OUTCOME_OK,
            member=request.user,
            oauth_token=token_obj,
            client_name=app_name,
            tool='oauth_token.revoke',
            app_label='agentaccess',
            model_name='accesstoken',
            object_pk=str(token_obj.pk),
            ip_address=get_client_ip_from_django_request(request),
        )
        revoke_access_token(token_obj)
        messages.success(request, _('OAuth-anslutningen har återkallats.'))
        return redirect(reverse('agentaccess:tokens'))


class HandleMappingListView(StaffAgentAccessMixin, View):
    """Resolve pseudonymous handles seen by a token back to members.

    Strictly restricted to the token owner and superusers.
    """

    template_name = 'agentaccess/handles.html'

    @staticmethod
    def _member_target_id(mapping):
        if (mapping.target_app_label, mapping.target_model_name) != ('members', 'member'):
            return None
        target_pk = mapping.target_pk
        if not (len(target_pk) <= 19 and target_pk.isascii() and target_pk.isdecimal()):
            return None
        target_id = int(target_pk)
        return target_id if 0 < target_id <= 2**63 - 1 else None

    def _visible_members(self, request, mappings):
        target_ids = {target_id for mapping in mappings if (target_id := self._member_target_id(mapping)) is not None}
        if not target_ids:
            return {}
        try:
            member_admin = admin.site.get_model_admin(Member)
        except NotRegistered:
            return {}
        return {
            member.pk: member
            for member in member_admin.get_queryset(request).filter(pk__in=target_ids)
            if member_admin.has_view_permission(request, member)
        }

    @method_decorator(never_cache)
    def get(self, request):
        query = (request.GET.get('q') or '').strip()
        token_filter = (request.GET.get('token') or '').strip()

        qs = TokenHandleMapping.objects.select_related('personal_token', 'oauth_token__application')
        if not request.user.is_superuser:
            qs = qs.filter(member=request.user)

        if token_filter:
            if token_filter.startswith('pt:'):
                pt_id = token_filter.removeprefix('pt:')
                if pt_id.isdigit():
                    qs = qs.filter(personal_token_id=int(pt_id))
            elif token_filter.startswith('ot:'):
                ot_id = token_filter.removeprefix('ot:')
                if ot_id.isdigit():
                    qs = qs.filter(oauth_token_id=int(ot_id))

        if query:
            qs = qs.filter(handle__icontains=query)

        user_tokens = (
            PersonalToken.objects.filter(member=request.user).only('id', 'name', 'prefix').order_by('-created_at')
        )
        if request.user.is_superuser:
            user_tokens = PersonalToken.objects.only('id', 'name', 'prefix').order_by('-created_at')[:100]

        token_choices = [(f'pt:{tok.pk}', f'{tok.name} ({tok.prefix}…)') for tok in user_tokens]

        mappings = list(qs[:200])
        visible_members = self._visible_members(request, mappings)
        return render(
            request,
            self.template_name,
            {
                'mappings': [(mapping, visible_members.get(self._member_target_id(mapping))) for mapping in mappings],
                'query': query,
                'token_filter': token_filter,
                'token_choices': token_choices,
            },
        )
