from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from oauth2_provider.models import get_access_token_model

from .handles import HandleContext, get_oauth_token_handle_key
from .models import TOKEN_PREFIX_TAG, PersonalToken

MemberModel = get_user_model()
LAST_USED_AT_UPDATE_INTERVAL = timedelta(seconds=60)


@dataclass
class ResolvedToken:
    """Verified bearer credential resolved to a freshly loaded active staff Member."""

    kind: str  # "personal" or "oauth"
    member: Any
    scopes: frozenset[str]
    client_name: str
    rate_limit_key: str
    handle_context: HandleContext
    personal_token: PersonalToken | None = None
    oauth_token: Any | None = None
    resource: str = ''
    expires_at: int | None = None


def get_mcp_resource_url() -> str:
    url = getattr(settings, 'MCP_RESOURCE_URL', '')
    if (
        not isinstance(url, str)
        or any(char in url for char in '?#\\')
        or any(ord(char) <= 32 or ord(char) >= 127 for char in url)
        or url.endswith('/')
    ):
        return ''
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError:
        return ''
    if parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None or port == 0:
        return ''
    return url


def get_resource_metadata_url() -> str | None:
    resource_url = get_mcp_resource_url()
    if not resource_url:
        return None
    parsed = urlsplit(resource_url)
    path = parsed.path.lstrip('/')
    base = f'{parsed.scheme}://{parsed.netloc}/.well-known/oauth-protected-resource'
    return f'{base}/{path}' if path else base


def token_matches_mcp_resource(resources: object) -> bool:
    """Require every RFC 8707 audience to exactly match the configured MCP endpoint."""
    expected = get_mcp_resource_url()
    return bool(
        expected
        and isinstance(resources, (list, tuple))
        and resources
        and all(isinstance(uri, str) and uri == expected for uri in resources)
    )


def _is_active_staff_member(member: Any | None) -> bool:
    return bool(member is not None and member.is_active and member.is_staff)


def load_active_staff_member(member_id: int) -> Any | None:
    """Re-fetch member from DB so active/staff/group changes apply on the next call."""
    member = MemberModel.objects.filter(pk=member_id).first()
    if not _is_active_staff_member(member):
        return None
    return member


def verify_bearer_token_sync(raw_token: str) -> ResolvedToken | None:
    """Verify either a PersonalToken or an OAuth 2.1 AccessToken.

    Always loads a fresh owning Member from the database and enforces:
    - token exists, is not revoked, and is not expired
    - OAuth tokens are strictly audience-bound to MCP_RESOURCE_URL
    - owning Member is active and currently staff (STAFF_GROUPS or superuser)
    """
    if not raw_token or not getattr(settings, 'MCP_ENABLED', False):
        return None

    resource_url = get_mcp_resource_url()
    if not resource_url:
        return None

    # 1. Personal access token path (mcp_<prefix>.<secret>)
    if raw_token.startswith(TOKEN_PREFIX_TAG):
        personal = PersonalToken.verify_raw_token(raw_token)
        if personal is None:
            return None
        member = personal.member
        if not _is_active_staff_member(member):
            return None
        now = timezone.now()
        if personal.last_used_at is None or now - personal.last_used_at >= LAST_USED_AT_UPDATE_INTERVAL:
            PersonalToken.objects.filter(pk=personal.pk).update(last_used_at=now)
        handle_ctx = HandleContext(
            handle_key=personal.handle_key,
            owner_member=member,
            personal_token=personal,
        )
        return ResolvedToken(
            kind='personal',
            member=member,
            scopes=personal.scope_set,
            client_name=personal.name,
            rate_limit_key=f'pt:{personal.pk}',
            handle_context=handle_ctx,
            personal_token=personal,
            resource=resource_url,
            expires_at=int(personal.expires_at.timestamp()),
        )

    # 2. OAuth 2.1 access token path (django-oauth-toolkit, lookup by SHA-256 checksum)
    AccessToken = get_access_token_model()
    checksum = hashlib.sha256(raw_token.encode()).hexdigest()
    oauth_token = (
        AccessToken.objects.select_related('application', 'user', 'handle_key_record')
        .filter(token_checksum=checksum)
        .first()
    )
    if oauth_token is None:
        return None
    if oauth_token.is_expired():
        return None
    if not oauth_token.user_id:
        return None
    if not token_matches_mcp_resource(oauth_token.resource):
        return None

    member = oauth_token.user
    if not _is_active_staff_member(member):
        return None

    client_name = ''
    if oauth_token.application_id:
        client_name = oauth_token.application.name or oauth_token.application.client_id
    handle_key = get_oauth_token_handle_key(oauth_token)
    handle_ctx = HandleContext(
        handle_key=handle_key,
        owner_member=member,
        oauth_token=oauth_token,
    )
    return ResolvedToken(
        kind='oauth',
        member=member,
        scopes=frozenset((oauth_token.scope or '').split()),
        client_name=client_name or 'oauth-client',
        rate_limit_key=f'ot:{oauth_token.pk}',
        handle_context=handle_ctx,
        oauth_token=oauth_token,
        resource=resource_url,
        expires_at=int(oauth_token.expires.timestamp()),
    )


def check_token_rate_limit(rate_limit_key: str) -> tuple[bool, int]:
    """Fixed-window per-token rate limit (requests per minute).

    Returns ``(allowed, retry_after_seconds)``.
    """
    limit = int(getattr(settings, 'MCP_RATE_LIMIT_PER_MINUTE', 60))
    if limit <= 0:
        return True, 0

    now = int(time.time())
    window = now // 60
    cache_key = f'agentaccess:rl:{rate_limit_key}:{window}'
    if cache.add(cache_key, 1, timeout=65):
        return True, 0
    try:
        new_count = cache.incr(cache_key)
    except ValueError:
        cache.add(cache_key, 1, timeout=65)
        return True, 0
    if int(new_count) > limit:
        retry_after = max(1, 60 - (now % 60))
        return False, retry_after
    return True, 0


def build_www_authenticate(
    *,
    error: str,
    description: str,
    scope: str | None = None,
) -> str:
    def _escape(val: str) -> str:
        return str(val).replace('\r', '').replace('\n', '').replace('\\', '\\\\').replace('"', '\\"')

    parts = [f'error="{_escape(error)}"', f'error_description="{_escape(description)}"']
    if scope:
        parts.append(f'scope="{_escape(scope)}"')
    metadata_url = get_resource_metadata_url()
    if metadata_url:
        parts.append(f'resource_metadata="{_escape(metadata_url)}"')
    return 'Bearer ' + ', '.join(parts)
