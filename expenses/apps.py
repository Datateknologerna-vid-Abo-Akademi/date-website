from django.apps import AppConfig
from django.apps import apps as global_apps
from django.db.models.signals import post_migrate


def provision_treasurer_group(sender, using="default", apps=global_apps, **kwargs):
    """Create the treasurer's group and give it the expenses permissions.

    Django's own receiver that creates the permissions may run after this one
    (receivers run in app-ready order), so they are created here first; that is
    a no-op when they exist. It only adds, so a superuser may give the role more,
    and a deploy restores a group someone deleted or emptied.
    """
    from django.conf import settings
    from django.contrib.auth.management import create_permissions
    from django.contrib.auth.models import Group, Permission

    create_permissions(sender, verbosity=0, using=using, apps=apps)

    group, _created = Group.objects.using(using).get_or_create(name=settings.EXPENSES_TREASURER_GROUP)
    group.permissions.add(*Permission.objects.using(using).filter(content_type__app_label=sender.label))


def check_treasurer_role_is_protected(app_configs, **kwargs):
    """The role must be one only a superuser hands out (members/admin.py)."""
    from django.conf import settings
    from django.core.checks import Error

    protected = settings.SUPERUSER_ONLY_GROUPS
    # A string (a tuple missing its comma) passes `in` as a substring test while
    # the admin's name__in lookups match none of its characters.
    if not isinstance(protected, str) and settings.EXPENSES_TREASURER_GROUP in protected:
        return []
    return [
        Error(
            f"EXPENSES_TREASURER_GROUP ({settings.EXPENSES_TREASURER_GROUP!r}) is not in SUPERUSER_ONLY_GROUPS, "
            "so any member editor could give themselves the treasurer's role.",
            hint="Set SUPERUSER_ONLY_GROUPS = (EXPENSES_TREASURER_GROUP,) after renaming the role.",
            id="expenses.E001",
        )
    ]


class ExpensesConfig(AppConfig):
    name = 'expenses'

    def ready(self):
        from django.core.checks import Tags, register

        register(check_treasurer_role_is_protected, Tags.security)
        post_migrate.connect(provision_treasurer_group, sender=self, dispatch_uid='expenses.provision_treasurer_group')
