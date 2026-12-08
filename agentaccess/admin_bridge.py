from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Any

import mcp_types as types
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.contrib.admin.utils import flatten_fieldsets
from django.contrib.auth import get_user_model
from django.db import DEFAULT_DB_ALIAS, models, router, transaction
from django.db.models import Q
from django.db.models.deletion import Collector, get_candidate_relations_to_delete
from django.db.models.signals import post_delete, pre_delete
from django.forms import BaseForm, ModelForm, MultiWidget
from django.http import HttpRequest
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime, parse_time
from django_cleanup.handlers import delete_all_post_delete

from core.admin import get_admin_translation_languages
from date.views import bump_homepage_version
from staticpages.context_processors import invalidate_nav_cache

from .auth import ResolvedToken
from .models import AgentAuditLog
from .privacy import (
    SAFE_SEARCH_FIELDS,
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
        return {'type': ['string', 'null'] if field.null else 'string', 'format': 'date-time'}
    if isinstance(field, models.DateField):
        return {'type': ['string', 'null'] if field.null else 'string', 'format': 'date'}
    if isinstance(field, (models.ForeignKey, models.OneToOneField)):
        return {'type': ['integer', 'string', 'null']}
    schema: dict[str, Any] = {'type': 'string'}
    if getattr(field, 'null', False):
        schema = {'type': ['string', 'null']}
    return schema


# Only reviewed fields on non-personal models are eligible for generic writes.
# The actual add/change form can narrow these lists further.
GENERIC_WRITE_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ('ads', 'adurl'): ('ad_url', 'company_url'),
    ('attendance', 'attendanceevent'): (
        'title',
        'description',
        'start_datetime',
        'end_datetime',
        'allow_non_members',
        'code_validity_time',
        'slug',
    ),
    ('billing', 'eventbillingconfiguration'): ('event', 'due_date', 'integration_type', 'price', 'price_selector'),
    ('booking', 'bookingsettings'): ('code_instructions',),
    ('booking', 'closure'): ('room', 'start', 'end', 'description'),
    ('ctf', 'flag'): ('ctf', 'title', 'clues', 'slug'),
    ('ctf', 'postmortem'): ('ctf', 'overview', 'published_time'),
    ('exambank', 'exambankaccesssettings'): ('require_sign_in',),
    ('instagram', 'igurl'): ('url', 'shortcode'),
    ('lucia', 'candidate'): ('img_url', 'title', 'published_time', 'slug', 'poll_url'),
    ('members', 'membershiptype'): ('name', 'description'),
    ('members', 'subscription'): ('name', 'does_expire', 'renewal_scale', 'renewal_period', 'price'),
    ('news', 'category'): ('name', 'name_sv', 'name_en', 'name_fi', 'slug'),
    ('news', 'post'): (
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
        'published_time',
        'slug',
    ),
    ('publications', 'pdffile'): (
        'collection',
        'title',
        'slug',
        'description',
        'redirect_url',
        'publication_date',
        'is_public',
        'requires_login',
    ),
}


def _get_admin_form(model_admin: admin.ModelAdmin, request: HttpRequest, obj: models.Model | None, *, change: bool):
    fields = flatten_fieldsets(model_admin.get_fieldsets(request, obj))
    return model_admin.get_form(request, obj=obj, change=change, fields=fields)


def _writable_fields_for_form(
    model: type[models.Model],
    form: BaseForm,
    *,
    allowed: set[str],
) -> list[models.Field]:
    active_langs = {code for code, _label in getattr(settings, 'LANGUAGES', ())}
    all_langs = {code for code, _label in getattr(settings, 'ALL_LANGUAGES', ())}
    field_names = {f.name for f in model._meta.concrete_fields}
    hidden_translations = {f'{name}_{lang}' for name in field_names for lang in all_langs - active_langs}
    translated_bases = (
        {name for name in field_names if any(f'{name}_{lang}' in field_names for lang in all_langs)}
        if getattr(settings, 'ENABLE_LANGUAGE_FEATURES', False)
        else set()
    )
    return [
        field
        for field in model._meta.concrete_fields
        if field.name in allowed
        and field.name in form.fields
        and not form.fields[field.name].disabled
        and field.name not in SECRET_FIELD_NAMES | hidden_translations | translated_bases
        and not field.primary_key
        and field.editable
        and not isinstance(field, models.FileField)
        and not _is_member_fk(field)
    ]


