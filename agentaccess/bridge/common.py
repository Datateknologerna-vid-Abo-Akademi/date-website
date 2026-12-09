"""Shared primitives, write allowlists, and form introspection for the admin bridge."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import mcp_types as types
from django.conf import settings
from django.contrib import admin
from django.contrib.admin.utils import flatten_fieldsets
from django.contrib.auth import get_user_model
from django.db import models
from django.forms import BaseForm
from django.http import HttpRequest

from agentaccess.privacy import SECRET_FIELD_NAMES
from agentaccess.scopes import required_scope_for

MemberModel = get_user_model()

MAX_PAGE_SIZE = 50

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
class ToolMeta:
    """Lightweight tool routing metadata (no JSON schema or ModelForm instantiation)."""

    name: str
    app_label: str
    model_name: str
    scope_action: str  # 'read', 'write', 'delete'
    audit_action: str
    model: type[models.Model] | None = None
    # list, get, create, update, delete, staticpage_create, staticpage_update, member_activate, member_deactivate
    handler_kind: str = ''

    @property
    def required_scope(self) -> str:
        return required_scope_for(self.scope_action, self.app_label)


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


def is_member_fk(field: models.Field) -> bool:
    return isinstance(field, (models.ForeignKey, models.OneToOneField)) and field.related_model is MemberModel


def model_has_inlines(model_admin: admin.ModelAdmin) -> bool:
    return bool(getattr(model_admin, 'inlines', ()))


def is_curated_staticpage(model: type[models.Model]) -> bool:
    return model._meta.app_label == 'staticpages' and model._meta.model_name == 'staticpage'


def get_admin_form(model_admin: admin.ModelAdmin, request: HttpRequest, obj: models.Model | None, *, change: bool):
    fields = flatten_fieldsets(model_admin.get_fieldsets(request, obj))
    return model_admin.get_form(request, obj=obj, change=change, fields=fields)


def writable_fields_for_form(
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
        and not is_member_fk(field)
    ]


def member_has_tool_permission(spec: ToolMeta | ToolSpec, model_admin: admin.ModelAdmin, request: HttpRequest) -> bool:
    if spec.handler_kind in ('list', 'get'):
        return bool(model_admin.has_view_permission(request))
    if spec.handler_kind in ('create', 'staticpage_create'):
        return bool(model_admin.has_add_permission(request))
    if spec.handler_kind in ('update', 'staticpage_update', 'member_activate', 'member_deactivate'):
        return bool(model_admin.has_change_permission(request))
    if spec.handler_kind == 'delete':
        return bool(model_admin.has_delete_permission(request))
    return False
