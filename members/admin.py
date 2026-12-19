import logging
from functools import reduce

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth import admin as auth_admin
from django.contrib.auth.models import Group, Permission
from django.core.exceptions import ValidationError
from django.db.models import CharField, Exists, F, OuterRef, Q, Value
from django.db.models.functions import Lower, Replace
from django.urls import reverse
from django.utils.html import format_html
from django.utils.text import smart_split, unescape_string_literal
from django.utils.translation import gettext_lazy as _
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice
from django_otp_webauthn.models import WebAuthnCredential

from core.admin_base import CompactTabularInline, ModelAdmin
from members.forms import AdminMemberUpdateForm, MemberCreationForm, SubscriptionPaymentForm
from members.gdpr_admin import GDPRAdminMixin
from members.models import Member, MembershipType, Subscription, SubscriptionPayment

logger = logging.getLogger('date')


if getattr(settings, 'USE_UNFOLD', False):

    class _GroupAdminBase(ModelAdmin, auth_admin.GroupAdmin):
        pass
else:
    _GroupAdminBase = auth_admin.GroupAdmin  # type: ignore[misc, assignment]


class ProtectedGroupAdmin(_GroupAdminBase):
    """Django's group admin, without the groups only a superuser may touch.

    A member editor who could rename or edit such a group could rename another
    group to its name and so hand its role to everyone in that group.
    """

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        if not request.user.is_superuser:
            queryset = queryset.exclude(name__in=settings.SUPERUSER_ONLY_GROUPS)
        return queryset

    def get_form(self, request, obj=None, **kwargs):
        form = super().get_form(request, obj, **kwargs)
        if request.user.is_superuser:
            return form

        class GroupForm(form):  # type: ignore[valid-type, misc]
            def clean_name(self):
                name = self.cleaned_data['name']
                if name in settings.SUPERUSER_ONLY_GROUPS:
                    raise ValidationError(_('Bara en superanvändare kan skapa den här gruppen.'))
                return name

        return GroupForm


# `auth_admin` above registered Django's GroupAdmin on import.
if admin.site.is_registered(Group):
    admin.site.unregister(Group)
admin.site.register(Group, ProtectedGroupAdmin)


@admin.register(Permission)
class PermissionAdmin(ModelAdmin):
    list_display = ('name', 'content_type', 'codename')
    list_select_related = ('content_type',)
    search_fields = ('name', 'codename', 'content_type__app_label', 'content_type__model')
    list_filter = ('content_type__app_label',)
    ordering = ('content_type__app_label', 'content_type__model', 'codename')


@admin.register(Subscription)
class SubscriptionAdmin(ModelAdmin):
    list_display = ('name', 'price', 'does_expire', 'renewal_period', 'renewal_scale')
    search_fields = ('name',)
    list_filter = ('does_expire',)
    ordering = ('name',)


class TOTPDeviceInline(CompactTabularInline):
    model = TOTPDevice
    extra = 0
    max_num = 0
    can_delete = True
    fields = ('name', 'created_at', 'last_used_at')
    readonly_fields = ('name', 'created_at', 'last_used_at')
    verbose_name = "2FA device"
    verbose_name_plural = "2FA devices"


class WebAuthnCredentialInline(CompactTabularInline):
    model = WebAuthnCredential
    extra = 0
    max_num = 0
    # Removal goes through the guarded, logged "Inaktivera 2FA" action instead.
    can_delete = False
    fields = ('name', 'created_at', 'last_used_at')
    readonly_fields = ('name', 'created_at', 'last_used_at')
    verbose_name = "Passkey"
    verbose_name_plural = "Passkeys"


class StaticDeviceInline(CompactTabularInline):
    model = StaticDevice
    extra = 0
    max_num = 0
    can_delete = True
    fields = ('name', 'token_count')
    readonly_fields = ('name', 'token_count')
    verbose_name = "Backup token device"
    verbose_name_plural = "Backup token devices"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related('token_set')

    @admin.display(description="Tokens remaining")
    def token_count(self, obj):
        return len(obj.token_set.all())


FRESHMAN = 1
ORDINARY_MEMBER = 2
SUPPORTING_MEMBER = 3
SENIOR_MEMBER = 4


# Direct `class UserAdmin(ModelAdmin, auth_admin.UserAdmin)` would fail when
# USE_UNFOLD=False because ModelAdmin then IS admin.ModelAdmin. Placing it before
# its own subclass (auth_admin.UserAdmin) violates C3 MRO. The shim is only
# introduced when Unfold's ModelAdmin is a distinct class that sits above both.
if getattr(settings, 'USE_UNFOLD', False):

    class _UserAdminBase(ModelAdmin, auth_admin.UserAdmin):
        pass
