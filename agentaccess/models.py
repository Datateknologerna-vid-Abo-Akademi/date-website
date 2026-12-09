from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

DEFAULT_TOKEN_TTL_DAYS = 10
MAX_TOKEN_TTL_DAYS = 365
TOKEN_PREFIX_TAG = 'mcp_'  # noqa: S105


def hash_personal_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


def generate_handle_key() -> str:
    return secrets.token_hex(32)


class PersonalToken(models.Model):
    """Staff-owned personal access token for the /mcp endpoint.

    The raw secret is returned once on minting and never stored; lookups match
    its SHA-256 hex digest and the short non-secret prefix identifies the token
    in the UI and audit logs.
    """

    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='agent_personal_tokens',
        verbose_name=_('Medlem'),
    )
    name = models.CharField(_('Namn'), max_length=120)
    prefix = models.CharField(_('Prefix'), max_length=20, unique=True, db_index=True)
    token_hash = models.CharField(_('Token-hash'), max_length=64, unique=True, db_index=True)
    handle_key = models.CharField(_('Handle-nyckel'), max_length=64, default=generate_handle_key)
    scopes = models.TextField(_('Behörighetsområden'), blank=True)
    created_at = models.DateTimeField(_('Skapad'), auto_now_add=True)
    expires_at = models.DateTimeField(_('Upphör'))
    last_used_at = models.DateTimeField(_('Senast använd'), null=True, blank=True)
    revoked_at = models.DateTimeField(_('Återkallad'), null=True, blank=True)

    class Meta:
        ordering = ('-created_at',)
        verbose_name = _('personlig agentnyckel')
        verbose_name_plural = _('personliga agentnycklar')
        indexes = [
            models.Index(fields=['member', 'revoked_at'], name='agent_pt_member_revoked_idx'),
        ]

    def __str__(self) -> str:
        return f'{self.name} ({self.prefix}…)'

    @property
    def is_expired(self) -> bool:
        return timezone.now() >= self.expires_at

    @property
    def is_revoked(self) -> bool:
        return self.revoked_at is not None

    @property
    def is_active(self) -> bool:
        return not self.is_revoked and not self.is_expired

    @property
    def scope_set(self) -> frozenset[str]:
        return frozenset(self.scopes.split())

    def revoke(self) -> None:
        if self.revoked_at is None:
            self.revoked_at = timezone.now()
            self.save(update_fields=['revoked_at'])

    @classmethod
    def mint(
        cls,
        *,
        member,
        name: str,
        scopes: list[str] | set[str] | tuple[str, ...],
        ttl_days: int = DEFAULT_TOKEN_TTL_DAYS,
    ) -> tuple[PersonalToken, str]:
        if ttl_days < 1 or ttl_days > MAX_TOKEN_TTL_DAYS:
            raise ValueError(f'ttl_days must be between 1 and {MAX_TOKEN_TTL_DAYS}')

        key_part = secrets.token_hex(6)
        secret_part = secrets.token_urlsafe(32)
        prefix = f'{TOKEN_PREFIX_TAG}{key_part}'
        raw_token = f'{prefix}.{secret_part}'
        digest = hash_personal_token(raw_token)
        normalized_scopes = ' '.join(sorted({s.strip() for s in scopes if s and s.strip()}))
        expires_at = timezone.now() + timedelta(days=ttl_days)

        token_obj = cls.objects.create(
            member=member,
            name=name.strip(),
            prefix=prefix,
            token_hash=digest,
            handle_key=generate_handle_key(),
            scopes=normalized_scopes,
            expires_at=expires_at,
        )
        return token_obj, raw_token

    @classmethod
    def verify_raw_token(cls, raw_token: str) -> PersonalToken | None:
        if not raw_token or not raw_token.startswith(TOKEN_PREFIX_TAG) or '.' not in raw_token:
            return None
        prefix, _secret = raw_token.split('.', 1)
        if not prefix or len(prefix) > 20:
            return None

        digest = hash_personal_token(raw_token)
        token_obj = cls.objects.select_related('member').filter(prefix=prefix).first()
        if token_obj is None:
            return None
        if not hmac.compare_digest(token_obj.token_hash, digest):
            return None
        if not token_obj.is_active:
            return None
        return token_obj


class OAuthTokenHandleKey(models.Model):
    """Per-OAuth-access-token HMAC key for pseudonymous handles."""

    oauth_token = models.OneToOneField(
        'oauth2_provider.AccessToken',
        on_delete=models.CASCADE,
        related_name='handle_key_record',
        verbose_name=_('OAuth-token'),
    )
    handle_key = models.CharField(_('Handle-nyckel'), max_length=64, default=generate_handle_key)
    created_at = models.DateTimeField(_('Skapad'), auto_now_add=True)

    class Meta:
        verbose_name = _('OAuth handle-nyckel')
        verbose_name_plural = _('OAuth handle-nycklar')

    def __str__(self) -> str:
        return f'HandleKey(oauth_token={self.oauth_token_id})'


