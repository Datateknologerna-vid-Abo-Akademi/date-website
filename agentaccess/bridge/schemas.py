"""MCP tool catalog and JSON schema generation from registered ModelAdmins."""

from __future__ import annotations

from typing import Any

import mcp_types as types
from django.conf import settings
from django.contrib import admin
from django.db import models
from django.http import HttpRequest

from agentaccess.auth import ResolvedToken
from agentaccess.models import AgentAuditLog
from agentaccess.privacy import SAFE_SEARCH_FIELDS, is_model_exposed, is_personal_data_model
from agentaccess.scopes import is_app_exposed
from core.admin import get_admin_translation_languages

from .common import (
    GENERIC_WRITE_FIELDS,
    MAX_PAGE_SIZE,
    MemberModel,
    ToolMeta,
    ToolSpec,
    build_synthetic_request,
    get_admin_form,
    is_curated_staticpage,
    member_has_tool_permission,
    model_has_inlines,
    writable_fields_for_form,
)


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
    if getattr(field, 'null', False):
        return {'type': ['string', 'null']}
    return {'type': 'string'}


def _write_data_schema(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    *,
    change: bool,
) -> dict[str, Any]:
    policy = set(GENERIC_WRITE_FIELDS.get((model._meta.app_label, model._meta.model_name or ''), ()))
    form = get_admin_form(model_admin, request, None, change=change)()
    fields = writable_fields_for_form(model, form, allowed=policy)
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
        'properties': {'item': {'type': 'object'}},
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


def _staticpage_output_schema() -> dict[str, Any]:
    return {
        'type': 'object',
        'properties': {
            'id': {'type': 'integer'},
            'slug': {'type': 'string'},
            'action': {'type': 'string'},
            'changed_fields': {'type': 'array', 'items': {'type': 'string'}},
        },
        'required': ['id', 'slug', 'action', 'changed_fields'],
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
    form = get_admin_form(model_admin, request, None, change=is_update)()
    writable = writable_fields_for_form(model, form, allowed=set(properties))
    visible_fields = {field.name for field in writable}
    if is_update:
        visible_fields.add('slug')  # Object lookup, not an editable field.
        required = ['slug']
    else:
        default_title = f'title_{getattr(settings, "LANGUAGE_CODE", "sv")}'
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


def _read_annotations() -> types.ToolAnnotations:
    return types.ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )


def _add_read_tools(specs: dict[str, ToolSpec], model: type[models.Model]) -> None:
    app_label = model._meta.app_label
    model_name = model._meta.model_name or ''
    verbose_plural = str(model._meta.verbose_name_plural)
    verbose_single = str(model._meta.verbose_name)
    is_member_model = app_label == 'members' and model_name == 'member'

    list_name = f'{app_label}_{model_name}_list'
    supports_search = bool(SAFE_SEARCH_FIELDS.get((app_label, model_name)))
    specs[list_name] = ToolSpec(
        name=list_name,
        app_label=app_label,
        model_name=model_name,
        scope_action='read',
        audit_action=AgentAuditLog.ACTION_READ,
        model=model,
        handler_kind='list',
        tool=types.Tool(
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
            annotations=_read_annotations(),
        ),
    )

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
    specs[get_name] = ToolSpec(
        name=get_name,
        app_label=app_label,
        model_name=model_name,
        scope_action='read',
        audit_action=AgentAuditLog.ACTION_READ,
        model=model,
        handler_kind='get',
        tool=types.Tool(
            name=get_name,
            description=f'Fetch a single {verbose_single} ({app_label}.{model_name}).',
            input_schema=get_input_schema,
            output_schema=_get_output_schema(),
            annotations=_read_annotations(),
        ),
    )


def _add_curated_staticpage_tools(
    specs: dict[str, ToolSpec],
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    schema_request: HttpRequest,
    *,
    include_create: bool = True,
    include_update: bool = True,
) -> None:
    if include_create:
        specs['staticpages_staticpage_create'] = ToolSpec(
            name='staticpages_staticpage_create',
            app_label='staticpages',
            model_name='staticpage',
            scope_action='write',
            audit_action=AgentAuditLog.ACTION_CREATE,
            model=model,
            handler_kind='staticpage_create',
            tool=types.Tool(
                name='staticpages_staticpage_create',
                description='Create a static page by slug with enabled language fields and members_only.',
                input_schema=_staticpage_write_input_schema(model, model_admin, schema_request, is_update=False),
                output_schema=_staticpage_output_schema(),
                annotations=types.ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=False,
                    idempotent_hint=False,
                    open_world_hint=False,
                ),
            ),
        )
    if include_update:
        specs['staticpages_staticpage_update'] = ToolSpec(
            name='staticpages_staticpage_update',
            app_label='staticpages',
            model_name='staticpage',
            scope_action='write',
            audit_action=AgentAuditLog.ACTION_UPDATE,
            model=model,
            handler_kind='staticpage_update',
            tool=types.Tool(
                name='staticpages_staticpage_update',
                description='Update an existing static page by slug with enabled language fields and members_only.',
                input_schema=_staticpage_write_input_schema(model, model_admin, schema_request, is_update=True),
                output_schema=_staticpage_output_schema(),
                annotations=types.ToolAnnotations(
                    read_only_hint=False,
                    destructive_hint=False,
                    idempotent_hint=True,
                    open_world_hint=False,
                ),
            ),
        )


