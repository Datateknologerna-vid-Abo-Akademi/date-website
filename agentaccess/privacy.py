from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models

from .models import OAuthTokenHandleKey, PersonalToken, TokenHandleMapping
from .scopes import is_app_exposed

MemberModel = get_user_model()

# Models that contain personal data: always serialized via an explicit field
# allowlist and pseudonymous handles, never eligible for generic create/update/delete.
PERSONAL_DATA_MODELS: frozenset[tuple[str, str]] = frozenset(
    {
        ('members', 'member'),
        ('members', 'subscriptionpayment'),
        ('billing', 'eventinvoice'),
        ('expenses', 'expenseclaim'),
        ('expenses', 'expensesignature'),
        ('attendance', 'attendancechange'),
        ('attendance', 'nonmemberattendee'),
        ('events', 'eventattendees'),
        ('booking', 'booking'),
        ('functionaries', 'functionary'),
        ('ctf', 'guess'),
    }
)

# Only reviewed, concrete fields may cross the generic read boundary. Editorial
# content is intentional; user-submitted text and access credentials are not.
GENERIC_READ_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ('ads', 'adurl'): ('id', 'ad_url', 'company_url'),
    ('archive', 'documentcollection'): ('id', 'title', 'type', 'pub_date', 'hide_for_gulis'),
    ('attendance', 'attendanceevent'): (
        'id',
        'title',
        'start_datetime',
        'end_datetime',
        'allow_non_members',
        'slug',
    ),
    ('billing', 'eventbillingconfiguration'): ('id', 'event', 'due_date', 'integration_type', 'price'),
    ('booking', 'bookingsettings'): ('id',),
    ('booking', 'closure'): ('id', 'room', 'start', 'end', 'description'),
    ('booking', 'room'): ('id', 'name', 'description', 'bookable_from', 'bookable_until'),
    ('ctf', 'ctf'): (
        'id',
        'title',
        'title_sv',
        'title_en',
        'title_fi',
        'content',
        'content_sv',
        'content_en',
        'content_fi',
        'start_date',
        'end_date',
        'pub_date',
        'slug',
        'published_time',
    ),
    ('ctf', 'flag'): ('id', 'ctf', 'title', 'solved_date', 'slug'),
    ('ctf', 'postmortem'): ('id', 'ctf', 'overview', 'published_time'),
    ('events', 'event'): (
        'id',
        'title',
        'title_sv',
        'title_en',
        'title_fi',
        'title_shine',
        'content',
        'content_sv',
        'content_en',
        'content_fi',
        'template',
        'event_date_start',
        'event_date_end',
        'sign_up_max_participants',
        'sign_up',
        'sign_up_members',
        'sign_up_others',
        'sign_up_deadline',
        'sign_up_cancelling',
        'sign_up_cancelling_deadline',
        'author',
        'created_time',
        'published_time',
        'modified_time',
        'slug',
        'sign_up_avec',
        'require_registration_terms',
        'members_only',
        'image',
        's3_image',
        'background_image_layout',
        'background_image_color',
        'captcha',
        'parent',
    ),
    ('exambank', 'examarchive'): ('id', 'title', 'pub_date', 'hide_for_gulis'),
    ('exambank', 'exambankaccesssettings'): ('id', 'require_sign_in'),
    ('functionaries', 'functionaryrole'): ('id', 'title', 'title_sv', 'title_en', 'title_fi', 'board', 'tutor'),
    ('gallery', 'album'): ('id', 'title', 'pub_date', 'hide_for_gulis', 'redirect_url', 'thumbnail'),
    ('instagram', 'igurl'): ('id', 'image', 'url', 'shortcode'),
    ('lucia', 'candidate'): ('id', 'img_url', 'title', 'published_time', 'slug', 'poll_url'),
    ('members', 'membershiptype'): ('id', 'name', 'description', 'permission_profile'),
    ('members', 'subscription'): ('id', 'name', 'does_expire', 'renewal_scale', 'renewal_period', 'price'),
    ('news', 'category'): ('id', 'name', 'name_sv', 'name_en', 'name_fi', 'slug'),
    ('news', 'post'): (
        'id',
        'title',
        'title_sv',
        'title_en',
        'title_fi',
        'title_shine',
        'category',
        'content',
        'content_sv',
        'content_en',
        'content_fi',
        'author',
        'created_time',
        'published_time',
        'modified_time',
        'slug',
    ),
    ('polls', 'question'): (
        'id',
        'question_text',
        'question_text_sv',
        'question_text_en',
        'question_text_fi',
        'pub_date',
        'published_time',
        'show_results',
        'end_vote',
        'multiple_choice',
        'required_multiple_choices',
        'voting_options',
    ),
    ('publications', 'pdffile'): (
        'id',
        'collection',
        'title',
        'slug',
        'file',
        'cover_image',
        'description',
        'uploaded_at',
        'updated_at',
        'publication_date',
        'is_public',
        'requires_login',
    ),
    ('publications', 'publicationcollection'): (
        'id',
        'title',
        'slug',
        'description',
        'visibility',
        'cover_image',
        'ordering',
        'is_active',
        'created_at',
        'updated_at',
    ),
    ('staticpages', 'staticpage'): (
        'id',
        'title',
        'title_sv',
        'title_en',
        'title_fi',
        'content',
        'content_sv',
        'content_en',
        'content_fi',
        'created_time',
        'modified_time',
        'slug',
        'members_only',
        'image',
        's3_image',
    ),
    ('staticpages', 'staticpagenav'): (
        'id',
        'category_name',
        'category_name_sv',
        'category_name_en',
        'category_name_fi',
        'nav_element',
        'use_category_url',
        'url',
    ),
}