def _write_data_schema(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    *,
    change: bool,
) -> dict[str, Any]:
    policy = set(GENERIC_WRITE_FIELDS.get((model._meta.app_label, model._meta.model_name or ''), ()))
    form = _get_admin_form(model_admin, request, None, change=change)()
    fields = _writable_fields_for_form(model, form, allowed=policy)
    schema: dict[str, Any] = {
        'type': 'object',
        'properties': {f.name: _field_json_schema(f) for f in fields},
        'additionalProperties': False,
    }
    if not change:
        schema['required'] = [
            f.name for f in fields if form.fields[f.name].required and form.fields[f.name].initial is None
        ]
    return schema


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


def _staticpage_write_input_schema(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    *,
    is_update: bool,
) -> dict[str, Any]:
    langs = get_admin_translation_languages() or (getattr(settings, 'LANGUAGE_CODE', 'sv'),)
    properties: dict[str, Any] = {
        'slug': {'type': 'string', 'description': 'Unique URL slug for the static page.'},
        'members_only': {'type': 'boolean', 'description': 'Require login to view the page.'},
    }
    for lang in langs:
        properties[f'title_{lang}'] = {'type': 'string', 'description': f'Page title ({lang}).'}
        properties[f'content_{lang}'] = {'type': 'string', 'description': f'Page HTML content ({lang}).'}
    form = _get_admin_form(model_admin, request, None, change=is_update)()
    writable = _writable_fields_for_form(model, form, allowed=set(properties))
    visible_fields = {field.name for field in writable}
    if is_update:
        visible_fields.add('slug')  # Object lookup, not an editable field.
        required = ['slug']
    else:
        default_title = f"title_{getattr(settings, 'LANGUAGE_CODE', 'sv')}"
        required = [
            name
            for name in properties
            if name in visible_fields
            and (name == default_title or (form.fields[name].required and form.fields[name].initial is None))
        ]
    return {
        'type': 'object',
        'properties': {name: schema for name, schema in properties.items() if name in visible_fields},
        'required': required,
        'additionalProperties': False,
    }


