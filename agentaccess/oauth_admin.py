"""Unfold-compatible admin wrappers for django-oauth-toolkit models.

Follows the same C3-MRO-safe shim pattern as ``members.admin._UserAdminBase``:
when ``USE_UNFOLD=True``, Unfold's ``ModelAdmin`` is mixed in ahead of the
toolkit's ``admin.ModelAdmin`` subclasses; when ``USE_UNFOLD=False`` we inherit
directly from the toolkit's classes so the MRO never repeats ``admin.ModelAdmin``.
"""

from django.conf import settings
from oauth2_provider.admin import (
    AccessTokenAdmin,
    ApplicationAdmin,
    GrantAdmin,
    IDTokenAdmin,
    RefreshTokenAdmin,
)

from core.admin_base import ModelAdmin

if getattr(settings, 'USE_UNFOLD', False):

    class OAuthApplicationAdmin(ModelAdmin, ApplicationAdmin):  # type: ignore[misc]
        pass

    class OAuthAccessTokenAdmin(ModelAdmin, AccessTokenAdmin):  # type: ignore[misc]
        pass

    class OAuthGrantAdmin(ModelAdmin, GrantAdmin):  # type: ignore[misc]
        pass

    class OAuthIDTokenAdmin(ModelAdmin, IDTokenAdmin):  # type: ignore[misc]
        pass

    class OAuthRefreshTokenAdmin(ModelAdmin, RefreshTokenAdmin):  # type: ignore[misc]
        pass

else:

    class OAuthApplicationAdmin(ApplicationAdmin):  # type: ignore[no-redef]
        pass

    class OAuthAccessTokenAdmin(AccessTokenAdmin):  # type: ignore[no-redef]
        pass

    class OAuthGrantAdmin(GrantAdmin):  # type: ignore[no-redef]
        pass

    class OAuthIDTokenAdmin(IDTokenAdmin):  # type: ignore[no-redef]
        pass

    class OAuthRefreshTokenAdmin(RefreshTokenAdmin):  # type: ignore[no-redef]
        pass
