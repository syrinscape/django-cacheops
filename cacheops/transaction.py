# -*- coding: utf-8 -*-
import logging
import threading
from collections import defaultdict, namedtuple

import six
from django.db import DEFAULT_DB_ALIAS
from django.db.backends.utils import CursorWrapper
from django.db.transaction import Atomic, get_connection
# Hack for Django < 1.9
try:
    from django.db.transaction import on_commit
except ImportError:
    on_commit = None
from funcy import once, decorator

from .utils import monkey_mix


__all__ = ('queue_when_in_transaction', 'install_cacheops_transaction_support',
           'transaction_states')

logger = logging.getLogger(__name__)

QueuedCallback = namedtuple('QueuedCallback', 'call run_on_error')


class TransactionState(list):
    def begin(self):
        self.append({'cbs': [], 'dirty': False})

    def commit(self):
        context = self.pop()
        if self:
            # savepoint
            self[-1]['cbs'].extend(context['cbs'])
            self[-1]['dirty'] = self[-1]['dirty'] or context['dirty']
        else:
            # transaction
            for callback in context['cbs']:
                callback.call()

    def rollback(self):
        self.pop()

    def push(self, call, run_on_error=False):
        self[-1]['cbs'].append(QueuedCallback(call, run_on_error))

    def recover(self):
        # The database outcome is uncertain. Only replay callbacks explicitly
        # safe after either commit or rollback, such as cache invalidation.
        context = self.pop()
        callbacks = [callback for callback in context['cbs'] if callback.run_on_error]
        if self:
            self[-1]['cbs'].extend(callbacks)
            self[-1]['dirty'] = self[-1]['dirty'] or context['dirty']
        else:
            for callback in callbacks:
                try:
                    callback.call()
                except Exception:
                    logger.exception('Invalidation failed after interrupted transaction')

    def mark_dirty(self):
        self[-1]['dirty'] = True

    def is_dirty(self):
        return any(context['dirty'] for context in self)

class TransactionStates(threading.local):
    def __init__(self):
        super(TransactionStates, self).__init__()
        self._states = defaultdict(TransactionState)

    def __getitem__(self, key):
        return self._states[key or DEFAULT_DB_ALIAS]

    def is_dirty(self, dbs):
        return any(self[db].is_dirty() for db in dbs)

transaction_states = TransactionStates()


def queue_when_in_transaction(func=None, run_on_error=False):
    """Defer until commit, or also run on an unknown outcome if run_on_error is True."""
    decorate = _queue_when_in_transaction(run_on_error)
    return decorate(func) if func is not None else decorate


@decorator
def _queue_when_in_transaction(call, run_on_error):
    if transaction_states[call.using]:
        transaction_states[call.using].push(call, run_on_error=run_on_error)
    else:
        return call()


class AtomicMixIn(object):
    def __enter__(self):
        entering = not transaction_states[self.using]
        transaction_states[self.using].begin()
        try:
            self._no_monkey.__enter__(self)
        except BaseException:
            transaction_states[self.using].rollback()
            raise
        if on_commit and entering:
            on_commit(transaction_states[self.using].commit, self.using)

    def __exit__(self, exc_type, exc_value, traceback):
        connection = get_connection(self.using)
        state = transaction_states[self.using]
        context = state[-1]
        try:
            self._no_monkey.__exit__(self, exc_type, exc_value, traceback)
        except BaseException:
            # A commit callback may already have popped this frame. Do not touch
            # another frame or repeat callbacks that have started running.
            if state and state[-1] is context:
                try:
                    try:
                        if not connection.in_atomic_block:
                            # Roll back any uncommitted work and discard pending
                            # Django hooks before a later transaction can reuse them.
                            connection.close()
                    finally:
                        state.recover()
                except Exception:
                    logger.exception('Failed to clean up interrupted transaction')
            raise
        if not state or state[-1] is not context:
            return
        if not connection.closed_in_transaction and exc_type is None and \
                not connection.needs_rollback:
            state.commit()
        else:
            state.rollback()


class CursorWrapperMixin(object):
    def callproc(self, procname, params=None):
        result = self._no_monkey.callproc(self, procname, params)
        if transaction_states[self.db.alias]:
            transaction_states[self.db.alias].mark_dirty()
        return result

    def execute(self, sql, params=None):
        result = self._no_monkey.execute(self, sql, params)
        if transaction_states[self.db.alias] and is_sql_dirty(sql):
            transaction_states[self.db.alias].mark_dirty()
        return result

    def executemany(self, sql, param_list):
        result = self._no_monkey.executemany(self, sql, param_list)
        if transaction_states[self.db.alias] and is_sql_dirty(sql):
            transaction_states[self.db.alias].mark_dirty()
        return result


CHARS = set('abcdefghijklmnoprqstuvwxyz_')

def is_sql_dirty(sql):
    # This should not happen as using bytes in Python 3 is against db protocol,
    # but some people will pass it anyway
    if six.PY3 and isinstance(sql, six.binary_type):
        sql = sql.decode()
    # NOTE: not using regex here for speed
    sql = sql.lower()
    for action in ('update', 'insert', 'delete'):
        p = sql.find(action)
        if p == -1:
            continue
        start, end = p - 1, p + len(action)
        if (start < 0 or sql[start] not in CHARS) and (end >= len(sql) or sql[end] not in CHARS):
            return True
    else:
        return False


@once
def install_cacheops_transaction_support():
    monkey_mix(Atomic, AtomicMixIn)
    monkey_mix(CursorWrapper, CursorWrapperMixin)
