# -*- coding: utf-8 -*-
import unittest

from mock import patch

from django.db import connection, IntegrityError, OperationalError
from django.db.transaction import atomic
from django.test import TransactionTestCase

from cacheops.transaction import queue_when_in_transaction, transaction_states

from .models import Category, Post
from .utils import run_in_thread


def get_category():
    return Category.objects.cache().get(pk=1)


class IntentionalRollback(Exception):
    pass


class TransactionSupportTests(TransactionTestCase):
    databases = ('default', 'slave')
    fixtures = ['basic']

    def test_atomic(self):
        with atomic():
            obj = get_category()
            obj.title = 'Changed'
            obj.save()
            self.assertEqual('Changed', get_category().title)
            self.assertEqual('Django', run_in_thread(get_category).title)
        self.assertEqual('Changed', run_in_thread(get_category).title)
        self.assertEqual('Changed', get_category().title)

    def test_nested(self):
        with atomic():
            with atomic():
                obj = get_category()
                obj.title = 'Changed'
                obj.save()
                self.assertEqual('Changed', get_category().title)
                self.assertEqual('Django', run_in_thread(get_category).title)
            self.assertEqual('Changed', get_category().title)
            self.assertEqual('Django', run_in_thread(get_category).title)
        self.assertEqual('Changed', run_in_thread(get_category).title)
        self.assertEqual('Changed', get_category().title)

    def test_rollback(self):
        try:
            with atomic():
                obj = get_category()
                obj.title = 'Changed'
                obj.save()
                self.assertEqual('Changed', get_category().title)
                self.assertEqual('Django', run_in_thread(get_category).title)
                raise IntentionalRollback()
        except IntentionalRollback:
            pass
        self.assertEqual('Django', get_category().title)
        self.assertEqual('Django', run_in_thread(get_category).title)

    def test_nested_rollback(self):
        with atomic():
            try:
                with atomic():
                    obj = get_category()
                    obj.title = 'Changed'
                    obj.save()
                    self.assertEqual('Changed', get_category().title)
                    self.assertEqual('Django', run_in_thread(get_category).title)
                    raise IntentionalRollback()
            except IntentionalRollback:
                pass
            self.assertEqual('Django', get_category().title)
            self.assertEqual('Django', run_in_thread(get_category).title)
        self.assertEqual('Django', get_category().title)
        self.assertEqual('Django', run_in_thread(get_category).title)

    def test_smart_transactions(self):
        with atomic():
            get_category()
            with self.assertNumQueries(0):
                get_category()
            with atomic():
                with self.assertNumQueries(0):
                    get_category()

            obj = get_category()
            obj.title += ' changed'
            obj.save()

            get_category()
            with self.assertNumQueries(1):
                get_category()

    def test_rollback_during_integrity_error(self):
        # store category in cache
        get_category()

        # Make current DB be "dirty" by write
        with self.assertRaises(IntegrityError):
            with atomic():
                Post.objects.create(category_id=-1, title='')

        # however, this write should be rolled back and current DB should
        # not be "dirty"

        with self.assertNumQueries(0):
            get_category()

    @unittest.skipIf(not hasattr(connection, 'on_commit'),
                     'No on commit hooks support (Django < 1.9)')
    def test_call_cacheops_cbs_before_on_commit_cbs(self):
        calls = []

        with atomic():
            def django_commit_handler():
                calls.append('django')
            connection.on_commit(django_commit_handler)

            @queue_when_in_transaction
            def cacheops_commit_handler(using):
                calls.append('cacheops')
            cacheops_commit_handler('default')

        self.assertEqual(calls, ['cacheops', 'django'])

    def test_callback_database_error_preserves_committed_state(self):
        error = IntegrityError('Commit callback failed')

        @queue_when_in_transaction
        def fail(using):
            raise error

        with self.assertRaises(IntegrityError) as raised:
            with atomic():
                obj = get_category()
                obj.title = 'Committed'
                obj.save()
                fail('default')

        self.assertIs(raised.exception, error)
        self.assertFalse(transaction_states['default'])
        self.assertEqual(get_category().title, 'Committed')
        with self.assertNumQueries(0):
            self.assertEqual(get_category().title, 'Committed')

    def test_multidb(self):
        try:
            with atomic('slave'):
                with atomic():
                    obj = get_category()
                    obj.title = 'Changed'
                    obj.save()
                raise IntentionalRollback()
        except IntentionalRollback:
            pass
        self.assertEqual('Changed', get_category().title)

    def test_failed_outer_entry_does_not_poison_retry(self):
        get_category()
        error = OperationalError('Could not start transaction')
        with patch.object(connection, 'set_autocommit', side_effect=error):
            with self.assertRaises(OperationalError) as raised:
                with atomic():
                    self.fail('Body must not run after failed entry')
        self.assertIs(raised.exception, error)
        self.assertFalse(transaction_states['default'])
        with self.assertNumQueries(0):
            self.assertEqual(get_category().title, 'Django')
        with atomic():
            obj = get_category()
            obj.title = 'Retried'
            obj.save()
        self.assertEqual(get_category().title, 'Retried')
        with self.assertNumQueries(0):
            self.assertEqual(get_category().title, 'Retried')

    def test_failed_savepoint_entry_preserves_outer_commit(self):
        with atomic():
            obj = get_category()
            obj.title = 'Outer change'
            obj.save()
            frame = transaction_states['default'][-1]
            with patch.object(connection, 'savepoint', side_effect=OperationalError()):
                with self.assertRaises(OperationalError):
                    with atomic():
                        self.fail('Body must not run after failed savepoint')
            self.assertIs(transaction_states['default'][-1], frame)
            self.assertTrue(transaction_states.is_dirty(['default']))
        self.assertEqual(get_category().title, 'Outer change')
        with self.assertNumQueries(0):
            self.assertEqual(get_category().title, 'Outer change')

    def test_failed_savepoint_entry_preserves_outer_rollback(self):
        get_category()
        with self.assertRaises(IntentionalRollback):
            with atomic():
                obj = get_category()
                obj.title = 'Rolled back'
                obj.save()
                with patch.object(connection, 'savepoint', side_effect=OperationalError()):
                    with self.assertRaises(OperationalError):
                        with atomic():
                            pass
                raise IntentionalRollback()
        self.assertFalse(transaction_states['default'])
        with self.assertNumQueries(0):
            self.assertEqual(get_category().title, 'Django')