def _add_curated_member_tools(specs: dict[str, ToolSpec], model: type[models.Model]) -> None:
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


def _add_generic_write_and_delete_tools(
    specs: dict[str, ToolSpec],
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    schema_request: HttpRequest,
    *,
    has_caller_request: bool,
    include_write: bool = True,
    include_delete: bool = True,
) -> None:
    app_label = model._meta.app_label
    model_name = model._meta.model_name or ''
    verbose_single = str(model._meta.verbose_name)
    write_policy = GENERIC_WRITE_FIELDS.get((app_label, model_name)) if include_write else None

    # Loading a flag requires supplying its secret, which tools cannot accept.
    if (
        write_policy
        and (app_label, model_name) != ('ctf', 'flag')
        and (not has_caller_request or model_admin.has_add_permission(schema_request))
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
                description=f'Create a new {verbose_single} ({app_label}.{model_name}) via its ModelAdmin form.',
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

    if write_policy and (not has_caller_request or model_admin.has_change_permission(schema_request)):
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
                description=f'Update an existing {verbose_single} ({app_label}.{model_name}) via its ModelAdmin form.',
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

    if include_delete and (not has_caller_request or model_admin.has_delete_permission(schema_request)):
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
                description=f'Delete a {verbose_single} ({app_label}.{model_name}) after cascade permission checks.',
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


def _find_registered_model_by_prefix(prefix: str) -> tuple[type[models.Model], admin.ModelAdmin] | None:
    for model, model_admin in admin.site._registry.items():
        if f'{model._meta.app_label}_{model._meta.model_name}' == prefix and is_model_exposed(model):
            return model, model_admin
    return None


def resolve_tool_meta_by_name(tool_name: str) -> ToolMeta | None:
    """Resolve a tool name to lightweight routing metadata without building forms or schemas."""
    if tool_name in ('member_activate', 'member_deactivate'):
        prefix, action = 'members_member', tool_name
    else:
        if '_' not in tool_name:
            return None
        prefix, action = tool_name.rsplit('_', 1)
        if action not in ('list', 'get', 'create', 'update', 'delete'):
            return None

    match = _find_registered_model_by_prefix(prefix)
    if match is None:
        return None
    return _tool_meta_for_model_action(*match, action)


def _tool_meta_for_model_action(
    model: type[models.Model], model_admin: admin.ModelAdmin, action: str
) -> ToolMeta | None:
    app_label = model._meta.app_label
    model_name = model._meta.model_name or ''
    tool_name = f'{app_label}_{model_name}_{action}'

    if action in ('member_activate', 'member_deactivate'):
        if (app_label, model_name) != ('members', 'member'):
            return None
        return ToolMeta(
            name=action,
            app_label=app_label,
            model_name=model_name,
            scope_action='write',
            audit_action=AgentAuditLog.ACTION_ACTION,
            model=model,
            handler_kind=action,
        )

    if action in ('list', 'get'):
        return ToolMeta(
            name=tool_name,
            app_label=app_label,
            model_name=model_name,
            scope_action='read',
            audit_action=AgentAuditLog.ACTION_READ,
            model=model,
            handler_kind=action,
        )

    if is_curated_staticpage(model) and action in ('create', 'update'):
        return ToolMeta(
            name=tool_name,
            app_label=app_label,
            model_name=model_name,
            scope_action='write',
            audit_action=AgentAuditLog.ACTION_CREATE if action == 'create' else AgentAuditLog.ACTION_UPDATE,
            model=model,
            handler_kind=f'staticpage_{action}',
        )

    if is_personal_data_model(model) or model_has_inlines(model_admin):
        return None

    if action == 'delete':
        return ToolMeta(
            name=tool_name,
            app_label=app_label,
            model_name=model_name,
            scope_action='delete',
            audit_action=AgentAuditLog.ACTION_DELETE,
            model=model,
            handler_kind='delete',
        )

    write_policy = GENERIC_WRITE_FIELDS.get((app_label, model_name))
    if not write_policy:
        return None
    if action == 'create' and (app_label, model_name) == ('ctf', 'flag'):
        return None
    return ToolMeta(
        name=tool_name,
        app_label=app_label,
        model_name=model_name,
        scope_action='write',
        audit_action=AgentAuditLog.ACTION_CREATE if action == 'create' else AgentAuditLog.ACTION_UPDATE,
        model=model,
        handler_kind=action,
    )


def grantable_scopes_for_member(member: Any) -> set[str]:
    """Return app scopes with at least one tool the member can use right now."""
    get_request = build_synthetic_request(member)
    post_request = build_synthetic_request(member, method='POST')
    scopes: set[str] = set()
    for model, model_admin in admin.site._registry.items():
        if not is_model_exposed(model):
            continue
        # List and get share the same permission, as do the two member actions.
        for action in ('list', 'create', 'update', 'delete', 'member_activate'):
            meta = _tool_meta_for_model_action(model, model_admin, action)
            if meta is None or meta.required_scope in scopes:
                continue
            if member_has_tool_permission(meta, model_admin, get_request) and (
                action == 'list' or member_has_tool_permission(meta, model_admin, post_request)
            ):
                scopes.add(meta.required_scope)
    return scopes


def _build_model_tool_specs(
    specs: dict[str, ToolSpec],
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    schema_request: HttpRequest,
    *,
    has_caller_request: bool,
    include_read: bool = True,
    include_write: bool = True,
    include_delete: bool = True,
) -> None:
    if include_read:
        _add_read_tools(specs, model)

    if include_write and is_curated_staticpage(model):
        _add_curated_staticpage_tools(
            specs,
            model,
            model_admin,
            schema_request,
            include_create=(not has_caller_request or model_admin.has_add_permission(schema_request)),
            include_update=(not has_caller_request or model_admin.has_change_permission(schema_request)),
        )

    if include_write and model._meta.app_label == 'members' and model._meta.model_name == 'member':
        if not has_caller_request or model_admin.has_change_permission(schema_request):
            _add_curated_member_tools(specs, model)

    if (include_write or include_delete) and not is_personal_data_model(model) and not model_has_inlines(model_admin):
        _add_generic_write_and_delete_tools(
            specs,
            model,
            model_admin,
            schema_request,
            has_caller_request=has_caller_request,
            include_write=include_write,
            include_delete=include_delete,
        )


def build_all_tool_specs(request: HttpRequest | None = None) -> dict[str, ToolSpec]:
    """Build the full catalog of MCP tools for the installed admin models."""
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
        _build_model_tool_specs(
            specs,
            model,
            model_admin,
            schema_request,
            has_caller_request=request is not None,
        )
    return specs


def resolve_tool_spec_by_name(tool_name: str) -> ToolSpec | None:
    """Resolve a single tool name to its full ToolSpec without building unrelated models."""
    meta = resolve_tool_meta_by_name(tool_name)
    if meta is None or meta.model is None or meta.model not in admin.site._registry:
        return None
    model_admin = admin.site._registry[meta.model]
    schema_request = build_synthetic_request(MemberModel(is_active=True, is_superuser=True), method='POST')
    specs: dict[str, ToolSpec] = {}
    _build_model_tool_specs(
        specs,
        meta.model,
        model_admin,
        schema_request,
        has_caller_request=False,
        include_read=(meta.scope_action == 'read'),
        include_write=(meta.scope_action == 'write'),
        include_delete=(meta.scope_action == 'delete'),
    )
    return specs.get(tool_name)


def list_visible_tools_for_token(resolved: ResolvedToken) -> list[types.Tool]:
    """Return tools the token's scopes AND the member's live Django permissions allow.

    Filters by app scope and live ModelAdmin permissions before constructing any
    admin forms or JSON schemas so tokens only pay for models they can access.
    """
    get_request = build_synthetic_request(resolved.member, method='GET')
    post_request = build_synthetic_request(resolved.member, method='POST')
    specs: dict[str, ToolSpec] = {}
    for model, model_admin in sorted(
        admin.site._registry.items(),
        key=lambda pair: (pair[0]._meta.app_label, pair[0]._meta.model_name),
    ):
        app_label = model._meta.app_label
        if not is_app_exposed(app_label) or not is_model_exposed(model):
            continue

        has_read = f'read:{app_label}' in resolved.scopes
        has_write = f'write:{app_label}' in resolved.scopes
        has_delete = f'delete:{app_label}' in resolved.scopes
        if not (has_read or has_write or has_delete):
            continue

        include_read = has_read and bool(model_admin.has_view_permission(get_request))
        _build_model_tool_specs(
            specs,
            model,
            model_admin,
            post_request,
            has_caller_request=True,
            include_read=include_read,
            include_write=has_write,
            include_delete=has_delete,
        )

    return [
        spec.tool
        for spec in specs.values()
        if spec.model is not None
        and spec.model in admin.site._registry
        and member_has_tool_permission(spec, admin.site._registry[spec.model], get_request)
    ]
