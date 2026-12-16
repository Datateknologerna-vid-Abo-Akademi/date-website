"""Expense claims belong to the treasurer.

`TreasurerOnlyBackend` refuses every expenses permission (``expenses.*``) and
the app itself to anyone outside ``settings.EXPENSES_TREASURER_GROUP``, whatever
another group or the user's own permission list grants. It only refuses: what a
treasurer may do still comes from the permissions the group holds, through
ModelBackend. Superusers keep access, because Django checks them before asking
any backend.

It must be the first entry of AUTHENTICATION_BACKENDS: Django stops at the
first backend that grants a permission, and at the first that refuses one with
PermissionDenied. Who is in the group is decided by a superuser only (see
SUPERUSER_ONLY_GROUPS in members/admin.py).
"""

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.exceptions import PermissionDenied

APP_LABEL = "expenses"


class TreasurerOnlyBackend:
    def authenticate(self, request, **credentials):
        # Checks permissions only; it never logs anyone in.
        return None

    def has_perm(self, user_obj, perm, obj=None):
        if perm.partition(".")[0] == APP_LABEL:
            self._require_treasurer(user_obj)
        return False

    def has_module_perms(self, user_obj, app_label):
        if app_label == APP_LABEL:
            self._require_treasurer(user_obj)
        return False

    # Django's async checks (user.ahas_perm) skip a backend without these, and
    # ModelBackend would then grant what the sync check refuses.
    async def ahas_perm(self, user_obj, perm, obj=None):
        return await sync_to_async(self.has_perm)(user_obj, perm, obj)

    async def ahas_module_perms(self, user_obj, app_label):
        return await sync_to_async(self.has_module_perms)(user_obj, app_label)

    def _require_treasurer(self, user_obj):
        # Cached on the user object like ModelBackend's permission cache: the
        # admin asks many times per request.
        if not hasattr(user_obj, "_is_expenses_treasurer"):
            user_obj._is_expenses_treasurer = bool(
                user_obj.is_active and user_obj.groups.filter(name=settings.EXPENSES_TREASURER_GROUP).exists()
            )
        if not user_obj._is_expenses_treasurer:
            raise PermissionDenied
