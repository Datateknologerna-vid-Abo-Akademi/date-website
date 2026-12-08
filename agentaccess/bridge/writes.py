"""Form-backed generic writes and curated write handlers for the admin bridge."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.contrib import admin
from django.db import models, transaction
from django.forms import BaseForm, ModelForm, MultiWidget
from django.http import HttpRequest
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time

from agentaccess.auth import ResolvedToken
from core.admin import get_admin_translation_languages

from .common import (
    GENERIC_WRITE_FIELDS,
    ToolExecutionError,
    get_admin_form,
    is_member_fk,
    writable_fields_for_form,
)


def _format_form_errors(form: BaseForm) -> dict[str, list[str]]:
    return {field_name: [str(e) for e in error_list] for field_name, error_list in form.errors.items()}


def _format_subwidget_value(val: Any) -> Any:
    if hasattr(val, 'isoformat'):
        return val.isoformat()
    return val


def _assign_form_field_value(data: dict[str, Any], field_name: str, form_field: Any, value: Any) -> None:
    widget = form_field.widget
    if not isinstance(widget, MultiWidget):
        data[field_name] = '' if value is None else value
        return

    suffixes = widget.widgets_names  # type: ignore[attr-defined]
    try:
        parsed = value
        if isinstance(value, str):
            parsed = parse_datetime(value) or parse_date(value) or parse_time(value) or value
        parts = None if value is None else widget.decompress(parsed)
        if parts is None:
            parts = [''] * len(suffixes)
        data.update(
            (f'{field_name}{suffix}', '' if part is None else _format_subwidget_value(part))
            for suffix, part in zip(suffixes, parts, strict=True)
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise ToolExecutionError('validation_failed', 'Invalid value for a compound form field.') from exc


def _validate_submitted_fields(base_form: BaseForm, updates: dict[str, Any], allowed_fields: set[str]) -> None:
    if any(
        key not in allowed_fields or key not in base_form.fields or base_form.fields[key].disabled for key in updates
    ):
        raise ToolExecutionError('validation_failed', 'One or more submitted fields are unsupported or read-only.')


def _build_form_data(
    base_form: ModelForm[Any],
    *,
    updates: dict[str, Any],
    allowed_fields: set[str],
    actor_member: Any,
) -> dict[str, Any]:
    """Prepare admin POST data using the actual form and preserving untouched values."""
    _validate_submitted_fields(base_form, updates, allowed_fields)
    data: dict[str, Any] = {}
    for name, form_field in base_form.fields.items():
        if form_field.disabled:
            continue
        # Browser widgets can round timestamps on display. Submit the stored
        # precision for untouched fields instead of rounding it into a change.
        value = (
            base_form.initial[name] if name in base_form.initial else base_form.get_initial_for_field(form_field, name)
        )
        if value is not None:
            _assign_form_field_value(data, name, form_field, value)

    # Assign the token owner where a form needs a member FK on creation.
    if base_form.instance._state.adding:
        for model_field in base_form.instance._meta.concrete_fields:
            member_form_field = base_form.fields.get(model_field.name)
            if member_form_field is not None and not member_form_field.disabled and is_member_fk(model_field):
                _assign_form_field_value(data, model_field.name, member_form_field, actor_member.pk)

    for name, value in updates.items():
        _assign_form_field_value(data, name, base_form.fields[name], value)
    return data


def _sync_default_language_aliases(
    base_form: BaseForm,
    data: dict[str, Any],
    updates: dict[str, Any],
    allowed: set[str],
) -> None:
    """Keep base and default-language translated fields consistent on single-language forms."""
    default_lang = getattr(settings, 'LANGUAGE_CODE', 'sv')
    for name in allowed:
        translated = f'{name}_{default_lang}'
        if translated not in base_form.fields:
            continue
        if name in updates:
            if translated not in updates:
                _assign_form_field_value(data, translated, base_form.fields[translated], updates[name])
            elif updates[name] != updates[translated]:
                raise ToolExecutionError('validation_failed', 'Translated field aliases must agree.')
    for name in allowed:
        base_name, _, lang = name.rpartition('_')
        if lang == default_lang and base_name in base_form.fields and name in updates and base_name not in updates:
            _assign_form_field_value(data, base_name, base_form.fields[base_name], updates[name])


def _save_admin_form(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    instance: models.Model | None,
    updates: dict[str, Any],
    policy: set[str],
    *,
    validation_message: str = 'Admin form validation failed.',
    touch_modified_time: bool = False,
) -> tuple[Any, list[str]]:
    if model_admin.get_inlines(request, instance):
        raise ToolExecutionError('validation_failed', 'This admin form requires inline handling.')
    change = instance is not None
    form_class = get_admin_form(model_admin, request, instance, change=change)
    base_form = form_class(instance=instance)
    fields = writable_fields_for_form(model, base_form, allowed=policy)
    allowed = {field.name for field in fields}
    data = _build_form_data(base_form, updates=updates, allowed_fields=allowed, actor_member=resolved.member)
    _sync_default_language_aliases(base_form, data, updates, allowed)

    form = form_class(data=data, instance=base_form.instance)
    _validate_submitted_fields(form, updates, allowed)
    before = {field.name: field.value_from_object(form.instance) for field in fields}
    if not form.is_valid():
        raise ToolExecutionError('validation_failed', validation_message, details={'errors': _format_form_errors(form)})

    saved = model_admin.save_form(request, form, change=change)
    if touch_modified_time:
        saved.modified_time = timezone.now()
    model_admin.save_model(request, saved, form, change=change)
    model_admin.save_related(request, form, [], change=change)

    persisted = model._base_manager.using(saved._state.db).get(pk=saved.pk)
    changed = sorted(field.name for field in fields if before[field.name] != field.value_from_object(persisted))
    return saved, changed


def _staticpage_allowed_fields() -> set[str]:
    langs = get_admin_translation_languages() or (getattr(settings, 'LANGUAGE_CODE', 'sv'),)
    allowed = {'slug', 'members_only'}
    for lang in langs:
        allowed.add(f'title_{lang}')
        allowed.add(f'content_{lang}')
    return allowed


def handle_staticpage_create(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    allowed = _staticpage_allowed_fields()
    with transaction.atomic():
        obj, changed = _save_admin_form(
            model,
            model_admin,
            request,
            resolved,
            None,
            arguments,
            allowed,
            validation_message='Static page validation failed.',
        )
        model_admin.log_addition(request, obj, f'Added via MCP ({resolved.client_name}): {", ".join(changed)}')

    return (
        {
            'id': obj.pk,
            'slug': obj.slug,
            'action': 'created',
            'changed_fields': changed,
        },
        str(obj.pk),
    )


def handle_staticpage_update(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    slug = str(arguments.get('slug') or '').strip()
    if not slug:
        raise ToolExecutionError('validation_failed', 'slug is required.')

    allowed = _staticpage_allowed_fields()
    with transaction.atomic():
        obj = model_admin.get_queryset(request).filter(slug=slug).first()
        if obj is None:
            raise ToolExecutionError('not_found', 'Static page not found.')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to change this static page.')

        updates = {key: value for key, value in arguments.items() if key != 'slug'}
        updated_obj, changed = _save_admin_form(
            model,
            model_admin,
            request,
            resolved,
            obj,
            updates,
            allowed - {'slug'},
            validation_message='Static page validation failed.',
            touch_modified_time=True,
        )
        model_admin.log_change(
            request,
            updated_obj,
            f'Changed via MCP ({resolved.client_name}): {", ".join(changed) or "no fields"}',
        )

    return (
        {
            'id': updated_obj.pk,
            'slug': updated_obj.slug,
            'action': 'updated',
            'changed_fields': changed,
        },
        str(updated_obj.pk),
    )


def handle_member_toggle(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
    *,
    activate: bool,
) -> tuple[dict[str, Any], str]:
    handle = str(arguments.get('handle') or '').strip()
    if not handle:
        raise ToolExecutionError('validation_failed', 'handle is required.')

    member_pk = resolved.handle_context.resolve_member_pk(handle)
    if member_pk is None:
        raise ToolExecutionError('not_found', 'Unknown member handle.')

    with transaction.atomic():
        qs = model_admin.get_queryset(request).filter(pk=member_pk)
        obj = qs.first()
        if obj is None:
            raise ToolExecutionError('not_found', 'Member not found.')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to modify this member.')

        was_active = obj.is_active
        action_fn = getattr(model_admin, 'activate_user' if activate else 'deactivate_user')
        action_fn(request, qs)
        obj.refresh_from_db(fields=['is_active'])
        label = 'Activated' if activate else 'Deactivated'
        model_admin.log_change(request, obj, f'{label} via MCP ({resolved.client_name})')

    return (
        {
            'handle': handle,
            'action': 'activated' if activate else 'deactivated',
            'changed_fields': ['is_active'] if was_active != obj.is_active else [],
        },
        handle,
    )


def handle_generic_create(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    raw_data = arguments.get('data')
    if not isinstance(raw_data, dict):
        raise ToolExecutionError('validation_failed', 'data must be an object.')

    with transaction.atomic():
        obj, changed = _save_admin_form(
            model,
            model_admin,
            request,
            resolved,
            None,
            raw_data,
            set(GENERIC_WRITE_FIELDS.get((model._meta.app_label, model._meta.model_name or ''), ())),
        )
        model_admin.log_addition(request, obj, f'Added via MCP ({resolved.client_name}): {", ".join(changed)}')

    return (
        {
            'id': obj.pk,
            'action': 'created',
            'changed_fields': changed,
        },
        str(obj.pk),
    )


def handle_generic_update(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    obj_id = arguments.get('id')
    raw_data = arguments.get('data')
    if obj_id is None or obj_id == '':
        raise ToolExecutionError('validation_failed', 'id is required.')
    if not isinstance(raw_data, dict):
        raise ToolExecutionError('validation_failed', 'data must be an object.')

    with transaction.atomic():
        try:
            obj = model_admin.get_queryset(request).filter(pk=obj_id).first()
        except (TypeError, ValueError) as exc:
            raise ToolExecutionError('validation_failed', 'Invalid id.') from exc
        if obj is None:
            raise ToolExecutionError('not_found', 'Object not found.')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to change this object.')

        updated_obj, changed = _save_admin_form(
            model,
            model_admin,
            request,
            resolved,
            obj,
            raw_data,
            set(GENERIC_WRITE_FIELDS.get((model._meta.app_label, model._meta.model_name or ''), ())),
        )
        model_admin.log_change(
            request,
            updated_obj,
            f'Changed via MCP ({resolved.client_name}): {", ".join(changed) or "no fields"}',
        )

    return (
        {
            'id': updated_obj.pk,
            'action': 'updated',
            'changed_fields': changed,
        },
        str(updated_obj.pk),
    )
