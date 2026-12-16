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


class _SuperuserEditsOnly:
    """Only a superuser adds or changes OAuth credentials; others may still view and revoke them.

    A token's user, checksum and scope are plain form fields: anyone who could
    edit them could point their own token at the treasurer or a superuser, and
    the MCP bridge acts as whoever the token names.
    """

    # Narrow only: the toolkit already refuses adding tokens and grants by hand.
    def has_add_permission(self, request):
        return request.user.is_superuser and super().has_add_permission(request)

    def has_change_permission(self, request, obj=None):
        return request.user.is_superuser and super().has_change_permission(request, obj)


if getattr(settings, 'USE_UNFOLD', False):

    class OAuthApplicationAdmin(_SuperuserEditsOnly, ModelAdmin, ApplicationAdmin):  # type: ignore[misc]
        pass

    class OAuthAccessTokenAdmin(_SuperuserEditsOnly, ModelAdmin, AccessTokenAdmin):  # type: ignore[misc]
        pass

    class OAuthGrantAdmin(_SuperuserEditsOnly, ModelAdmin, GrantAdmin):  # type: ignore[misc]
        pass

    class OAuthIDTokenAdmin(_SuperuserEditsOnly, ModelAdmin, IDTokenAdmin):  # type: ignore[misc]
        pass

    class OAuthRefreshTokenAdmin(_SuperuserEditsOnly, ModelAdmin, RefreshTokenAdmin):  # type: ignore[misc]
        pass

else:

    class OAuthApplicationAdmin(_SuperuserEditsOnly, ApplicationAdmin):  # type: ignore[no-redef]
        pass

    class OAuthAccessTokenAdmin(_SuperuserEditsOnly, AccessTokenAdmin):  # type: ignore[no-redef]
        pass

    class OAuthGrantAdmin(_SuperuserEditsOnly, GrantAdmin):  # type: ignore[no-redef]
        pass

    class OAuthIDTokenAdmin(_SuperuserEditsOnly, IDTokenAdmin):  # type: ignore[no-redef]
        pass

    class OAuthRefreshTokenAdmin(_SuperuserEditsOnly, RefreshTokenAdmin):  # type: ignore[no-redef]
        pass
