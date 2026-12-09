"""Allowlist policy tables and audit argument sanitization for MCP access."""

from __future__ import annotations

import json
from typing import Any

from django.db import models

from .scopes import is_app_exposed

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


def is_model_exposed(model: type[models.Model]) -> bool:
    key = (model._meta.app_label, model._meta.model_name or '')
    return is_app_exposed(key[0]) and (key in GENERIC_READ_FIELDS or key in PERSONAL_DATA_MODELS)


def is_personal_data_model(model: type[models.Model]) -> bool:
    return (model._meta.app_label, model._meta.model_name) in PERSONAL_DATA_MODELS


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
