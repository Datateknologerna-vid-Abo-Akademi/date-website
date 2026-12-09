"""Privacy-preserving model serialization and public re-exports for policy/handles."""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, time
from decimal import Decimal
from typing import Any
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import models

from .handles import HandleContext, derive_handle, get_oauth_token_handle_key
from .privacy_policy import (
    GENERIC_READ_FIELDS,
    PERSONAL_DATA_MODELS,
    PERSONAL_DATA_SAFE_SEARCH_FIELDS,
    SAFE_SEARCH_FIELDS,
    SECRET_FIELD_NAMES,
    is_model_exposed,
    is_personal_data_model,
    sanitize_arguments_for_audit,
)

MemberModel = get_user_model()

__all__ = [
    'GENERIC_READ_FIELDS',
    'HandleContext',
    'PERSONAL_DATA_MODELS',
    'PERSONAL_DATA_SAFE_SEARCH_FIELDS',
    'SAFE_SEARCH_FIELDS',
    'SECRET_FIELD_NAMES',
    'derive_handle',
    'get_oauth_token_handle_key',
    'is_model_exposed',
    'is_personal_data_model',
    'sanitize_arguments_for_audit',
    'serialize_instance',
]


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


def _serialize_member(member: Any, handle_ctx: HandleContext) -> dict[str, Any]:
    handle = handle_ctx.derive_for_member(member)
    membership_type = getattr(member, 'membership_type', None)
    has_active_sub = (
        bool(member._mcp_has_active_sub)
        if hasattr(member, '_mcp_has_active_sub')
        else member.active_payment is not None
    )
    return {
        'handle': handle,
        'membership_type': membership_type.name if membership_type is not None else None,
        'is_active': bool(member.is_active),
        'has_active_subscription': has_active_sub,
        'groups': sorted(group.name for group in member.groups.all()),
        'year_of_admission': member.year_of_admission,
        'archive_access_eligible': bool(member.archive_access_eligible),
    }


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


_PERSONAL_DATA_SERIALIZERS: dict[tuple[str, str], Callable[[Any, HandleContext], dict[str, Any]]] = {
    ('members', 'member'): _serialize_member,
    ('members', 'subscriptionpayment'): _serialize_subscription_payment,
    ('billing', 'eventinvoice'): _serialize_event_invoice,
    ('expenses', 'expenseclaim'): _serialize_expense_claim,
    ('expenses', 'expensesignature'): _serialize_expense_signature,
    ('attendance', 'attendancechange'): _serialize_attendance_change,
    ('attendance', 'nonmemberattendee'): _serialize_non_member_attendee,
    ('events', 'eventattendees'): _serialize_event_attendee,
    ('booking', 'booking'): _serialize_booking,
    ('functionaries', 'functionary'): _serialize_functionary,
    ('ctf', 'guess'): _serialize_ctf_guess,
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


def serialize_instance(obj: models.Model, handle_ctx: HandleContext) -> dict[str, Any]:
    """Serialize a model instance strictly through allowlists and pseudonymous handles."""
    if not is_model_exposed(type(obj)):
        return {}
    key = (obj._meta.app_label, obj._meta.model_name or '')
    serializer = _PERSONAL_DATA_SERIALIZERS.get(key)
    if serializer is not None:
        return serializer(obj, handle_ctx)
    return _serialize_generic_content_model(obj, handle_ctx)