# Search is independent of ModelAdmin search. All lookups are explicit and use
# scalar fields or forward relationships, never a member or a voter join.
SAFE_SEARCH_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ('ads', 'adurl'): ('ad_url', 'company_url'),
    ('archive', 'documentcollection'): ('title',),
    ('attendance', 'attendancechange'): ('event__title',),
    ('attendance', 'attendanceevent'): ('title', 'slug'),
    ('billing', 'eventbillingconfiguration'): ('event__title', 'event__slug'),
    ('billing', 'eventinvoice'): ('invoice_number', 'reference_number', 'participant__event__title'),
    ('booking', 'booking'): ('room__name',),
    ('booking', 'closure'): ('room__name',),
    ('booking', 'room'): ('name',),
    ('ctf', 'ctf'): ('title', 'slug'),
    ('ctf', 'flag'): ('title', 'slug', 'ctf__title', 'ctf__slug'),
    ('ctf', 'guess'): ('ctf__title', 'flag__title'),
    ('ctf', 'postmortem'): ('ctf__title', 'ctf__slug'),
    ('events', 'event'): ('title', 'slug'),
    ('events', 'eventattendees'): ('event__title',),
    ('exambank', 'examarchive'): ('title',),
    ('expenses', 'expenseclaim'): ('status', 'payment_method'),
    ('functionaries', 'functionary'): ('functionary_role__title',),
    ('functionaries', 'functionaryrole'): ('title',),
    ('gallery', 'album'): ('title',),
    ('instagram', 'igurl'): ('shortcode', 'url'),
    ('lucia', 'candidate'): ('title', 'slug'),
    ('members', 'member'): ('membership_type__name',),
    ('members', 'membershiptype'): ('name',),
    ('members', 'subscription'): ('name',),
    ('members', 'subscriptionpayment'): ('subscription__name',),
    ('news', 'category'): ('name', 'slug'),
    ('news', 'post'): ('title', 'slug', 'category__name', 'category__slug'),
    ('polls', 'question'): ('question_text',),
    ('publications', 'pdffile'): ('title', 'slug', 'collection__title'),
    ('publications', 'publicationcollection'): ('title', 'slug'),
    ('staticpages', 'staticpage'): ('title', 'slug'),
    ('staticpages', 'staticpagenav'): ('category_name',),
}
PERSONAL_DATA_SAFE_SEARCH_FIELDS = {key: SAFE_SEARCH_FIELDS.get(key, ()) for key in PERSONAL_DATA_MODELS}

# Defense in depth for the explicit read/write allowlists.
SECRET_FIELD_NAMES: frozenset[str] = frozenset(
    {
        'password',
        'password_hash',
        'passcode',
        'code_secret',
        'flag',
        'token',
        'token_hash',
        'token_checksum',
        'handle_key',
        'client_secret',
        'pdf_source_state',
    }
)


