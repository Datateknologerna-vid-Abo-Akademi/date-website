"""Per-token HMAC-SHA256 pseudonymous handle derivation and mapping storage."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from django.utils import timezone

from .models import OAuthTokenHandleKey, PersonalToken, TokenHandleMapping


@dataclass
class HandleContext:
    """Identifies the active token for pseudonymous handle derivation and tracking."""

    handle_key: str
    owner_member: Any
    personal_token: PersonalToken | None = None
    oauth_token: Any | None = None
    _batch_depth: int = field(default=0, init=False, repr=False, compare=False)
    _pending: dict[str, tuple[str, str, str, Any]] = field(default_factory=dict, init=False, repr=False, compare=False)

    @contextmanager
    def batch(self) -> Iterator[None]:
        """Buffer handle mapping writes across a list/get call and flush them in bulk."""
        self._batch_depth += 1
        try:
            yield
        except Exception:
            if self._batch_depth == 1:
                self._pending.clear()
            raise
        else:
            if self._batch_depth == 1:
                self.flush()
        finally:
            self._batch_depth -= 1

    def flush(self) -> None:
        """Persist all buffered handle mappings in at most three bulk queries."""
        if not self._pending:
            return
        pending = dict(self._pending)
        self._pending.clear()

        token_filter: dict[str, Any]
        if self.personal_token is not None:
            token_filter = {'personal_token': self.personal_token}
        elif self.oauth_token is not None:
            token_filter = {'oauth_token': self.oauth_token}
        else:
            return

        now = timezone.now()
        existing = set(
            TokenHandleMapping.objects.filter(**token_filter, handle__in=pending.keys()).values_list(
                'handle', flat=True
            )
        )
        if existing:
            TokenHandleMapping.objects.filter(**token_filter, handle__in=existing).update(last_seen_at=now)

        new_rows = [
            TokenHandleMapping(
                personal_token=self.personal_token,
                oauth_token=self.oauth_token,
                member=self.owner_member,
                handle=handle,
                target_app_label=app_label,
                target_model_name=model_name,
                target_pk=target_pk,
                target_member=target_member,
            )
            for handle, (app_label, model_name, target_pk, target_member) in pending.items()
            if handle not in existing
        ]
        if new_rows:
            TokenHandleMapping.objects.bulk_create(new_rows, ignore_conflicts=True)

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
        if self._batch_depth > 0:
            self._pending[handle] = (app_label, model_name, str(pk), target_member)
            return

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
    try:
        return oauth_token.handle_key_record.handle_key
    except OAuthTokenHandleKey.DoesNotExist:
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