else:
    _UserAdminBase = auth_admin.UserAdmin  # type: ignore[misc, assignment]


@admin.register(Member)
class UserAdmin(GDPRAdminMixin, _UserAdminBase):
    form = AdminMemberUpdateForm
    add_form = MemberCreationForm

    def get_fieldsets(self, request, obj=None):
        # The archive eligibility ("Gulispass") checkbox only exists on
        # associations that gate archive access on it; keep it out of both
        # add and change fieldsets everywhere else, or the rendered admin
        # form would look up a field the form no longer carries.
        if obj is None:
            fields = MemberCreationForm.Meta.fields
        else:
            fields = AdminMemberUpdateForm.Meta.fields
        if not getattr(settings, 'ARCHIVE_ACCESS_REQUIRES_ELIGIBILITY', False):
            fields = tuple(name for name in fields if name != 'archive_access_eligible')
        return ((None, {'fields': fields}),)

    list_display = (
        'username',
        'first_name',
        'last_name',
        'email',
        'membership_type',
        'year_of_admission',
        'is_active',
        'is_staff',
        'has_two_factor',
    )
    list_filter = ('membership_type', 'year_of_admission', 'is_active', 'groups')
    autocomplete_fields = ('membership_type', 'groups')

    def get_list_display(self, request):
        display = list(super().get_list_display(request))
        if request.user.is_superuser:
            display.append('gdpr_link')
        return display

    search_fields = (
        'username',
        'email',
        'first_name',
        'last_name',
        'phone',
        'address',
        'zip_code',
        'city',
        'country',
        'membership_type__name',
    )
    search_help_text = _(
        'Search by name, username, email, phone, address, postal code, city, '
        'membership type, group, subscription, admission year, member ID, or GitHub ID.'
    )
    show_full_result_count = False
    ordering = [
        Lower('username'),
    ]
    readonly_fields = ('last_login', 'has_two_factor')
    inlines = [TOTPDeviceInline, WebAuthnCredentialInline, StaticDeviceInline]
    actions = ['activate_user', 'deactivate_user', 'disable_two_factor']

    @admin.display(boolean=True)
    def is_staff(self, obj):
        annotated = getattr(obj, '_is_staff', None)
        if annotated is None:
            return obj.is_staff
        return obj.is_superuser or annotated

    @admin.display(description=_("GDPR"))
    def gdpr_link(self, obj):
        if not obj.email:
            return "-"
        url = reverse('admin:members_gdpr_member', args=[obj.pk])
        return format_html('<a class="button" href="{}">GDPR</a>', url)

    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        restricted_group = getattr(settings, 'MEMBER_ADMIN_RESTRICTED_GROUP', None)
        restricted_membership = getattr(settings, 'MEMBER_ADMIN_RESTRICTED_MEMBERSHIP_TYPE', None)
        if (
            not request.user.is_superuser
            and restricted_group
            and restricted_membership
            and request.user.groups.filter(name=restricted_group).exists()
        ):
            queryset = queryset.filter(membership_type__name=restricted_membership)
        confirmed_totp = TOTPDevice.objects.filter(user=OuterRef('pk'), confirmed=True)
        confirmed_passkeys = WebAuthnCredential.objects.filter(user=OuterRef('pk'), confirmed=True)
        staff_groups = Group.objects.filter(user=OuterRef('pk'), name__in=settings.STAFF_GROUPS)
        return queryset.select_related('membership_type').annotate(
            _has_two_factor=Exists(confirmed_totp) | Exists(confirmed_passkeys),
            _is_staff=Exists(staff_groups),
        )

    def _has_restricted_object_access(self, request, obj):
        restricted_group = getattr(settings, 'MEMBER_ADMIN_RESTRICTED_GROUP', None)
        restricted_membership = getattr(settings, 'MEMBER_ADMIN_RESTRICTED_MEMBERSHIP_TYPE', None)
        if request.user.is_superuser or not restricted_group or not restricted_membership:
            return True
        if not request.user.groups.filter(name=restricted_group).exists() or obj is None:
            return True
        return obj.membership_type.name == restricted_membership

    def _has_restricted_member_access(self, request):
        restricted_group = getattr(settings, 'MEMBER_ADMIN_RESTRICTED_GROUP', None)
        return (
            not request.user.is_superuser
            and restricted_group
            and request.user.groups.filter(name=restricted_group).exists()
        )

    def has_add_permission(self, request):
        return not self._has_restricted_member_access(request) and super().has_add_permission(request)

    def get_readonly_fields(self, request, obj=None):
        readonly_fields = super().get_readonly_fields(request, obj)
        if self._has_restricted_member_access(request):
            return (*readonly_fields, 'membership_type', 'groups')
        return readonly_fields

    def has_view_permission(self, request, obj=None):
        return self._has_restricted_object_access(request, obj) and super().has_view_permission(request, obj)

    def has_change_permission(self, request, obj=None):
        return (
            self._has_restricted_object_access(request, obj)
            and not self._is_protected_member(request, obj)
            and super().has_change_permission(request, obj)
        )

    def has_delete_permission(self, request, obj=None):
        return (
            self._has_restricted_object_access(request, obj)
            and not self._is_protected_member(request, obj)
            and super().has_delete_permission(request, obj)
        )

    def _is_protected_member(self, request, obj):
        """Whether `obj` is a superuser or holds a role only a superuser hands out,
        and so is not a member editor's to change.

        A new email, GitHub id or password, or removed 2FA, would let the editor
        log in as that member and take the role with them. The change permission
        also guards Django's password view. Editors still see these members.
        """
        if obj is None or request.user.is_superuser or obj.pk == request.user.pk:
            return False
        return obj.is_superuser or obj.groups.filter(name__in=settings.SUPERUSER_ONLY_GROUPS).exists()

    def _editable(self, request, queryset):
        """The selected members a bulk action may touch (see _is_protected_member)."""
        if request.user.is_superuser:
            return queryset
        return queryset.exclude(is_superuser=True).exclude(groups__name__in=settings.SUPERUSER_ONLY_GROUPS)

    def formfield_for_manytomany(self, db_field, request, **kwargs):
        formfield = super().formfield_for_manytomany(db_field, request, **kwargs)
        if db_field.name == 'groups' and formfield is not None and not request.user.is_superuser:
            # A role only a superuser hands out is neither offered nor shown, so
            # it cannot be added; save_related keeps it where it already is.
            formfield.queryset = formfield.queryset.exclude(name__in=settings.SUPERUSER_ONLY_GROUPS)
        return formfield

    def save_related(self, request, form, formsets, change):
        kept = []
        if change and not request.user.is_superuser:
            kept = list(form.instance.groups.filter(name__in=settings.SUPERUSER_ONLY_GROUPS))
        super().save_related(request, form, formsets, change)
        if kept:
            # The form set the groups to what it showed, which leaves these out.
            form.instance.groups.add(*kept)

    def get_deleted_objects(self, objs, request):
        # Deleting a member cascades into that member's admin log entries
        # (LogEntry.user is a CASCADE foreign key) and the log admin is
        # deliberately read-only, so Django's related-object permission check
        # would refuse every member deletion, superusers included. The log rows
        # are collateral of the deletion rather than objects the operator has to
        # be allowed to delete on their own, so drop that single label from the
        # check and let the cascade remove the rows. Django's set identifies
        # models by their active-language label only, which is why this is a
        # label discard rather than a model comparison.
        to_delete, model_count, perms_needed, protected = super().get_deleted_objects(objs, request)
        perms_needed.discard(LogEntry._meta.verbose_name)
        # The bulk delete asks this, not has_delete_permission(obj), for each row.
        if any(self._is_protected_member(request, obj) for obj in objs):
            perms_needed.add(_('superanvändare och skattmästare'))
        return to_delete, model_count, perms_needed, protected

    def get_search_results(self, request, queryset, search_term):
        """Search text fields without joining the member's to-many tables.

        Group and subscription names used to be ``search_fields`` entries,
        which fanned every member row out by its groups and payments before the
        changelist could paginate. Match them with correlated EXISTS subqueries
        instead, so each member appears at most once and no DISTINCT is needed.
        """
        search_term = search_term.strip()
        if not search_term:
            return queryset, False

        extra_query = Q()

        for term in search_term.split():
            if term.isdigit():
                numeric_term = int(term)
                extra_query |= Q(pk=numeric_term)
                extra_query |= Q(year_of_admission=numeric_term)
                extra_query |= Q(github_id=numeric_term)

        phone_digits = ''.join(char for char in search_term if char.isdigit())
        if len(phone_digits) >= 4:
            phone_variants = {phone_digits}
            if phone_digits.startswith('0') and len(phone_digits) > 1:
                phone_variants.add(phone_digits[1:])
                phone_variants.add('358' + phone_digits[1:])
            elif phone_digits.startswith('358') and len(phone_digits) > 3:
                phone_variants.add('0' + phone_digits[3:])
                phone_variants.add(phone_digits[3:])

            # Strip common phone formatting characters so digit-only search
            # variants match regardless of how the number was entered. Stays
            # DB-agnostic by chaining Replace nodes (regexp_replace is not in
            # SQLite). The final Replace carries the output_field.
            _PHONE_NOISE = (' ', '-', '+', '(', ')', '.', '/')
            phone_digits_annotation = reduce(
                lambda expr, char: Replace(expr, Value(char), Value('')),
                _PHONE_NOISE[:-1],
                F('phone'),
            )
            phone_digits_annotation = Replace(
                phone_digits_annotation,
                Value(_PHONE_NOISE[-1]),
                Value(''),
                output_field=CharField(),
            )

            queryset = queryset.annotate(_phone_digits=phone_digits_annotation)
            phone_query = Q()
            for variant in phone_variants:
                phone_query |= Q(_phone_digits__icontains=variant)
            extra_query |= phone_query

        # Match whole terms the same way Django's keyword search does: every
        # term has to match one field (AND across terms, OR within a term).
        # Groups and subscriptions are matched with one EXISTS per term, not a
        # shared join. Two terms can therefore match two different related rows
        # for the same member, where the join version required one row to
        # contain both. This widening is deliberate; docs/dev/members.md
        # documents it and the tests in core/tests/test_admin_perf_members.py
        # pin it.
        text_query = Q()
        for term in smart_split(search_term):
            if term.startswith(('"', "'")) and term[0] == term[-1]:
                term = unescape_string_literal(term)
            term_query = Q()
            for field_name in self.get_search_fields(request):
                term_query |= Q(**{f'{field_name}__icontains': term})
            group_match = Group.objects.filter(user=OuterRef('pk'), name__icontains=term)
            subscription_match = SubscriptionPayment.objects.filter(
                member=OuterRef('pk'), subscription__name__icontains=term
            )
            term_query |= Q(Exists(group_match)) | Q(Exists(subscription_match))
            text_query &= term_query

        return queryset.filter(text_query | extra_query), False

    @admin.display(boolean=True, description="2FA")
    def has_two_factor(self, obj):
        return obj._has_two_factor

    @admin.action(description="Aktivera användare", permissions=['change'])
    def activate_user(self, request, queryset):
        updated = self._editable(request, queryset).update(is_active=True)
        self.message_user(request, _("Aktiverade %(count)d användare.") % {'count': updated})

    @admin.action(description="Deaktivera användare", permissions=['change'])
    def deactivate_user(self, request, queryset):
        updated = self._editable(request, queryset).update(is_active=False)
        self.message_user(request, _("Deaktiverade %(count)d användare.") % {'count': updated})

    @admin.action(description="Inaktivera 2FA", permissions=['change'])
    def disable_two_factor(self, request, queryset):
        queryset = self._editable(request, queryset)
        device_querysets = [
            model.objects.filter(user__in=queryset) for model in (TOTPDevice, WebAuthnCredential, StaticDevice)
        ]
        total = sum(qs.count() for qs in device_querysets)
        member_ids = list(queryset.values_list('pk', flat=True))
        for qs in device_querysets:
            qs.delete()
        logger.warning(
            '2FA disabled by admin %s for members %s (%d devices removed)', request.user.pk, member_ids, total
        )
        self.message_user(
            request,
            _("2FA inaktiverat för valda medlemmar: %(count)d enhet(er) borttagna.") % {'count': total},
        )

    def sorter_username(self, queryset):
        return Member.objects.all().order_by(Lower('username')).values_list('username', flat=True)


@admin.register(MembershipType)
class MembershipTypeAdmin(ModelAdmin):
    list_display = ('name', 'permission_profile')
    search_fields = ('name',)
    ordering = ('name',)


@admin.register(SubscriptionPayment)
class SubscriptionPaymentAdmin(ModelAdmin):
    form = SubscriptionPaymentForm
    fields = SubscriptionPaymentForm.Meta.fields
    list_display = ('full_name', 'subscription', 'is_active', 'expires')
    list_filter = ('subscription', 'date_expires')
    search_fields = (
        'member__first_name',
        'member__last_name',
        'member__username',
        'member__email',
        'subscription__name',
    )
    autocomplete_fields = ('member', 'subscription')
    list_select_related = ('member', 'subscription')
    ordering = ('-date_paid',)
    date_hierarchy = 'date_paid'
    show_full_result_count = False

    def full_name(self, obj):
        return obj.member.get_full_name()