@dataclass(frozen=True)
class HandleContext:
    """Identifies the active token for pseudonymous handle derivation and tracking."""

    handle_key: str
    owner_member: Any
    personal_token: PersonalToken | None = None
    oauth_token: Any | None = None

    def derive(self, app_label: str, model_name: str, pk: Any, *, target_member: Any = None) -> str:
        handle = derive_handle(self.handle_key, app_label, model_name, pk)
        self.record_mapping(
            handle=handle,
            app_label=app_label,
            model_name=model_name,
            pk=pk,
            target_member=target_member,
        )
        return handle

    def derive_for_member(self, member: Any) -> str:
        return self.derive('members', 'member', member.pk, target_member=member)

    def record_mapping(
        self,
        *,
        handle: str,
        app_label: str,
        model_name: str,
        pk: Any,
        target_member: Any = None,
    ) -> None:
        if self.personal_token is not None:
            TokenHandleMapping.objects.update_or_create(
                personal_token=self.personal_token,
                handle=handle,
                defaults={
                    'member': self.owner_member,
                    'target_app_label': app_label,
                    'target_model_name': model_name,
                    'target_pk': str(pk),
                    'target_member': target_member,
                },
            )
        elif self.oauth_token is not None:
            TokenHandleMapping.objects.update_or_create(
                oauth_token=self.oauth_token,
                handle=handle,
                defaults={
                    'member': self.owner_member,
                    'target_app_label': app_label,
                    'target_model_name': model_name,
                    'target_pk': str(pk),
                    'target_member': target_member,
                },
            )

    def resolve_member_pk(self, handle: str) -> int | None:
        if not handle:
            return None
        qs = TokenHandleMapping.objects.filter(
            handle=handle,
            target_app_label='members',
            target_model_name='member',
        )
        if self.personal_token is not None:
            qs = qs.filter(personal_token=self.personal_token)
        elif self.oauth_token is not None:
            qs = qs.filter(oauth_token=self.oauth_token)
        else:
            return None
        mapping = qs.first()
        if mapping is None:
            return None
        try:
            return int(mapping.target_pk)
        except TypeError, ValueError:
            return None


def get_oauth_token_handle_key(oauth_token) -> str:
    record, _created = OAuthTokenHandleKey.objects.get_or_create(oauth_token=oauth_token)
    return record.handle_key


def derive_handle(handle_key: str, app_label: str, model_name: str, pk: Any) -> str:
    """Derive a per-token pseudonymous handle such as ``m_7c3f9a2b41de``.

    Computes the first 12 hex characters of
    ``HMAC-SHA256(key=handle_key, message="<app>.<model>:<pk>")``.
    """
    key_bytes = bytes.fromhex(handle_key)
    message = f'{app_label}.{model_name}:{pk}'.encode()
    digest = hmac.new(key_bytes, message, hashlib.sha256).hexdigest()[:12]
    prefix = 'm' if (app_label == 'members' and model_name == 'member') else 'h'
    return f'{prefix}_{digest}'


def is_model_exposed(model: type[models.Model]) -> bool:
    key = (model._meta.app_label, model._meta.model_name or '')
    return is_app_exposed(key[0]) and (key in GENERIC_READ_FIELDS or key in PERSONAL_DATA_MODELS)


def is_personal_data_model(model: type[models.Model]) -> bool:
    return (model._meta.app_label, model._meta.model_name) in PERSONAL_DATA_MODELS


def _to_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    return str(value)


def _is_member_fk(field: models.Field) -> bool:
    return isinstance(field, (models.ForeignKey, models.OneToOneField)) and field.related_model is MemberModel


def _is_file_field(field: models.Field) -> bool:
    return isinstance(field, models.FileField)