class TokenHandleMapping(models.Model):
    """Records pseudonymous handles emitted for a token so its owner can resolve them."""

    personal_token = models.ForeignKey(
        PersonalToken,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='handle_mappings',
        verbose_name=_('Personlig nyckel'),
    )
    oauth_token = models.ForeignKey(
        'oauth2_provider.AccessToken',
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='handle_mappings',
        verbose_name=_('OAuth-token'),
    )
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='agent_handle_mappings',
        verbose_name=_('Nyckelägare'),
    )
    handle = models.CharField(_('Handle'), max_length=32, db_index=True)
    target_app_label = models.CharField(_('App'), max_length=100)
    target_model_name = models.CharField(_('Modell'), max_length=100)
    target_pk = models.CharField(_('Objekt-ID'), max_length=64)
    target_member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.CASCADE,
        related_name='referenced_by_agent_handles',
        verbose_name=_('Målmedlem'),
    )
    first_seen_at = models.DateTimeField(_('Först sedd'), auto_now_add=True)
    last_seen_at = models.DateTimeField(_('Senast sedd'), auto_now=True)

    class Meta:
        ordering = ('-last_seen_at',)
        verbose_name = _('handle-mappning')
        verbose_name_plural = _('handle-mappningar')
        constraints = [
            models.UniqueConstraint(
                fields=['personal_token', 'handle'],
                condition=Q(personal_token__isnull=False),
                name='agent_handle_unique_personal_token',
            ),
            models.UniqueConstraint(
                fields=['oauth_token', 'handle'],
                condition=Q(oauth_token__isnull=False),
                name='agent_handle_unique_oauth_token',
            ),
        ]
        indexes = [
            models.Index(fields=['member', 'handle'], name='agent_hm_member_handle_idx'),
        ]

    def __str__(self) -> str:
        return f'{self.handle} -> {self.target_app_label}.{self.target_model_name}:{self.target_pk}'


class AgentAuditLog(models.Model):
    """Immutable audit trail for MCP tool calls and token lifecycle events.

    Personal data is never written here; object references on personal-data
    models record the token's pseudonymous handle rather than the raw PK or
    name/email.
    """

    ACTION_READ = 'read'
    ACTION_CREATE = 'create'
    ACTION_UPDATE = 'update'
    ACTION_DELETE = 'delete'
    ACTION_ACTION = 'action'
    ACTION_DISCOVER = 'discover'
    ACTION_LIST_TOOLS = 'list_tools'
    ACTION_TOKEN_MINT = 'token_mint'  # noqa: S105
    ACTION_TOKEN_REVOKE = 'token_revoke'  # noqa: S105
    ACTION_CHOICES = [
        (ACTION_READ, _('Läs')),
        (ACTION_CREATE, _('Skapa')),
        (ACTION_UPDATE, _('Uppdatera')),
        (ACTION_DELETE, _('Radera')),
        (ACTION_ACTION, _('Åtgärd')),
        (ACTION_DISCOVER, _('Upptäckt')),
        (ACTION_LIST_TOOLS, _('Lista verktyg')),
        (ACTION_TOKEN_MINT, _('Nyckel skapad')),
        (ACTION_TOKEN_REVOKE, _('Nyckel återkallad')),
    ]

    OUTCOME_OK = 'ok'
    OUTCOME_PERMISSION_DENIED = 'permission_denied'
    OUTCOME_INSUFFICIENT_SCOPE = 'insufficient_scope'
    OUTCOME_VALIDATION_FAILED = 'validation_failed'
    OUTCOME_NOT_FOUND = 'not_found'
    OUTCOME_RATE_LIMITED = 'rate_limited'
    OUTCOME_ERROR = 'error'
    OUTCOME_CHOICES = [
        (OUTCOME_OK, _('OK')),
        (OUTCOME_PERMISSION_DENIED, _('Behörighet nekad')),
        (OUTCOME_INSUFFICIENT_SCOPE, _('Otillräckligt behörighetsområde')),
        (OUTCOME_VALIDATION_FAILED, _('Validering misslyckades')),
        (OUTCOME_NOT_FOUND, _('Hittades inte')),
        (OUTCOME_RATE_LIMITED, _('Hastighetsbegränsad')),
        (OUTCOME_ERROR, _('Fel')),
    ]

    personal_token = models.ForeignKey(
        PersonalToken,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audit_logs',
        verbose_name=_('Personlig nyckel'),
    )
    oauth_token = models.ForeignKey(
        'oauth2_provider.AccessToken',
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='audit_logs',
        verbose_name=_('OAuth-token'),
    )
    token_label = models.CharField(_('Nyckel'), max_length=150, blank=True)
    member = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='agent_audit_logs',
        verbose_name=_('Medlem'),
    )
    client_name = models.CharField(_('Klient'), max_length=150, blank=True)
    tool = models.CharField(_('Verktyg'), max_length=150, blank=True, db_index=True)
    app_label = models.CharField(_('App'), max_length=100, blank=True, db_index=True)
    model_name = models.CharField(_('Modell'), max_length=100, blank=True)
    object_pk = models.CharField(_('Objekt / Handle'), max_length=64, blank=True)
    action = models.CharField(_('Åtgärd'), max_length=32, choices=ACTION_CHOICES, db_index=True)
    outcome = models.CharField(_('Utfall'), max_length=32, choices=OUTCOME_CHOICES, db_index=True)
    argument_summary = models.TextField(_('Argumentsammanfattning'), blank=True)
    ip_address = models.GenericIPAddressField(_('IP-adress'), null=True, blank=True)
    created_at = models.DateTimeField(_('Tidpunkt'), auto_now_add=True, db_index=True)

    class Meta:
        ordering = ('-created_at',)
        verbose_name = _('agentloggpost')
        verbose_name_plural = _('agentloggposter')
        indexes = [
            models.Index(fields=['member', '-created_at'], name='agent_audit_member_ts_idx'),
            models.Index(fields=['personal_token', '-created_at'], name='agent_audit_pt_ts_idx'),
        ]

    def __str__(self) -> str:
        return f'{self.created_at:%Y-%m-%d %H:%M} {self.action} {self.tool or self.app_label} ({self.outcome})'
