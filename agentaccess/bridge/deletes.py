"""Scoped cascade deletion with signal, permission, and row-lock enforcement."""

from __future__ import annotations

from typing import Any

from django.contrib import admin
from django.contrib.admin.models import LogEntry
from django.db import DEFAULT_DB_ALIAS, models, router, transaction
from django.db.models.deletion import Collector, get_candidate_relations_to_delete
from django.db.models.signals import post_delete, pre_delete
from django.http import HttpRequest
from django_cleanup.handlers import delete_all_post_delete

from agentaccess.auth import ResolvedToken
from agentaccess.privacy import is_model_exposed, is_personal_data_model
from agentaccess.scopes import is_app_exposed, required_scope_for

from .common import ToolExecutionError

# The only reviewed implicit join table reachable from a generic delete. Its
# rows belong to publications and still require that app's delete scope.
CASCADE_ONLY_MODELS = frozenset({('publications', 'publicationcollection_allowed_membership_types')})
SUPPORTED_ON_DELETE = (models.CASCADE, models.PROTECT, models.RESTRICT, models.SET_NULL, models.DO_NOTHING)
# These overrides only clean up files. Use the collector instead, with the
# reviewed django-cleanup receiver handling files after a successful commit.
FILE_ONLY_DELETE_OVERRIDES = frozenset({'instagram.models.IgUrl.delete', 'publications.models.PDFFile.delete'})


def _unsupported_delete() -> ToolExecutionError:
    return ToolExecutionError('permission_denied', 'This deletion has unsupported side effects. Use Django admin.')


def check_delete_signals(model: type[models.Model]) -> bool:
    # Import lazily so loading agentaccess does not eagerly import views/PDF libs at ASGI startup.
    from date.views import bump_homepage_version
    from staticpages.context_processors import invalidate_nav_cache

    # Django 6.0 has no public API to distinguish a reviewed receiver from
    # arbitrary mutation hooks. This mirrors Signal.send's receiver lookup.
    if pre_delete.has_listeners(model):
        raise _unsupported_delete()
    sync_receivers, async_receivers = post_delete._live_receivers(model)
    reviewed = {delete_all_post_delete, bump_homepage_version, invalidate_nav_cache}
    if async_receivers or any(receiver not in reviewed for receiver in sync_receivers):
        raise _unsupported_delete()
    return delete_all_post_delete in sync_receivers


class _ScopedDeletionCollector(Collector):
    def __init__(self, *, using: str, origin: models.Model, scopes: frozenset[str], request: HttpRequest, site):
        super().__init__(using=using, origin=origin, force_collection=True)
        self.scopes = scopes
        self.request = request
        self.site = site

    def _check_model(self, model: type[models.Model]) -> None:
        opts = model._meta
        key = (opts.app_label, opts.model_name or '')
        if (
            not is_app_exposed(opts.app_label)
            or is_personal_data_model(model)
            or not (is_model_exposed(model) or key in CASCADE_ONLY_MODELS)
        ):
            raise ToolExecutionError('permission_denied', 'Deletion would affect a model outside agent access.')
        scope = required_scope_for('delete', opts.app_label)
        if scope not in self.scopes:
            raise ToolExecutionError(
                'insufficient_scope',
                f'Missing required scope: {scope}',
                details={'required_scope': scope},
            )
        if not opts.managed or any(hasattr(field, 'bulk_related_objects') for field in opts.private_fields):
            raise _unsupported_delete()
        if any(
            getattr(relation, 'on_delete', None) not in SUPPORTED_ON_DELETE
            for relation in get_candidate_relations_to_delete(opts)
        ):
            raise _unsupported_delete()

    def _check_admin_access(self, model: type[models.Model], objs, *, change: bool = False) -> None:
        if not self.site.is_registered(model):
            return
        related_admin = self.site.get_model_admin(model)
        permission = related_admin.has_change_permission if change else related_admin.has_delete_permission
        keys = {obj.pk for obj in objs}
        allowed_keys = set(
            related_admin.get_queryset(self.request).using(self.using).filter(pk__in=keys).values_list('pk', flat=True)
        )
        if keys != allowed_keys or any(not permission(self.request, obj) for obj in objs):
            raise ToolExecutionError('permission_denied', 'Deletion requires permissions on related objects.')

    def add(self, objs, *args, **kwargs):
        if objs:
            model = type(objs[0])
            self._check_model(model)
            # Unreviewed signals can mutate rows outside the collector's plan.
            check_delete_signals(model)
            self._check_admin_access(model, objs)
        return super().add(objs, *args, **kwargs)

    def related_objects(self, related_model, related_fields, objs):
        return super().related_objects(related_model, related_fields, objs).select_for_update()

    def add_field_update(self, field, value, objs):
        if objs:
            self._check_model(field.model)
            if field.remote_field.on_delete is models.SET_NULL:
                scope = required_scope_for('write', field.model._meta.app_label)
                if scope not in self.scopes:
                    raise ToolExecutionError(
                        'insufficient_scope',
                        f'Missing required scope: {scope}',
                        details={'required_scope': scope},
                    )
                self._check_admin_access(field.model, objs, change=True)
            super().add_field_update(field, value, objs)