def serialize_instance(obj: models.Model, handle_ctx: HandleContext) -> dict[str, Any]:
    """Serialize a model instance strictly through allowlists and pseudonymous handles."""
    if not is_model_exposed(type(obj)):
        return {}
    key = (obj._meta.app_label, obj._meta.model_name)
    if key == ('members', 'member'):
        return _serialize_member(obj, handle_ctx)
    if key == ('members', 'subscriptionpayment'):
        return _serialize_subscription_payment(obj, handle_ctx)
    if key == ('billing', 'eventinvoice'):
        return _serialize_event_invoice(obj, handle_ctx)
    if key == ('expenses', 'expenseclaim'):
        return _serialize_expense_claim(obj, handle_ctx)
    if key == ('expenses', 'expensesignature'):
        return _serialize_expense_signature(obj, handle_ctx)
    if key == ('attendance', 'attendancechange'):
        return _serialize_attendance_change(obj, handle_ctx)
    if key == ('attendance', 'nonmemberattendee'):
        return _serialize_non_member_attendee(obj, handle_ctx)
    if key == ('events', 'eventattendees'):
        return _serialize_event_attendee(obj, handle_ctx)
    if key == ('booking', 'booking'):
        return _serialize_booking(obj, handle_ctx)
    if key == ('functionaries', 'functionary'):
        return _serialize_functionary(obj, handle_ctx)
    if key == ('ctf', 'guess'):
        return _serialize_ctf_guess(obj, handle_ctx)
    return _serialize_generic_content_model(obj, handle_ctx)


