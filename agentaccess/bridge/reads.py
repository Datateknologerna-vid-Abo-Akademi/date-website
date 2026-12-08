"""Read handlers (cursor pagination, safe search, and detail lookup) for the admin bridge."""

from __future__ import annotations

import base64
import json
from typing import Any

from django.contrib import admin
from django.db import models
from django.db.models import Q
from django.http import HttpRequest

from agentaccess.auth import ResolvedToken
from agentaccess.privacy import SAFE_SEARCH_FIELDS, is_personal_data_model, serialize_instance

from .common import MAX_PAGE_SIZE, ToolExecutionError


def encode_cursor(offset: int) -> str:
    raw = json.dumps({'o': offset}, separators=(',', ':')).encode()
    return base64.urlsafe_b64encode(raw).decode('ascii')


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        payload = json.loads(base64.urlsafe_b64decode(cursor.encode('ascii')).decode())
        offset = int(payload['o'])
        if offset < 0:
            raise ValueError('negative offset')
        return offset
    except Exception as exc:
        raise ToolExecutionError('validation_failed', 'Invalid pagination cursor.') from exc


def apply_safe_search(model: type[models.Model], queryset: models.QuerySet, search: Any) -> models.QuerySet:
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


def handle_list(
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

    offset = decode_cursor(arguments.get('cursor'))
    qs = model_admin.get_queryset(request)
    if 'search' in arguments:
        qs = apply_safe_search(model, qs, arguments['search'])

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

    next_cursor = encode_cursor(offset + limit) if has_more else None
    return {
        'items': items,
        'next_cursor': next_cursor,
        'count': len(items),
    }


def handle_get(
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
