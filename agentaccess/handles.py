"""Per-token HMAC-SHA256 pseudonymous handle derivation and mapping storage."""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass
from typing import Any

from .models import OAuthTokenHandleKey, PersonalToken, TokenHandleMapping


@dataclass(frozen=True)
class HandleContext:
    """Identifies the active token for pseudonymous handle derivation and tracking."""

    handle_key: str
    owner_member: Any
    personal_token: PersonalToken | None = None
    oauth_token: Any | None = None

    def derive(self, app_label: str, model_name: str, pk: Any, *, target_member: Any = None) -> str:
        handle = derive_handle(self.handle_key, app_label, model_name, pk)
        self.record_mapping(
            handle=handle,
            app_label=app_label,
            model_name=model_name,
            pk=pk,
            target_member=target_member,
        )
        return handle

    def derive_for_member(self, member: Any) -> str:
        return self.derive('members', 'member', member.pk, target_member=member)

    def record_mapping(
        self,
        *,
        handle: str,
        app_label: str,
        model_name: str,
        pk: Any,
        target_member: Any = None,
    ) -> None:
        defaults = {
            'member': self.owner_member,
            'target_app_label': app_label,
            'target_model_name': model_name,
            'target_pk': str(pk),
            'target_member': target_member,
        }
        if self.personal_token is not None:
            TokenHandleMapping.objects.update_or_create(
                personal_token=self.personal_token,
                handle=handle,
                defaults=defaults,
            )
        elif self.oauth_token is not None:
            TokenHandleMapping.objects.update_or_create(
                oauth_token=self.oauth_token,
                handle=handle,
                defaults=defaults,
            )

    def resolve_member_pk(self, handle: str) -> int | None:
        if not handle:
            return None
        qs = TokenHandleMapping.objects.filter(
            handle=handle,
            target_app_label='members',
            target_model_name='member',
        )
        if self.personal_token is not None:
            qs = qs.filter(personal_token=self.personal_token)
        elif self.oauth_token is not None:
            qs = qs.filter(oauth_token=self.oauth_token)
        else:
            return None
        mapping = qs.first()
        if mapping is None:
            return None
        try:
            return int(mapping.target_pk)
        except TypeError, ValueError:
            return None


def get_oauth_token_handle_key(oauth_token) -> str:
    record, _created = OAuthTokenHandleKey.objects.get_or_create(oauth_token=oauth_token)
    return record.handle_key


def derive_handle(handle_key: str, app_label: str, model_name: str, pk: Any) -> str:
    """Derive a per-token pseudonymous handle such as ``m_7c3f9a2b41de``.

    Computes the first 12 hex characters of
    ``HMAC-SHA256(key=handle_key, message="<app>.<model>:<pk>")``.
    """
    key_bytes = bytes.fromhex(handle_key)
    message = f'{app_label}.{model_name}:{pk}'.encode()
    digest = hmac.new(key_bytes, message, hashlib.sha256).hexdigest()[:12]
    prefix = 'm' if (app_label == 'members' and model_name == 'member') else 'h'
    return f'{prefix}_{digest}'
