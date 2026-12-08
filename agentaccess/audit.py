from __future__ import annotations

from typing import Any

from django.conf import settings

from .models import AgentAuditLog, PersonalToken
from .privacy import sanitize_arguments_for_audit


def get_client_ip_from_headers(headers: dict[str, str], remote_addr: str | None = None) -> str | None:
    if getattr(settings, 'TRUST_CLOUDFLARE_CLIENT_IP', False):
        cf_ip = headers.get('cf-connecting-ip', '').strip()
        if cf_ip:
            return cf_ip
    xff = headers.get('x-forwarded-for', '').strip()
    if xff:
        first = xff.split(',', 1)[0].strip()
        if first:
            return first
    real_ip = headers.get('x-real-ip', '').strip()
    if real_ip:
        return real_ip
    return remote_addr or None


def get_client_ip_from_django_request(request) -> str | None:
    headers = {
        'cf-connecting-ip': request.META.get('HTTP_CF_CONNECTING_IP', ''),
        'x-forwarded-for': request.META.get('HTTP_X_FORWARDED_FOR', ''),
        'x-real-ip': request.META.get('HTTP_X_REAL_IP', ''),
    }
    return get_client_ip_from_headers(headers, request.META.get('REMOTE_ADDR'))


def record_audit_event(
    *,
    action: str,
    outcome: str,
    member: Any = None,
    personal_token: PersonalToken | None = None,
    oauth_token: Any = None,
    token_label: str = '',
    client_name: str = '',
    tool: str = '',
    app_label: str = '',
    model_name: str = '',
    object_pk: str = '',
    arguments: dict[str, Any] | None = None,
    ip_address: str | None = None,
) -> AgentAuditLog:
    if not token_label:
        if personal_token is not None:
            token_label = f'{personal_token.name} ({personal_token.prefix})'
        elif oauth_token is not None:
            app_name = oauth_token.application.name if oauth_token.application_id else 'oauth'
            token_label = f'oauth:{app_name} (#{oauth_token.pk})'

    return AgentAuditLog.objects.create(
        personal_token=personal_token,
        oauth_token=oauth_token,
        token_label=token_label[:150],
        member=member,
        client_name=client_name[:150],
        tool=tool[:150],
        app_label=app_label[:100],
        model_name=model_name[:100],
        object_pk=str(object_pk)[:64] if object_pk is not None else '',
        action=action,
        outcome=outcome,
        argument_summary=sanitize_arguments_for_audit(arguments) if arguments is not None else '',
        ip_address=ip_address,
    )
