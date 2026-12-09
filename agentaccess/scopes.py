from __future__ import annotations

from dataclasses import dataclass

from django.apps import apps
from django.conf import settings
from django.contrib import admin
from django.utils.translation import gettext_lazy as _
from oauth2_provider.scopes import BaseScopes

# Infrastructure and third-party apps that are never exposed over MCP.
INFRASTRUCTURE_APPS = frozenset(
    {
        'admin',
        'admin_ordering',
        'agentaccess',
        'auth',
        'bootstrap3',
        'channels',
        'contenttypes',
        'daphne',
        'django_ckeditor_5',
        'django_cleanup',
        'django_filters',
        'django_otp',
        'django_otp_webauthn',
        'django_tables2',
        'messages',
        'modeltranslation',
        'oauth2_provider',
        'otp_static',
        'otp_totp',
        'sessions',
        'sites',
        'staticfiles',
        'storages',
        'two_factor',
        'unfold',
        'unfold.contrib.filters',
        'unfold.contrib.forms',
        'unfold.contrib.inlines',
    }
)

# Local apps whose data is too sensitive to expose via MCP (read or write).
SENSITIVE_EXCLUDED_APPS = frozenset(
    {
        'alumni',
        'feedback',
        'harassment',
    }
)

EXCLUDED_APPS = INFRASTRUCTURE_APPS | SENSITIVE_EXCLUDED_APPS
APP_CAPABILITY_FLAGS = {'booking': 'BOOKING_ENABLED', 'expenses': 'EXPENSES_ENABLED'}

SCOPE_ACTIONS = ('read', 'write', 'delete')

ACTION_TO_DJANGO_PREFIXES: dict[str, tuple[str, ...]] = {
    'read': ('view',),
    'write': ('add', 'change'),
    'delete': ('delete',),
}


@dataclass(frozen=True)
class AppScopeGroup:
    app_label: str
    verbose_name: str
    read_scope: str
    write_scope: str
    delete_scope: str

    @property
    def all_scopes(self) -> tuple[str, str, str]:
        return (self.read_scope, self.write_scope, self.delete_scope)


def is_app_exposed(app_label: str) -> bool:
    flag = APP_CAPABILITY_FLAGS.get(app_label)
    return app_label not in EXCLUDED_APPS and (flag is None or bool(getattr(settings, flag, False)))


def get_exposed_app_labels() -> list[str]:
    """Return sorted app labels for local apps with at least one exposed admin model."""
    from .privacy import is_model_exposed

    return sorted({model._meta.app_label for model in admin.site._registry if is_model_exposed(model)})


def get_app_verbose_name(app_label: str) -> str:
    try:
        app_config = apps.get_app_config(app_label)
        return str(app_config.verbose_name)
    except LookupError:
        return app_label


def required_scope_for(action: str, app_label: str) -> str:
    if action not in SCOPE_ACTIONS:
        raise ValueError(f'Unknown scope action: {action!r}')
    return f'{action}:{app_label}'


def parse_scope(scope: str) -> tuple[str, str] | None:
    if ':' not in scope:
        return None
    action, app_label = scope.split(':', 1)
    if action not in SCOPE_ACTIONS or not app_label:
        return None
    if not is_app_exposed(app_label):
        return None
    return action, app_label


def get_all_scope_descriptions() -> dict[str, str]:
    descriptions: dict[str, str] = {}
    for app_label in get_exposed_app_labels():
        label = get_app_verbose_name(app_label)
        descriptions[f'read:{app_label}'] = str(_('Läs %(app)s') % {'app': label})
        descriptions[f'write:{app_label}'] = str(_('Skapa och ändra i %(app)s') % {'app': label})
        descriptions[f'delete:{app_label}'] = str(_('Radera i %(app)s') % {'app': label})
    return descriptions


def validate_scope_list(scopes: list[str] | set[str] | tuple[str, ...]) -> list[str]:
    allowed = set(get_all_scope_descriptions())
    return sorted({scope for scope in scopes if scope in allowed})


def group_scopes_by_app(scopes: list[str] | set[str] | tuple[str, ...] | None = None) -> list[AppScopeGroup]:
    """Group scopes by app for the token minting form and OAuth consent screen.

    When ``scopes`` is ``None``, returns groups for all exposed installed apps.
    Otherwise returns groups for apps represented in ``scopes``.
    """
    if scopes is None:
        app_labels = get_exposed_app_labels()
    else:
        seen: set[str] = set()
        for scope in scopes:
            parsed = parse_scope(scope)
            if parsed is not None:
                seen.add(parsed[1])
        app_labels = sorted(seen)

    return [
        AppScopeGroup(
            app_label=app_label,
            verbose_name=get_app_verbose_name(app_label),
            read_scope=f'read:{app_label}',
            write_scope=f'write:{app_label}',
            delete_scope=f'delete:{app_label}',
        )
        for app_label in app_labels
    ]


class AgentAccessScopes(BaseScopes):
    """Dynamic OAuth 2.1 scope backend reflecting installed exposed apps."""

    def get_all_scopes(self):
        return get_all_scope_descriptions()

    def get_available_scopes(self, application=None, request=None, *args, **kwargs):
        return list(get_all_scope_descriptions().keys())

    def get_default_scopes(self, application=None, request=None, *args, **kwargs):
        # Never pre-grant scopes when a client omits the scope parameter.
        return []
