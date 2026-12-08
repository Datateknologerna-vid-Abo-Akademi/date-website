from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import mcp_types as types
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.db import models, transaction
from django.db.models import Q
from django.forms import BaseForm, ModelForm, MultiWidget
from django.http import HttpRequest
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time

from core.admin import get_admin_translation_languages

from .auth import ResolvedToken
from .models import AgentAuditLog
from .privacy import (
    PERSONAL_DATA_SAFE_SEARCH_FIELDS,
    SECRET_FIELD_NAMES,
    is_model_exposed,
    is_personal_data_model,
    serialize_instance,
)
from .scopes import is_app_exposed, required_scope_for

MemberModel = get_user_model()

MAX_PAGE_SIZE = 50


class ToolExecutionError(Exception):
    """Structured tool error mapped to a stable MCP error code."""

    def __init__(self, code: str, message: str, *, details: dict[str, Any] | None = None, audit_outcome: str = ''):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.audit_outcome = audit_outcome or code


class MessageSink:
    """In-memory message storage so ModelAdmin.message_user() works without MessageMiddleware."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    def add(self, level: int, message: str, extra_tags: str = '') -> None:
        self.messages.append(str(message))

    def __iter__(self):
        return iter(self.messages)


def build_synthetic_request(member: Any, *, method: str = 'GET', data: dict[str, Any] | None = None) -> HttpRequest:
    request = HttpRequest()
    request.method = method
    request.user = member
    request.META['SERVER_NAME'] = 'localhost'
    request.META['SERVER_PORT'] = '443'
    request._messages = MessageSink()  # type: ignore[attr-defined]
    if method == 'POST' and data is not None:
        request.POST = data  # type: ignore[assignment]
    return request


@dataclass(frozen=True)
class ToolSpec:
    name: str
    app_label: str
    model_name: str
    scope_action: str  # 'read', 'write', 'delete'
    audit_action: str
    tool: types.Tool
    model: type[models.Model] | None = None
    # list, get, create, update, delete, staticpage_create, staticpage_update, member_activate, member_deactivate
    handler_kind: str = ''

    @property
    def required_scope(self) -> str:
        return required_scope_for(self.scope_action, self.app_label)


def _encode_cursor(offset: int) -> str:
    raw = json.dumps({'o': offset}, separators=(',', ':')).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii')


def _decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode('ascii')).decode('utf-8'))
        offset = int(payload['o'])
        if offset < 0:
            raise ValueError('negative offset')
        return offset
    except Exception as exc:
        raise ToolExecutionError('validation_failed', 'Invalid pagination cursor.') from exc


def _is_member_fk(field: models.Field) -> bool:
    return isinstance(field, (models.ForeignKey, models.OneToOneField)) and field.related_model is MemberModel


def _field_json_schema(field: models.Field) -> dict[str, Any]:
    if isinstance(field, models.BooleanField):
        return {'type': 'boolean'}
    if isinstance(field, (models.IntegerField, models.AutoField)):
        return {'type': 'integer'}
    if isinstance(field, models.FloatField):
        return {'type': 'number'}
    if isinstance(field, models.DecimalField):
        return {'type': ['string', 'number']}
    if isinstance(field, models.DateTimeField):
        return {'type': 'string', 'format': 'date-time'}
    if isinstance(field, models.DateField):
        return {'type': 'string', 'format': 'date'}
    if isinstance(field, (models.ForeignKey, models.OneToOneField)):
        return {'type': ['integer', 'string', 'null']}
    schema: dict[str, Any] = {'type': 'string'}
    if getattr(field, 'null', False):
        schema = {'type': ['string', 'null']}
    return schema


def _writable_fields_for_model(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
) -> list[models.Field]:
    readonly = set(model_admin.get_readonly_fields(request))
    exclude = set(model_admin.get_exclude(request) or ())
    active_langs = {code for code, _label in getattr(settings, 'LANGUAGES', ())}
    all_langs = {code for code, _label in getattr(settings, 'ALL_LANGUAGES', ())}
    inactive_langs = all_langs - active_langs
    field_names = {f.name for f in model._meta.concrete_fields}

    # Skip base modeltranslation field if translated variants exist (use title_<lang> directly).
    translated_bases: set[str] = set()
    for name in field_names:
        for lang in all_langs:
            suffix = f'_{lang}'
            if name.endswith(suffix) and name[: -len(suffix)] in field_names:
                translated_bases.add(name[: -len(suffix)])

    writable: list[models.Field] = []
    for field in model._meta.concrete_fields:
        name = field.name
        if field.primary_key or not field.editable:
            continue
        if name in readonly or name in exclude or name in SECRET_FIELD_NAMES:
            continue
        if isinstance(field, models.FileField):
            continue
        if _is_member_fk(field):
            # Never allow passing a member/user id as a tool argument.
            continue
        if name in translated_bases and getattr(settings, 'ENABLE_LANGUAGE_FEATURES', False):
            continue
        if any(name.endswith(f'_{lang}') and name[: -(len(lang) + 1)] in field_names for lang in inactive_langs):
            continue
        writable.append(field)
    return writable


def _model_has_inlines(model_admin: admin.ModelAdmin) -> bool:
    return bool(getattr(model_admin, 'inlines', ()))


def _is_curated_staticpage(model: type[models.Model]) -> bool:
    return model._meta.app_label == 'staticpages' and model._meta.model_name == 'staticpage'


def _error_output_schema_fragment() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'code': {'type': 'string'},
            'message': {'type': 'string'},
            'details': {'type': 'object'},
        },
        'required': ['code', 'message'],
    }


def _list_output_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'items': {'type': 'array', 'items': {'type': 'object'}},
            'next_cursor': {'type': ['string', 'null']},
            'count': {'type': 'integer'},
        },
        'required': ['items', 'next_cursor', 'count'],
    }


def _get_output_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'item': {'type': 'object'},
        },
        'required': ['item'],
    }


def _write_output_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'id': {'type': ['integer', 'string']},
            'action': {'type': 'string'},
            'changed_fields': {'type': 'array', 'items': {'type': 'string'}},
        },
        'required': ['id', 'action', 'changed_fields'],
    }


def _delete_output_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'id': {'type': ['integer', 'string']},
            'deleted': {'type': 'boolean'},
            'deleted_counts': {'type': 'object'},
        },
        'required': ['id', 'deleted', 'deleted_counts'],
    }


def _member_action_output_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'handle': {'type': 'string'},
            'action': {'type': 'string'},
            'changed_fields': {'type': 'array', 'items': {'type': 'string'}},
        },
        'required': ['handle', 'action', 'changed_fields'],
    }


def _staticpage_write_input_schema(*, is_update: bool) -> dict[str, Any]:
    langs = get_admin_translation_languages() or (getattr(settings, 'LANGUAGE_CODE', 'sv'),)
    properties: dict[str, Any] = {
        'slug': {'type': 'string', 'description': 'Unique URL slug for the static page.'},
        'members_only': {'type': 'boolean', 'description': 'Require login to view the page.'},
    }
    for lang in langs:
        properties[f'title_{lang}'] = {'type': 'string', 'description': f'Page title ({lang}).'}
        properties[f'content_{lang}'] = {'type': 'string', 'description': f'Page HTML content ({lang}).'}
    default_lang = getattr(settings, 'LANGUAGE_CODE', 'sv')
    required = ['slug'] if is_update else ['slug', f'title_{default_lang}']
    return {
        'type': 'object',
        'properties': properties,
        'required': required,
        'additionalProperties': False,
    }


def build_all_tool_specs(request: HttpRequest | None = None) -> dict[str, ToolSpec]:
    """Build the full catalog of MCP tools for the installed admin models.

    If ``request`` is provided, uses it for admin form field introspection;
    permission filtering happens separately per caller.
    """
    specs: dict[str, ToolSpec] = {}
    for model, model_admin in sorted(
        admin.site._registry.items(),
        key=lambda pair: (pair[0]._meta.app_label, pair[0]._meta.model_name),
    ):
        if not is_model_exposed(model):
            continue

        app_label = model._meta.app_label
        model_name = model._meta.model_name or ''
        verbose_plural = str(model._meta.verbose_name_plural)
        verbose_single = str(model._meta.verbose_name)
        personal = is_personal_data_model(model)
        is_member_model = app_label == 'members' and model_name == 'member'

        # 1. Generic list tool
        list_name = f'{app_label}_{model_name}_list'
        list_tool = types.Tool(
            name=list_name,
            description=f'List {verbose_plural} ({app_label}.{model_name}) with optional search and cursor pagination.',
            input_schema={
                'type': 'object',
                'properties': {
                    'search': {'type': 'string', 'description': 'Optional search query.'},
                    'cursor': {'type': 'string', 'description': 'Opaque pagination cursor from a previous page.'},
                    'limit': {
                        'type': 'integer',
                        'minimum': 1,
                        'maximum': MAX_PAGE_SIZE,
                        'default': MAX_PAGE_SIZE,
                        'description': f'Page size (1-{MAX_PAGE_SIZE}).',
                    },
                },
                'additionalProperties': False,
            },
            output_schema=_list_output_schema(),
            annotations=types.ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        )
        specs[list_name] = ToolSpec(
            name=list_name,
            app_label=app_label,
            model_name=model_name,
            scope_action='read',
            audit_action=AgentAuditLog.ACTION_READ,
            tool=list_tool,
            model=model,
            handler_kind='list',
        )

        # 2. Generic get tool
        get_name = f'{app_label}_{model_name}_get'
        if is_member_model:
            get_input_schema: dict[str, Any] = {
                'type': 'object',
                'properties': {
                    'handle': {'type': 'string', 'description': 'Pseudonymous member handle (e.g. m_7c3f9a2b41de).'},
                },
                'required': ['handle'],
                'additionalProperties': False,
            }
        else:
            get_input_schema = {
                'type': 'object',
                'properties': {
                    'id': {'type': ['integer', 'string'], 'description': f'Primary key of the {verbose_single}.'},
                },
                'required': ['id'],
                'additionalProperties': False,
            }
        get_tool = types.Tool(
            name=get_name,
            description=f'Fetch a single {verbose_single} ({app_label}.{model_name}).',
            input_schema=get_input_schema,
            output_schema=_get_output_schema(),
            annotations=types.ToolAnnotations(
                read_only_hint=True,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        )
        specs[get_name] = ToolSpec(
            name=get_name,
            app_label=app_label,
            model_name=model_name,
            scope_action='read',
            audit_action=AgentAuditLog.ACTION_READ,
            tool=get_tool,
            model=model,
            handler_kind='get',
        )

        # 3. Curated staticpages create/update by slug
        if _is_curated_staticpage(model):
            create_name = 'staticpages_staticpage_create'
            specs[create_name] = ToolSpec(
                name=create_name,
                app_label='staticpages',
                model_name='staticpage',
                scope_action='write',
                audit_action=AgentAuditLog.ACTION_CREATE,
                model=model,
                handler_kind='staticpage_create',
                tool=types.Tool(
                    name=create_name,
                    description='Create a static page by slug with enabled language fields and members_only.',
                    input_schema=_staticpage_write_input_schema(is_update=False),
                    output_schema={
                        'type': 'object',
                        'properties': {
                            'id': {'type': 'integer'},
                            'slug': {'type': 'string'},
                            'action': {'type': 'string'},
                            'changed_fields': {'type': 'array', 'items': {'type': 'string'}},
                        },
                        'required': ['id', 'slug', 'action', 'changed_fields'],
                    },
                    annotations=types.ToolAnnotations(
                        read_only_hint=False,
                        destructive_hint=False,
                        idempotent_hint=False,
                        open_world_hint=False,
                    ),
                ),
            )
            update_name = 'staticpages_staticpage_update'
            specs[update_name] = ToolSpec(
                name=update_name,
                app_label='staticpages',
                model_name='staticpage',
                scope_action='write',
                audit_action=AgentAuditLog.ACTION_UPDATE,
                model=model,
                handler_kind='staticpage_update',
                tool=types.Tool(
                    name=update_name,
                    description='Update an existing static page by slug with enabled language fields and members_only.',
                    input_schema=_staticpage_write_input_schema(is_update=True),
                    output_schema={
                        'type': 'object',
                        'properties': {
                            'id': {'type': 'integer'},
                            'slug': {'type': 'string'},
                            'action': {'type': 'string'},
                            'changed_fields': {'type': 'array', 'items': {'type': 'string'}},
                        },
                        'required': ['id', 'slug', 'action', 'changed_fields'],
                    },
                    annotations=types.ToolAnnotations(
                        read_only_hint=False,
                        destructive_hint=False,
                        idempotent_hint=True,
                        open_world_hint=False,
                    ),
                ),
            )

        # 4. Curated member actions (activate/deactivate by handle)
        if is_member_model:
            for tool_name, kind, desc in (
                (
                    'member_activate',
                    'member_activate',
                    'Activate a member by pseudonymous handle using the admin activate_user action.',
                ),
                (
                    'member_deactivate',
                    'member_deactivate',
                    'Deactivate a member by pseudonymous handle using the admin deactivate_user action.',
                ),
            ):
                specs[tool_name] = ToolSpec(
                    name=tool_name,
                    app_label='members',
                    model_name='member',
                    scope_action='write',
                    audit_action=AgentAuditLog.ACTION_ACTION,
                    model=model,
                    handler_kind=kind,
                    tool=types.Tool(
                        name=tool_name,
                        description=desc,
                        input_schema={
                            'type': 'object',
                            'properties': {
                                'handle': {
                                    'type': 'string',
                                    'description': 'Pseudonymous member handle (e.g. m_7c3f9a2b41de).',
                                },
                            },
                            'required': ['handle'],
                            'additionalProperties': False,
                        },
                        output_schema=_member_action_output_schema(),
                        annotations=types.ToolAnnotations(
                            read_only_hint=False,
                            destructive_hint=False,
                            idempotent_hint=True,
                            open_world_hint=False,
                        ),
                    ),
                )

        # 5. Generic writes & deletes (non-personal-data models with NO inlines)
        if not personal and not _model_has_inlines(model_admin):
            if not _is_curated_staticpage(model):
                if request is not None:
                    writable_fields = _writable_fields_for_model(model, model_admin, request)
                else:
                    writable_fields = [
                        f
                        for f in model._meta.concrete_fields
                        if not f.primary_key
                        and f.editable
                        and f.name not in SECRET_FIELD_NAMES
                        and not isinstance(f, models.FileField)
                        and not _is_member_fk(f)
                    ]
                field_props = {f.name: _field_json_schema(f) for f in writable_fields}

                create_name = f'{app_label}_{model_name}_create'
                specs[create_name] = ToolSpec(
                    name=create_name,
                    app_label=app_label,
                    model_name=model_name,
                    scope_action='write',
                    audit_action=AgentAuditLog.ACTION_CREATE,
                    model=model,
                    handler_kind='create',
                    tool=types.Tool(
                        name=create_name,
                        description=(
                            f'Create a new {verbose_single} ({app_label}.{model_name}) via its ModelAdmin form.'
                        ),
                        input_schema={
                            'type': 'object',
                            'properties': {
                                'data': {
                                    'type': 'object',
                                    'properties': field_props,
                                    'description': 'Field values to submit to the admin form.',
                                },
                            },
                            'required': ['data'],
                            'additionalProperties': False,
                        },
                        output_schema=_write_output_schema(),
                        annotations=types.ToolAnnotations(
                            read_only_hint=False,
                            destructive_hint=False,
                            idempotent_hint=False,
                            open_world_hint=False,
                        ),
                    ),
                )

                update_name = f'{app_label}_{model_name}_update'
                specs[update_name] = ToolSpec(
                    name=update_name,
                    app_label=app_label,
                    model_name=model_name,
                    scope_action='write',
                    audit_action=AgentAuditLog.ACTION_UPDATE,
                    model=model,
                    handler_kind='update',
                    tool=types.Tool(
                        name=update_name,
                        description=(
                            f'Update an existing {verbose_single} ({app_label}.{model_name}) via its ModelAdmin form.'
                        ),
                        input_schema={
                            'type': 'object',
                            'properties': {
                                'id': {'type': ['integer', 'string'], 'description': 'Primary key of the object.'},
                                'data': {
                                    'type': 'object',
                                    'properties': field_props,
                                    'description': 'Fields to update.',
                                },
                            },
                            'required': ['id', 'data'],
                            'additionalProperties': False,
                        },
                        output_schema=_write_output_schema(),
                        annotations=types.ToolAnnotations(
                            read_only_hint=False,
                            destructive_hint=False,
                            idempotent_hint=True,
                            open_world_hint=False,
                        ),
                    ),
                )

            delete_name = f'{app_label}_{model_name}_delete'
            specs[delete_name] = ToolSpec(
                name=delete_name,
                app_label=app_label,
                model_name=model_name,
                scope_action='delete',
                audit_action=AgentAuditLog.ACTION_DELETE,
                model=model,
                handler_kind='delete',
                tool=types.Tool(
                    name=delete_name,
                    description=(
                        f'Delete a {verbose_single} ({app_label}.{model_name}) after cascade permission checks.'
                    ),
                    input_schema={
                        'type': 'object',
                        'properties': {
                            'id': {
                                'type': ['integer', 'string'],
                                'description': 'Primary key of the object to delete.',
                            },
                        },
                        'required': ['id'],
                        'additionalProperties': False,
                    },
                    output_schema=_delete_output_schema(),
                    annotations=types.ToolAnnotations(
                        read_only_hint=False,
                        destructive_hint=True,
                        idempotent_hint=False,
                        open_world_hint=False,
                    ),
                ),
            )

    return specs


def resolve_tool_spec_by_name(tool_name: str) -> ToolSpec | None:
    """Resolve a tool name to its ToolSpec (without permission checks)."""
    return build_all_tool_specs().get(tool_name)


def _member_has_tool_permission(spec: ToolSpec, model_admin: admin.ModelAdmin, request: HttpRequest) -> bool:
    if spec.handler_kind in ('list', 'get'):
        return bool(model_admin.has_view_permission(request))
    if spec.handler_kind in ('create', 'staticpage_create'):
        return bool(model_admin.has_add_permission(request))
    if spec.handler_kind in ('update', 'staticpage_update', 'member_activate', 'member_deactivate'):
        return bool(model_admin.has_change_permission(request))
    if spec.handler_kind == 'delete':
        return bool(model_admin.has_delete_permission(request))
    return False


def list_visible_tools_for_token(resolved: ResolvedToken) -> list[types.Tool]:
    """Return tools the token's scopes AND the member's live Django permissions allow."""
    request = build_synthetic_request(resolved.member, method='GET')
    all_specs = build_all_tool_specs(request=request)
    visible: list[types.Tool] = []
    for spec in all_specs.values():
        if not is_app_exposed(spec.app_label):
            continue
        if spec.required_scope not in resolved.scopes:
            continue
        if spec.model is None or spec.model not in admin.site._registry:
            continue
        model_admin = admin.site._registry[spec.model]
        if not _member_has_tool_permission(spec, model_admin, request):
            continue
        visible.append(spec.tool)
    return visible


def _format_form_errors(form: BaseForm) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    for field_name, error_list in form.errors.items():
        errors[field_name] = [str(e) for e in error_list]
    return errors


def _format_subwidget_value(val: Any) -> Any:
    if hasattr(val, 'strftime'):
        if hasattr(val, 'hour') and hasattr(val, 'year'):
            return val.strftime('%Y-%m-%d %H:%M:%S')
        if hasattr(val, 'year'):
            return val.strftime('%Y-%m-%d')
        if hasattr(val, 'hour'):
            return val.strftime('%H:%M:%S')
    return val


def _assign_form_field_value(data: dict[str, Any], field_name: str, form_field: Any, value: Any) -> None:
    if value is None:
        data.pop(field_name, None)
        if isinstance(form_field.widget, MultiWidget):
            for idx in range(len(form_field.widget.widgets)):
                data.pop(f'{field_name}_{idx}', None)
        return

    if isinstance(form_field.widget, MultiWidget):
        parsed = value
        if isinstance(value, str):
            parsed = parse_datetime(value) or parse_date(value) or parse_time(value) or value
        parts = form_field.widget.decompress(parsed) or ()
        for idx, part in enumerate(parts):
            if part is not None:
                data[f'{field_name}_{idx}'] = _format_subwidget_value(part)
        return

    data[field_name] = value


def _build_form_data(
    form_class: type[ModelForm[Any]],
    *,
    instance: models.Model | None,
    updates: dict[str, Any],
    allowed_fields: set[str],
    actor_member: Any,
) -> dict[str, Any]:
    """Prepare POST-like form data for ModelAdmin.get_form(), preserving untouched values on update."""
    # Reject attempts to pass member/user IDs or disallowed fields.
    unknown_or_forbidden = [k for k in updates if k not in allowed_fields]
    if unknown_or_forbidden:
        raise ToolExecutionError(
            'validation_failed',
            f'Unsupported or read-only field(s): {", ".join(sorted(unknown_or_forbidden))}',
            details={'fields': sorted(unknown_or_forbidden)},
        )

    data: dict[str, Any] = {}
    base_form = form_class(instance=instance) if instance is not None else form_class()

    for field_name, form_field in base_form.fields.items():
        if instance is not None:
            current_val = base_form.initial.get(field_name)
            if current_val is None and hasattr(instance, field_name):
                model_field = next((f for f in instance._meta.concrete_fields if f.name == field_name), None)
                if isinstance(model_field, (models.ForeignKey, models.OneToOneField)):
                    current_val = getattr(instance, model_field.attname, None)
                else:
                    current_val = getattr(instance, field_name, None)
            if current_val is not None:
                _assign_form_field_value(data, field_name, form_field, current_val)
        elif form_field.initial is not None:
            initial = form_field.initial() if callable(form_field.initial) else form_field.initial
            if initial is not None:
                _assign_form_field_value(data, field_name, form_field, initial)

    # If the form includes a member FK field (e.g. author), force it to the token owner on create
    # and keep the existing value on update so no tool ever accepts an arbitrary user id.
    model = form_class._meta.model  # type: ignore[attr-defined]
    for model_field in model._meta.concrete_fields:
        if model_field.name in base_form.fields and _is_member_fk(model_field):
            if instance is None:
                _assign_form_field_value(data, model_field.name, base_form.fields[model_field.name], actor_member.pk)
            else:
                existing_id = getattr(instance, model_field.attname, None)
                if existing_id is not None:
                    _assign_form_field_value(data, model_field.name, base_form.fields[model_field.name], existing_id)

    for key, val in updates.items():
        if key in base_form.fields:
            _assign_form_field_value(data, key, base_form.fields[key], val)
        elif val is not None:
            data[key] = val

    return data


def _apply_safe_search(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    queryset: models.QuerySet,
    search_term: str,
) -> models.QuerySet:
    term = search_term.strip()
    if not term:
        return queryset
    if is_personal_data_model(model):
        safe_fields = PERSONAL_DATA_SAFE_SEARCH_FIELDS.get(
            (model._meta.app_label, model._meta.model_name or ''),
            (),
        )
        if not safe_fields:
            return queryset
        query = Q()
        for field_name in safe_fields:
            query |= Q(**{f'{field_name}__icontains': term})
        return queryset.filter(query)

    qs, may_have_duplicates = model_admin.get_search_results(request, queryset, term)
    if may_have_duplicates:
        qs = qs.distinct()
    return qs


def execute_tool_sync(
    *,
    resolved: ResolvedToken,
    tool_name: str,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str, str, str, str]:
    """Execute an MCP tool synchronously against Django's ModelAdmin layer.

    Returns ``(result_payload, app_label, model_name, object_pk_or_handle, audit_action)``.
    Raises ``ToolExecutionError`` on permission, scope, validation, or not-found errors.
    """
    spec = resolve_tool_spec_by_name(tool_name)
    if spec is None or spec.model is None or spec.model not in admin.site._registry:
        raise ToolExecutionError('not_found', f'Unknown tool: {tool_name}')

    if spec.required_scope not in resolved.scopes:
        raise ToolExecutionError(
            'insufficient_scope',
            f'Missing required scope: {spec.required_scope}',
            details={'required_scope': spec.required_scope},
        )

    model = spec.model
    model_admin = admin.site._registry[model]
    http_method = 'GET' if spec.scope_action == 'read' else 'POST'
    request = build_synthetic_request(resolved.member, method=http_method)

    if not _member_has_tool_permission(spec, model_admin, request):
        raise ToolExecutionError(
            'permission_denied',
            f'Member does not have admin permission for {tool_name}.',
        )

    if spec.handler_kind == 'list':
        payload = _handle_list(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, '', spec.audit_action

    if spec.handler_kind == 'get':
        payload, obj_ref = _handle_get(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'staticpage_create':
        payload, obj_ref = _handle_staticpage_create(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'staticpage_update':
        payload, obj_ref = _handle_staticpage_update(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind in ('member_activate', 'member_deactivate'):
        payload, handle = _handle_member_toggle(
            model,
            model_admin,
            request,
            resolved,
            arguments,
            activate=(spec.handler_kind == 'member_activate'),
        )
        return payload, spec.app_label, spec.model_name, handle, spec.audit_action

    if spec.handler_kind == 'create':
        payload, obj_ref = _handle_generic_create(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'update':
        payload, obj_ref = _handle_generic_update(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'delete':
        payload, obj_ref = _handle_generic_delete(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    raise ToolExecutionError('not_found', f'Unsupported tool: {tool_name}')


def _handle_list(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    raw_limit = arguments.get('limit', MAX_PAGE_SIZE)
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError) as exc:
        raise ToolExecutionError('validation_failed', 'limit must be an integer.') from exc
    limit = max(1, min(limit, MAX_PAGE_SIZE))

    offset = _decode_cursor(arguments.get('cursor'))
    search = str(arguments.get('search') or '')

    qs = model_admin.get_queryset(request)
    if search:
        qs = _apply_safe_search(model, model_admin, request, qs, search)

    # Ensure deterministic ordering for cursor pagination.
    if not qs.ordered:
        qs = qs.order_by('pk')

    rows = list(qs[offset : offset + limit + 1])
    has_more = len(rows) > limit
    page_rows = rows[:limit]

    items = []
    for obj in page_rows:
        if not model_admin.has_view_permission(request, obj):
            continue
        items.append(serialize_instance(obj, resolved.handle_context))

    next_cursor = _encode_cursor(offset + limit) if has_more else None
    return {
        'items': items,
        'next_cursor': next_cursor,
        'count': len(items),
    }


def _handle_get(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    qs = model_admin.get_queryset(request)
    is_member = model._meta.app_label == 'members' and model._meta.model_name == 'member'
    if is_member:
        handle = str(arguments.get('handle') or '').strip()
        if not handle:
            raise ToolExecutionError('validation_failed', 'handle is required.')
        member_pk = resolved.handle_context.resolve_member_pk(handle)
        if member_pk is None:
            raise ToolExecutionError('not_found', f'Unknown member handle: {handle}')
        obj = qs.filter(pk=member_pk).first()
        if obj is None:
            raise ToolExecutionError('not_found', f'Member not found: {handle}')
        if not model_admin.has_view_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied for this member.')
        serialized = serialize_instance(obj, resolved.handle_context)
        return {'item': serialized}, handle

    obj_id = arguments.get('id')
    if obj_id is None or obj_id == '':
        raise ToolExecutionError('validation_failed', 'id is required.')
    try:
        obj = qs.filter(pk=obj_id).first()
    except (TypeError, ValueError) as exc:
        raise ToolExecutionError('validation_failed', 'Invalid id.') from exc
    if obj is None:
        raise ToolExecutionError('not_found', f'{model._meta.model_name} with id={obj_id} not found.')
    if not model_admin.has_view_permission(request, obj):
        raise ToolExecutionError('permission_denied', 'Permission denied for this object.')
    serialized = serialize_instance(obj, resolved.handle_context)
    obj_ref = serialized.get('handle') or str(obj.pk)
    return {'item': serialized}, str(obj_ref)


def _staticpage_allowed_fields() -> set[str]:
    langs = get_admin_translation_languages() or (getattr(settings, 'LANGUAGE_CODE', 'sv'),)
    allowed = {'slug', 'members_only'}
    for lang in langs:
        allowed.add(f'title_{lang}')
        allowed.add(f'content_{lang}')
    return allowed


def _handle_staticpage_create(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    allowed = _staticpage_allowed_fields()
    with transaction.atomic():
        FormClass = model_admin.get_form(request, obj=None, change=False)
        form_data = _build_form_data(
            FormClass,
            instance=None,
            updates=arguments,
            allowed_fields=allowed,
            actor_member=resolved.member,
        )
        # Ensure base title/content mirror the default language if modeltranslation form expects them.
        default_lang = getattr(settings, 'LANGUAGE_CODE', 'sv')
        if f'title_{default_lang}' in form_data and 'title' in FormClass.base_fields:
            form_data.setdefault('title', form_data[f'title_{default_lang}'])
        if f'content_{default_lang}' in form_data and 'content' in FormClass.base_fields:
            form_data.setdefault('content', form_data[f'content_{default_lang}'])

        form = FormClass(data=form_data)
        if not form.is_valid():
            raise ToolExecutionError(
                'validation_failed',
                'Static page validation failed.',
                details={'errors': _format_form_errors(form)},
            )
        obj = model_admin.save_form(request, form, change=False)
        model_admin.save_model(request, obj, form, change=False)
        model_admin.save_related(request, form, [], change=False)
        changed = sorted(k for k in arguments if k in allowed)
        change_message = f'Added via MCP ({resolved.client_name}): {", ".join(changed)}'
        model_admin.log_addition(request, obj, change_message)

    return (
        {
            'id': obj.pk,
            'slug': obj.slug,
            'action': 'created',
            'changed_fields': changed,
        },
        str(obj.pk),
    )


def _handle_staticpage_update(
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
            raise ToolExecutionError('not_found', f'StaticPage with slug={slug!r} not found.')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to change this static page.')

        FormClass = model_admin.get_form(request, obj=obj, change=True)
        form_data = _build_form_data(
            FormClass,
            instance=obj,
            updates=arguments,
            allowed_fields=allowed,
            actor_member=resolved.member,
        )
        default_lang = getattr(settings, 'LANGUAGE_CODE', 'sv')
        if f'title_{default_lang}' in form_data and 'title' in FormClass.base_fields:
            form_data['title'] = form_data[f'title_{default_lang}']
        if f'content_{default_lang}' in form_data and 'content' in FormClass.base_fields:
            form_data['content'] = form_data[f'content_{default_lang}']

        form = FormClass(data=form_data, instance=obj)
        if not form.is_valid():
            raise ToolExecutionError(
                'validation_failed',
                'Static page validation failed.',
                details={'errors': _format_form_errors(form)},
            )
        updated_obj = model_admin.save_form(request, form, change=True)
        updated_obj.modified_time = timezone.now()
        model_admin.save_model(request, updated_obj, form, change=True)
        model_admin.save_related(request, form, [], change=True)
        changed = sorted(set(form.changed_data) | {k for k in arguments if k != 'slug' and k in allowed})
        change_message = f'Changed via MCP ({resolved.client_name}): {", ".join(changed) or "no fields"}'
        model_admin.log_change(request, updated_obj, change_message)

    return (
        {
            'id': updated_obj.pk,
            'slug': updated_obj.slug,
            'action': 'updated',
            'changed_fields': changed,
        },
        str(updated_obj.pk),
    )


def _handle_member_toggle(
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
        raise ToolExecutionError('not_found', f'Unknown member handle: {handle}')

    with transaction.atomic():
        qs = model_admin.get_queryset(request).filter(pk=member_pk)
        obj = qs.first()
        if obj is None:
            raise ToolExecutionError('not_found', f'Member not found: {handle}')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to modify this member.')

        action_name = 'activate_user' if activate else 'deactivate_user'
        action_fn = getattr(model_admin, action_name)
        action_fn(request, qs)
        label = 'Activated' if activate else 'Deactivated'
        model_admin.log_change(request, obj, f'{label} via MCP ({resolved.client_name})')

    return (
        {
            'handle': handle,
            'action': 'activated' if activate else 'deactivated',
            'changed_fields': ['is_active'],
        },
        handle,
    )


def _handle_generic_create(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    raw_data = arguments.get('data')
    if not isinstance(raw_data, dict):
        raise ToolExecutionError('validation_failed', 'data must be an object.')

    writable_fields = {f.name for f in _writable_fields_for_model(model, model_admin, request)}
    with transaction.atomic():
        FormClass = model_admin.get_form(request, obj=None, change=False)
        form_data = _build_form_data(
            FormClass,
            instance=None,
            updates=raw_data,
            allowed_fields=writable_fields,
            actor_member=resolved.member,
        )
        form = FormClass(data=form_data)
        if not form.is_valid():
            raise ToolExecutionError(
                'validation_failed',
                f'{model._meta.model_name} validation failed.',
                details={'errors': _format_form_errors(form)},
            )
        obj = model_admin.save_form(request, form, change=False)
        model_admin.save_model(request, obj, form, change=False)
        model_admin.save_related(request, form, [], change=False)
        changed = sorted(raw_data.keys())
        model_admin.log_addition(request, obj, f'Added via MCP ({resolved.client_name}): {", ".join(changed)}')

    return (
        {
            'id': obj.pk,
            'action': 'created',
            'changed_fields': changed,
        },
        str(obj.pk),
    )


def _handle_generic_update(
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

    writable_fields = {f.name for f in _writable_fields_for_model(model, model_admin, request)}
    with transaction.atomic():
        try:
            obj = model_admin.get_queryset(request).filter(pk=obj_id).first()
        except (TypeError, ValueError) as exc:
            raise ToolExecutionError('validation_failed', 'Invalid id.') from exc
        if obj is None:
            raise ToolExecutionError('not_found', f'{model._meta.model_name} with id={obj_id} not found.')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to change this object.')

        FormClass = model_admin.get_form(request, obj=obj, change=True)
        form_data = _build_form_data(
            FormClass,
            instance=obj,
            updates=raw_data,
            allowed_fields=writable_fields,
            actor_member=resolved.member,
        )
        form = FormClass(data=form_data, instance=obj)
        if not form.is_valid():
            raise ToolExecutionError(
                'validation_failed',
                f'{model._meta.model_name} validation failed.',
                details={'errors': _format_form_errors(form)},
            )
        updated_obj = model_admin.save_form(request, form, change=True)
        model_admin.save_model(request, updated_obj, form, change=True)
        model_admin.save_related(request, form, [], change=True)
        changed = sorted(set(form.changed_data) | set(raw_data.keys()))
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


def _handle_generic_delete(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    obj_id = arguments.get('id')
    if obj_id is None or obj_id == '':
        raise ToolExecutionError('validation_failed', 'id is required.')

    with transaction.atomic():
        try:
            qs = model_admin.get_queryset(request).filter(pk=obj_id)
            obj = qs.first()
        except (TypeError, ValueError) as exc:
            raise ToolExecutionError('validation_failed', 'Invalid id.') from exc
        if obj is None:
            raise ToolExecutionError('not_found', f'{model._meta.model_name} with id={obj_id} not found.')
        if not model_admin.has_delete_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to delete this object.')

        _to_delete, model_count, perms_needed, protected = model_admin.get_deleted_objects([obj], request)
        if perms_needed:
            raise ToolExecutionError(
                'permission_denied',
                'Deleting this object requires permissions on related objects.',
                details={'permissions_needed': sorted(str(p) for p in perms_needed)},
            )
        if protected:
            raise ToolExecutionError(
                'validation_failed',
                'Object cannot be deleted because protected related objects reference it.',
                details={'protected_count': len(protected)},
            )

        deleted_id = obj.pk
        entries = model_admin.log_deletions(request, qs)
        if entries:
            entry_ids = [entry.pk for entry in entries if getattr(entry, 'pk', None)]
            if entry_ids:
                LogEntry.objects.filter(pk__in=entry_ids).update(
                    change_message=f'Deleted via MCP ({resolved.client_name})'
                )
        model_admin.delete_model(request, obj)

    return (
        {
            'id': deleted_id,
            'deleted': True,
            'deleted_counts': {str(k): int(v) for k, v in model_count.items()},
        },
        str(deleted_id),
    )
