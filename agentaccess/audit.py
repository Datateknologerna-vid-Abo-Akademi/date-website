from __future__ import annotations

from ipaddress import ip_address as parse_ip_address
from typing import Any

from django.conf import settings

from .models import AgentAuditLog, PersonalToken
from .privacy_policy import sanitize_arguments_for_audit


def _normalize_ip(value: str | None) -> str | None:
    if not value or '%' in value:
        return None
    try:
        return str(parse_ip_address(value.strip()))
    except ValueError:
        return None


def get_client_ip_from_headers(headers: dict[str, str], remote_addr: str | None = None) -> str | None:
    # Cloudflare must be the only route to the origin when this setting is on.
    if getattr(settings, 'TRUST_CLOUDFLARE_CLIENT_IP', False):
        cf_ip = _normalize_ip(headers.get('cf-connecting-ip'))
        if cf_ip is not None:
            return cf_ip
    # Let the server handle forwarding from proxies it trusts. Do not parse a
    # client-supplied forwarding chain here.
    return _normalize_ip(remote_addr)


def get_client_ip_from_django_request(request) -> str | None:
    headers = {'cf-connecting-ip': request.META.get('HTTP_CF_CONNECTING_IP', '')}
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
        ip_address=_normalize_ip(ip_address),
    )
