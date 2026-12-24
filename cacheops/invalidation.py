# -*- coding: utf-8 -*-
import json
import threading
from funcy import memoize, post_processing, ContextDecorator
from django.db import DEFAULT_DB_ALIAS
from django.db.models.expressions import F, Expression
from distutils.version import StrictVersion

from .conf import settings
from .sharding import get_prefix
from .redis import redis_client, handle_connection_failure, load_script
from .signals import cache_invalidated
from .transaction import queue_when_in_transaction


__all__ = ('invalidate_obj', 'invalidate_model', 'invalidate_all', 'no_invalidation')


@memoize
def redis_can_unlink():
    redis_version = redis_client.info()['redis_version']
    return StrictVersion(redis_version) >= StrictVersion('4.0')


def invalidate_keys(*keys):
    if redis_can_unlink():
        redis_client.execute_command('UNLINK', *keys)
    else:
        redis_client.delete(*keys)


@memoize
def _get_invalidation_models(model):
    model = model._meta.concrete_model
    models = [model]

    def add_children(parent):
        for relation in parent._meta.get_fields(include_hidden=True):
            related_model = getattr(relation, 'related_model', None)
            if related_model is None or parent not in related_model._meta.parents:
                continue
            related_model = related_model._meta.concrete_model
            if related_model not in models:
                models.append(related_model)
                add_children(related_model)

    add_children(model)
    for parent in model._meta.get_parent_list():
        parent = parent._meta.concrete_model
        if parent not in models:
            models.append(parent)

    return tuple(models)


@queue_when_in_transaction(run_on_error=True)
@handle_connection_failure
def invalidate_dict(model, obj_dict, using=DEFAULT_DB_ALIAS):
    if no_invalidation.active or not settings.CACHEOPS_ENABLED:
        return
    model = model._meta.concrete_model
    invalidate = load_script('invalidate', strip=redis_can_unlink())
    serialized_dict = json.dumps(obj_dict, default=str)
    for invalidation_model in _get_invalidation_models(model):
        table = invalidation_model._meta.db_table
        prefix = get_prefix(_cond_dnfs=[(table, list(obj_dict.items()))], dbs=[using])
        invalidate(keys=[prefix], args=[table, serialized_dict])
        cache_invalidated.send(sender=invalidation_model, obj_dict=obj_dict)


def invalidate_obj(obj, using=DEFAULT_DB_ALIAS):
    """
    Invalidates caches that can possibly be influenced by object
    """
    model = obj.__class__._meta.concrete_model
    invalidate_dict(model, get_obj_dict(model, obj), using=using)


@queue_when_in_transaction(run_on_error=True)
@handle_connection_failure
def invalidate_model(model, using=DEFAULT_DB_ALIAS):
    """
    Invalidates all caches for given model.
    NOTE: This is a heavy artillery which uses redis KEYS request,
          which could be relatively slow on large datasets.
    """
    if no_invalidation.active or not settings.CACHEOPS_ENABLED:
        return
    model = model._meta.concrete_model
    for invalidation_model in _get_invalidation_models(model):
        # NOTE: if we use sharding dependent on DNF then this will fail,
        #       which is ok, since it's hard/impossible to predict all the shards
        prefix = get_prefix(tables=[invalidation_model._meta.db_table], dbs=[using])
        conjs_keys = redis_client.keys(
            '%sconj:%s:*' % (prefix, invalidation_model._meta.db_table)
        )
        if conjs_keys:
            cache_keys = redis_client.sunion(conjs_keys)
            invalidate_keys(*(list(cache_keys) + conjs_keys))
        cache_invalidated.send(sender=invalidation_model, obj_dict=None)


@handle_connection_failure
def invalidate_all():
    if no_invalidation.active or not settings.CACHEOPS_ENABLED:
        return
    redis_client.flushdb()
    cache_invalidated.send(sender=None, obj_dict=None)


class InvalidationState(threading.local):
    def __init__(self):
        self.depth = 0

class _no_invalidation(ContextDecorator):
    state = InvalidationState()

    def __enter__(self):
        self.state.depth += 1

    def __exit__(self, type, value, traceback):
        self.state.depth -= 1

    @property
    def active(self):
        return self.state.depth

no_invalidation = _no_invalidation()


### ORM instance serialization

@memoize
def serializable_fields(model):
    return tuple(f for f in model._meta.fields
                   if not isinstance(f, settings.CACHEOPS_SKIP_FIELDS))

@post_processing(dict)
def get_obj_dict(model, obj):
    for field in serializable_fields(model):
        value = getattr(obj, field.attname)
        if value is None:
            yield field.attname, None
        elif isinstance(value, (F, Expression)):
            continue
        else:
            yield field.attname, field.get_prep_value(value)
