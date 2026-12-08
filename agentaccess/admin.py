from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from core.admin_base import ModelAdmin

from .models import AgentAuditLog, PersonalToken


@admin.register(PersonalToken)
class PersonalTokenAdmin(ModelAdmin):
    list_display = ('name', 'prefix', 'member', 'is_active_display', 'created_at', 'expires_at', 'last_used_at')
    list_filter = ('revoked_at', 'expires_at', 'member')
    search_fields = ('name', 'prefix', 'member__username', 'member__first_name', 'member__last_name')
    readonly_fields = (
        'member',
        'name',
        'prefix',
        'scopes',
        'created_at',
        'expires_at',
        'last_used_at',
        'revoked_at',
    )
    exclude = ('token_hash', 'handle_key')
    actions = ['revoke_selected_tokens']

    @admin.display(boolean=True, description=_('Aktiv'))
    def is_active_display(self, obj):
        return obj.is_active

    def has_add_permission(self, request):
        # Personal tokens are minted from the member profile so the raw secret is
        # shown once to the owner.
        return False

    def has_change_permission(self, request, obj=None):
        return False

    @admin.action(description=_('Återkalla valda agentnycklar'))
    def revoke_selected_tokens(self, request, queryset):
        from .audit import get_client_ip_from_django_request, record_audit_event

        count = 0
        ip = get_client_ip_from_django_request(request)
        for token in queryset.filter(revoked_at__isnull=True):
            token.revoke()
            record_audit_event(
                action=AgentAuditLog.ACTION_TOKEN_REVOKE,
                outcome=AgentAuditLog.OUTCOME_OK,
                member=request.user,
                personal_token=token,
                client_name='admin',
                tool='token.revoke',
                app_label='agentaccess',
                model_name='personaltoken',
                object_pk=token.prefix,
                ip_address=ip,
            )
            count += 1
        self.message_user(request, _('Återkallade %(count)d agentnycklar.') % {'count': count})


@admin.register(AgentAuditLog)
class AgentAuditLogAdmin(ModelAdmin):
    list_display = (
        'created_at',
        'member',
        'token_label',
        'client_name',
        'tool',
        'app_label',
        'model_name',
        'object_pk',
        'action',
        'outcome',
    )
    list_filter = ('outcome', 'action', 'app_label', 'member', 'personal_token', 'created_at')
    search_fields = ('tool', 'token_label', 'client_name', 'object_pk', 'member__username')
    readonly_fields = (
        'created_at',
        'personal_token',
        'oauth_token',
        'token_label',
        'member',
        'client_name',
        'tool',
        'app_label',
        'model_name',
        'object_pk',
        'action',
        'outcome',
        'argument_summary',
        'ip_address',
    )
    list_select_related = ('member', 'personal_token', 'oauth_token')
    date_hierarchy = 'created_at'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