def build_all_tool_specs(request: HttpRequest | None = None) -> dict[str, ToolSpec]:
    """Build the full catalog of MCP tools for the installed admin models.

    If ``request`` is provided, uses it for admin form field introspection;
    permission filtering happens separately per caller.
    """
    specs: dict[str, ToolSpec] = {}
    schema_request = request or build_synthetic_request(
        MemberModel(is_active=True, is_superuser=True),
        method='POST',
    )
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
        supports_search = bool(SAFE_SEARCH_FIELDS.get((app_label, model_name)))
        list_tool = types.Tool(
            name=list_name,
            description=f'List {verbose_plural} ({app_label}.{model_name}) with cursor pagination.',
            input_schema={
                'type': 'object',
                'properties': {
                    **(
                        {'search': {'type': 'string', 'description': 'Optional search query.'}}
                        if supports_search
                        else {}
                    ),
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
                    input_schema=_staticpage_write_input_schema(model, model_admin, schema_request, is_update=False),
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
                    input_schema=_staticpage_write_input_schema(model, model_admin, schema_request, is_update=True),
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
            write_policy = GENERIC_WRITE_FIELDS.get((app_label, model_name))
            # Loading a flag requires supplying its secret, which tools cannot accept.
            if (
                write_policy
                and (app_label, model_name) != ('ctf', 'flag')
                and (request is None or model_admin.has_add_permission(schema_request))
            ):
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
                                'data': _write_data_schema(model, model_admin, schema_request, change=False),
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

            if write_policy and (request is None or model_admin.has_change_permission(schema_request)):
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
                                    **_write_data_schema(model, model_admin, schema_request, change=True),
                                    'description': 'Writable fields vary with the object and its admin change form.',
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
    all_specs = build_all_tool_specs(request=build_synthetic_request(resolved.member, method='POST'))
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
            if member_form_field is not None and not member_form_field.disabled and _is_member_fk(model_field):
                _assign_form_field_value(data, model_field.name, member_form_field, actor_member.pk)

    for name, value in updates.items():
        _assign_form_field_value(data, name, base_form.fields[name], value)
    return data


def _apply_safe_search(model: type[models.Model], queryset: models.QuerySet, search: Any) -> models.QuerySet:
    safe_fields = SAFE_SEARCH_FIELDS.get((model._meta.app_label, model._meta.model_name or ''), ())
    if not safe_fields:
        raise ToolExecutionError('validation_failed', 'Search is not available for this model.')
    if not isinstance(search, str):
        raise ToolExecutionError('validation_failed', 'Search must be a string.')
    term = search.strip()
    if not term:
        return queryset
    query = Q()
    for field_name in safe_fields:
        query |= Q(**{f'{field_name}__icontains': term})
    return queryset.filter(query)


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
        raise ToolExecutionError('not_found', 'Unknown tool.')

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

    raise ToolExecutionError('not_found', 'Unsupported tool.')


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
    qs = model_admin.get_queryset(request)
    if 'search' in arguments:
        qs = _apply_safe_search(model, qs, arguments['search'])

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
            raise ToolExecutionError('not_found', 'Unknown member handle.')
        obj = qs.filter(pk=member_pk).first()
        if obj is None:
            raise ToolExecutionError('not_found', 'Member not found.')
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
        raise ToolExecutionError('not_found', 'Object not found.')
    if not model_admin.has_view_permission(request, obj):
        raise ToolExecutionError('permission_denied', 'Permission denied for this object.')
    serialized = serialize_instance(obj, resolved.handle_context)
    obj_ref = (
        (
            serialized.get('handle')
            or serialized.get('attendee_handle')
            or resolved.handle_context.derive(obj._meta.app_label, obj._meta.model_name or '', obj.pk)
        )
        if is_personal_data_model(model)
        else str(obj.pk)
    )
    return {'item': serialized}, str(obj_ref)


def _staticpage_allowed_fields() -> set[str]:
    langs = get_admin_translation_languages() or (getattr(settings, 'LANGUAGE_CODE', 'sv'),)
    allowed = {'slug', 'members_only'}
    for lang in langs:
        allowed.add(f'title_{lang}')
        allowed.add(f'content_{lang}')
    return allowed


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
    form_class = _get_admin_form(model_admin, request, instance, change=change)
    base_form = form_class(instance=instance)
    fields = _writable_fields_for_form(model, base_form, allowed=policy)
    allowed = {field.name for field in fields}
    data = _build_form_data(base_form, updates=updates, allowed_fields=allowed, actor_member=resolved.member)
    # Some single-language admins expose both the base and default-language
    # form fields. Keep them consistent when one of the two is edited.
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


def _handle_staticpage_create(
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
        raise ToolExecutionError('not_found', 'Unknown member handle.')

    with transaction.atomic():
        qs = model_admin.get_queryset(request).filter(pk=member_pk)
        obj = qs.first()
        if obj is None:
            raise ToolExecutionError('not_found', 'Member not found.')
        if not model_admin.has_change_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to modify this member.')

        was_active = obj.is_active
        action_name = 'activate_user' if activate else 'deactivate_user'
        action_fn = getattr(model_admin, action_name)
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


# The only reviewed implicit join table reachable from a generic delete. Its
# rows belong to publications and still require that app's delete scope.
CASCADE_ONLY_MODELS = frozenset({('publications', 'publicationcollection_allowed_membership_types')})
SUPPORTED_ON_DELETE = (models.CASCADE, models.PROTECT, models.RESTRICT, models.SET_NULL, models.DO_NOTHING)
# These overrides only clean up files. Use the collector instead, with the
# reviewed django-cleanup receiver handling files after a successful commit.
FILE_ONLY_DELETE_OVERRIDES = frozenset({'instagram.models.IgUrl.delete', 'publications.models.PDFFile.delete'})


def _unsupported_delete() -> ToolExecutionError:
    return ToolExecutionError('permission_denied', 'This deletion has unsupported side effects. Use Django admin.')


class _ScopedDeletionCollector(Collector):
    def __init__(self, *, using: str, origin: models.Model, scopes: frozenset[str], request: HttpRequest, site):
        super().__init__(using=using, origin=origin, force_collection=True)
        self.scopes = scopes
        self.request = request
        self.site = site

    def _check_model(self, model: type[models.Model]) -> None:
        opts = model._meta
        key = (opts.app_label, opts.model_name or '')
        if (
            not is_app_exposed(opts.app_label)
            or is_personal_data_model(model)
            or not (is_model_exposed(model) or key in CASCADE_ONLY_MODELS)
        ):
            raise ToolExecutionError('permission_denied', 'Deletion would affect a model outside agent access.')
        scope = required_scope_for('delete', opts.app_label)
        if scope not in self.scopes:
            raise ToolExecutionError(
                'insufficient_scope',
                f'Missing required scope: {scope}',
                details={'required_scope': scope},
            )
        if not opts.managed or any(hasattr(field, 'bulk_related_objects') for field in opts.private_fields):
            raise _unsupported_delete()
        if any(
            getattr(relation, 'on_delete', None) not in SUPPORTED_ON_DELETE
            for relation in get_candidate_relations_to_delete(opts)
        ):
            raise _unsupported_delete()

    def _check_admin_access(self, model: type[models.Model], objs, *, change: bool = False) -> None:
        if not self.site.is_registered(model):
            return
        related_admin = self.site.get_model_admin(model)
        permission = related_admin.has_change_permission if change else related_admin.has_delete_permission
        keys = {obj.pk for obj in objs}
        allowed_keys = set(
            related_admin.get_queryset(self.request).using(self.using).filter(pk__in=keys).values_list('pk', flat=True)
        )
        if keys != allowed_keys or any(not permission(self.request, obj) for obj in objs):
            raise ToolExecutionError('permission_denied', 'Deletion requires permissions on related objects.')

    def add(self, objs, *args, **kwargs):
        if objs:
            model = type(objs[0])
            self._check_model(model)
            # Unreviewed signals can mutate rows outside the collector's plan.
            _check_delete_signals(model)
            self._check_admin_access(model, objs)
        return super().add(objs, *args, **kwargs)

    def related_objects(self, related_model, related_fields, objs):
        return super().related_objects(related_model, related_fields, objs).select_for_update()

    def add_field_update(self, field, value, objs):
        if objs:
            self._check_model(field.model)
            if field.remote_field.on_delete is models.SET_NULL:
                scope = required_scope_for('write', field.model._meta.app_label)
                if scope not in self.scopes:
                    raise ToolExecutionError(
                        'insufficient_scope',
                        f'Missing required scope: {scope}',
                        details={'required_scope': scope},
                    )
                self._check_admin_access(field.model, objs, change=True)
            super().add_field_update(field, value, objs)


def _check_delete_signals(model: type[models.Model]) -> bool:
    # Django 6.0 has no public API to distinguish a reviewed receiver from
    # arbitrary mutation hooks. This mirrors Signal.send's receiver lookup.
    if pre_delete.has_listeners(model):
        raise _unsupported_delete()
    sync_receivers, async_receivers = post_delete._live_receivers(model)
    reviewed = {delete_all_post_delete, bump_homepage_version, invalidate_nav_cache}
    if async_receivers or any(receiver not in reviewed for receiver in sync_receivers):
        raise _unsupported_delete()
    return delete_all_post_delete in sync_receivers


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

    using = router.db_for_write(model)
    if using != DEFAULT_DB_ALIAS:
        raise _unsupported_delete()
    with transaction.atomic(using=using):
        try:
            # Lock the base table row directly so PostgreSQL never runs FOR UPDATE
            # against ModelAdmin.get_queryset() annotations, DISTINCT, or outer joins.
            locked = model._base_manager.using(using).select_for_update().filter(pk=obj_id).first()
        except (TypeError, ValueError) as exc:
            raise ToolExecutionError('validation_failed', 'Invalid id.') from exc
        if locked is None:
            raise ToolExecutionError('not_found', 'Object not found.')
        qs = model_admin.get_queryset(request).using(using).filter(pk=locked.pk)
        obj = qs.first()
        if obj is None:
            raise ToolExecutionError('not_found', 'Object not found.')
        if not model_admin.has_delete_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to delete this object.')

        if type(model_admin).delete_model is not admin.ModelAdmin.delete_model:
            raise _unsupported_delete()
        if model.delete is not models.Model.delete:
            delete_method = f'{model.delete.__module__}.{model.delete.__qualname__}'
            if delete_method not in FILE_ONLY_DELETE_OVERRIDES or not _check_delete_signals(model):
                raise _unsupported_delete()

        collector = _ScopedDeletionCollector(
            using=using,
            origin=obj,
            scopes=resolved.scopes,
            request=request,
            site=model_admin.admin_site,
        )
        try:
            collector.collect([obj])
        except (models.ProtectedError, models.RestrictedError) as exc:
            raise ToolExecutionError('validation_failed', 'Protected related objects prevent this deletion.') from exc
        if collector.fast_deletes:
            raise _unsupported_delete()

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
        collector.delete()

    return (
        {
            'id': deleted_id,
            'deleted': True,
            'deleted_counts': {str(k): int(v) for k, v in model_count.items()},
        },
        str(deleted_id),
    )
