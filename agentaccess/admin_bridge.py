"""Public entry point and dispatcher for the Django ModelAdmin MCP bridge.

Implementation lives in the ``agentaccess.bridge`` subpackage:
- ``bridge.common``: errors, synthetic request, field allowlists, permission helpers
- ``bridge.schemas``: tool catalog & JSON schemas
- ``bridge.reads``: cursor-paginated list, safe search, and detail lookup
- ``bridge.writes``: form-backed generic and curated create/update/action handlers
- ``bridge.deletes``: scoped cascade deletion with signal and lock enforcement
"""

from __future__ import annotations

from typing import Any

from django.contrib import admin

from .auth import ResolvedToken
from .bridge.common import (
    GENERIC_WRITE_FIELDS,
    MAX_PAGE_SIZE,
    MessageSink,
    ToolExecutionError,
    ToolMeta,
    ToolSpec,
    build_synthetic_request,
    member_has_tool_permission,
)
from .bridge.deletes import (
    CASCADE_ONLY_MODELS,
    FILE_ONLY_DELETE_OVERRIDES,
    SUPPORTED_ON_DELETE,
    check_delete_signals,
    handle_generic_delete,
)
from .bridge.reads import handle_get, handle_list
from .bridge.schemas import (
    build_all_tool_specs,
    list_visible_tools_for_token,
    resolve_tool_meta_by_name,
    resolve_tool_spec_by_name,
)
from .bridge.writes import (
    handle_generic_create,
    handle_generic_update,
    handle_member_toggle,
    handle_staticpage_create,
    handle_staticpage_update,
)

__all__ = [
    'CASCADE_ONLY_MODELS',
    'FILE_ONLY_DELETE_OVERRIDES',
    'GENERIC_WRITE_FIELDS',
    'MAX_PAGE_SIZE',
    'MessageSink',
    'SUPPORTED_ON_DELETE',
    'ToolExecutionError',
    'ToolMeta',
    'ToolSpec',
    'build_all_tool_specs',
    'build_synthetic_request',
    'check_delete_signals',
    'execute_tool_sync',
    'list_visible_tools_for_token',
    'resolve_tool_meta_by_name',
    'resolve_tool_spec_by_name',
]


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
    spec = resolve_tool_meta_by_name(tool_name)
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

    if not member_has_tool_permission(spec, model_admin, request):
        raise ToolExecutionError(
            'permission_denied',
            f'Member does not have admin permission for {tool_name}.',
        )

    if spec.handler_kind == 'list':
        payload = handle_list(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, '', spec.audit_action

    if spec.handler_kind == 'get':
        payload, obj_ref = handle_get(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'staticpage_create':
        payload, obj_ref = handle_staticpage_create(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'staticpage_update':
        payload, obj_ref = handle_staticpage_update(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind in ('member_activate', 'member_deactivate'):
        payload, handle = handle_member_toggle(
            model,
            model_admin,
            request,
            resolved,
            arguments,
            activate=(spec.handler_kind == 'member_activate'),
        )
        return payload, spec.app_label, spec.model_name, handle, spec.audit_action

    if spec.handler_kind == 'create':
        payload, obj_ref = handle_generic_create(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'update':
        payload, obj_ref = handle_generic_update(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    if spec.handler_kind == 'delete':
        payload, obj_ref = handle_generic_delete(model, model_admin, request, resolved, arguments)
        return payload, spec.app_label, spec.model_name, obj_ref, spec.audit_action

    raise ToolExecutionError('not_found', 'Unsupported tool.')