def _serialize_member(member: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    handle = handle_ctx.derive_for_member(member)
    membership_type = getattr(member, 'membership_type', None)
    data: dict[str, Any] = {
        'handle': handle,
        'membership_type': membership_type.name if membership_type is not None else None,
        'is_active': bool(member.is_active),
        'has_active_subscription': member.active_payment is not None,
        'groups': sorted(member.groups.values_list('name', flat=True)),
        'year_of_admission': member.year_of_admission,
        'archive_access_eligible': bool(member.archive_access_eligible),
    }
    return data


def _serialize_subscription_payment(payment: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    member = payment.member
    member_handle = handle_ctx.derive_for_member(member) if member is not None else None
    return {
        'id': payment.pk,
        'member_handle': member_handle,
        'subscription': payment.subscription.name if payment.subscription_id else None,
        'date_paid': _to_json_value(payment.date_paid),
        'date_expires': _to_json_value(payment.date_expires),
        'amount_paid': _to_json_value(payment.amount_paid),
        'is_active': bool(payment.is_active),
    }


def _serialize_event_invoice(invoice: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    participant_handle = (
        handle_ctx.derive('events', 'eventattendees', invoice.participant_id) if invoice.participant_id else None
    )
    event_id = invoice.participant.event_id if invoice.participant_id else None
    event_title = invoice.participant.event.title if invoice.participant_id and invoice.participant.event_id else None
    return {
        'id': invoice.pk,
        'event_id': event_id,
        'event_title': event_title,
        'participant_handle': participant_handle,
        'invoice_number': invoice.invoice_number,
        'reference_number': invoice.reference_number,
        'invoice_date': _to_json_value(invoice.invoice_date),
        'due_date': _to_json_value(invoice.due_date),
        'amount': _to_json_value(invoice.amount),
        'currency': invoice.currency,
    }


def _serialize_expense_claim(claim: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'id': claim.pk,
        'submitted_by_handle': (handle_ctx.derive_for_member(claim.submitted_by) if claim.submitted_by_id else None),
        'reviewed_by_handle': (handle_ctx.derive_for_member(claim.reviewed_by) if claim.reviewed_by_id else None),
        'signed_by_handle': (handle_ctx.derive_for_member(claim.signed_by) if claim.signed_by_id else None),
        'amount': _to_json_value(claim.amount),
        'payment_method': claim.payment_method,
        'status': claim.status,
        'submitted_at': _to_json_value(claim.submitted_at),
        'reviewed_at': _to_json_value(claim.reviewed_at),
        'treasurer_signature_date': _to_json_value(claim.treasurer_signature_date),
    }


def _serialize_expense_signature(sig: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'id': sig.pk,
        'is_active': bool(sig.is_active),
        'uploaded_by_handle': (handle_ctx.derive_for_member(sig.uploaded_by) if sig.uploaded_by_id else None),
        'uploaded_at': _to_json_value(sig.uploaded_at),
    }


def _serialize_attendance_change(change: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    if change.user_id:
        attendee_handle = handle_ctx.derive_for_member(change.user)
        attendee_kind = 'member'
    elif change.non_member_id:
        attendee_handle = handle_ctx.derive('attendance', 'nonmemberattendee', change.non_member_id)
        attendee_kind = 'non_member'
    else:
        attendee_handle = None
        attendee_kind = 'unknown'
    return {
        'id': change.pk,
        'event_id': change.event_id,
        'attendee_handle': attendee_handle,
        'attendee_kind': attendee_kind,
        'timestamp': _to_json_value(change.timestamp),
        'type': change.type_name,
    }


def _serialize_non_member_attendee(attendee: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'handle': handle_ctx.derive('attendance', 'nonmemberattendee', attendee.pk),
    }


def _serialize_event_attendee(attendee: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'id': attendee.pk,
        'event_id': attendee.event_id,
        'attendee_handle': handle_ctx.derive('events', 'eventattendees', attendee.pk),
        'attendee_nr': attendee.attendee_nr,
        'anonymous': bool(attendee.anonymous),
        'time_registered': _to_json_value(attendee.time_registered),
        'original_event_id': attendee.original_event_id,
    }


def _serialize_booking(booking: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'id': booking.pk,
        'room_id': booking.room_id,
        'author_handle': handle_ctx.derive_for_member(booking.author) if booking.author_id else None,
        'start': _to_json_value(booking.start),
        'end': _to_json_value(booking.end),
        'created': _to_json_value(booking.created),
    }


def _serialize_functionary(func: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'id': func.pk,
        'member_handle': handle_ctx.derive_for_member(func.member) if func.member_id else None,
        'functionary_role_id': func.functionary_role_id,
        'year': func.year,
        'created_date': _to_json_value(func.created_date),
        'modified_date': _to_json_value(func.modified_date),
    }


def _serialize_ctf_guess(guess: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    return {
        'id': guess.pk,
        'ctf_id': guess.ctf_id,
        'flag_id': guess.flag_id,
        'user_handle': handle_ctx.derive_for_member(guess.user) if guess.user_id else None,
        'correct': bool(guess.correct),
        'timestamp': _to_json_value(guess.timestamp),
    }


def _hidden_translation_field_names(model: type[models.Model]) -> set[str]:
    """Hide translated columns for languages outside the active site languages."""
    active_langs = {code for code, _label in getattr(settings, 'LANGUAGES', ())}
    all_langs = {code for code, _label in getattr(settings, 'ALL_LANGUAGES', ())}
    inactive_langs = all_langs - active_langs
    if not inactive_langs:
        return set()
    hidden: set[str] = set()
    field_names = {f.name for f in model._meta.concrete_fields}
    for name in field_names:
        for lang in inactive_langs:
            suffix = f'_{lang}'
            if name.endswith(suffix) and name[: -len(suffix)] in field_names:
                hidden.add(name)
    return hidden


def _serialize_generic_content_model(obj: models.Model, handle_ctx: HandleContext) -> dict[str, Any]:
    allowed = GENERIC_READ_FIELDS.get((obj._meta.app_label, obj._meta.model_name or ''), ())
    hidden_lang_fields = _hidden_translation_field_names(type(obj))
    data: dict[str, Any] = {}
    for field in obj._meta.concrete_fields:
        name = field.name
        if name not in allowed or name in SECRET_FIELD_NAMES or name in hidden_lang_fields:
            continue
        if _is_file_field(field):
            data[f'has_{name}'] = bool(getattr(obj, name, None))
            continue
        if _is_member_fk(field):
            member_id = getattr(obj, field.attname, None)
            if member_id is not None:
                related_member = getattr(obj, name, None)
                if related_member is not None:
                    data[f'{name}_handle'] = handle_ctx.derive_for_member(related_member)
                else:
                    data[f'{name}_handle'] = handle_ctx.derive('members', 'member', member_id)
            else:
                data[f'{name}_handle'] = None
            continue
        if isinstance(field, (models.ForeignKey, models.OneToOneField)):
            data[field.attname] = _to_json_value(getattr(obj, field.attname, None))
            continue
        data[name] = _to_json_value(getattr(obj, name, None))
    return data


def sanitize_arguments_for_audit(arguments: dict[str, Any] | None) -> str:
    """Store only coarse, bounded metadata, never submitted values or keys."""
    summary: dict[str, int | bool] = {}
    if arguments:
        data = arguments.get('data')
        if isinstance(data, dict):
            summary['data_field_count'] = min(len(data), 100)
        if 'search' in arguments:
            summary['search_provided'] = True
        if 'cursor' in arguments:
            summary['cursor_provided'] = True
    return json.dumps(summary)