def handle_generic_delete(
    model: type[models.Model],
    model_admin: admin.ModelAdmin,
    request: HttpRequest,
    resolved: ResolvedToken,
    arguments: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    obj_id = arguments.get('id')
    if obj_id is None or obj_id == '':
        raise ToolExecutionError('validation_failed', 'id is required.')

    using = router.db_for_write(model)
    if using != DEFAULT_DB_ALIAS:
        raise _unsupported_delete()

    with transaction.atomic(using=using):
        try:
            # Lock the base table row directly so PostgreSQL never runs FOR UPDATE
            # against ModelAdmin.get_queryset() annotations, DISTINCT, or outer joins.
            locked = model._base_manager.using(using).select_for_update().filter(pk=obj_id).first()
        except (TypeError, ValueError) as exc:
            raise ToolExecutionError('validation_failed', 'Invalid id.') from exc
        if locked is None:
            raise ToolExecutionError('not_found', 'Object not found.')
        qs = model_admin.get_queryset(request).using(using).filter(pk=locked.pk)
        obj = qs.first()
        if obj is None:
            raise ToolExecutionError('not_found', 'Object not found.')
        if not model_admin.has_delete_permission(request, obj):
            raise ToolExecutionError('permission_denied', 'Permission denied to delete this object.')

        if type(model_admin).delete_model is not admin.ModelAdmin.delete_model:
            raise _unsupported_delete()
        if model.delete is not models.Model.delete:
            delete_method = f'{model.delete.__module__}.{model.delete.__qualname__}'
            if delete_method not in FILE_ONLY_DELETE_OVERRIDES or not check_delete_signals(model):
                raise _unsupported_delete()

        collector = _ScopedDeletionCollector(
            using=using,
            origin=obj,
            scopes=resolved.scopes,
            request=request,
            site=model_admin.admin_site,
        )
        try:
            collector.collect([obj])
        except (models.ProtectedError, models.RestrictedError) as exc:
            raise ToolExecutionError('validation_failed', 'Protected related objects prevent this deletion.') from exc
        if collector.fast_deletes:
            raise _unsupported_delete()

        _to_delete, model_count, perms_needed, protected = model_admin.get_deleted_objects([obj], request)
        if perms_needed:
            raise ToolExecutionError(
                'permission_denied',
                'Deleting this object requires permissions on related objects.',
                details={'permissions_needed': sorted(str(p) for p in perms_needed)},
            )
        if protected:
            raise ToolExecutionError(
                'validation_failed',
                'Object cannot be deleted because protected related objects reference it.',
                details={'protected_count': len(protected)},
            )

        deleted_id = obj.pk
        entries = model_admin.log_deletions(request, qs)
        if entries:
            entry_ids = [entry.pk for entry in entries if getattr(entry, 'pk', None)]
            if entry_ids:
                LogEntry.objects.filter(pk__in=entry_ids).update(
                    change_message=f'Deleted via MCP ({resolved.client_name})'
                )
        collector.delete()

    return (
        {
            'id': deleted_id,
            'deleted': True,
            'deleted_counts': {str(k): int(v) for k, v in model_count.items()},
        },
        str(deleted_id),
    )
