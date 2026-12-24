from django.db import connection, IntegrityError, ProgrammingError
from django.db.transaction import atomic
from django.test import TransactionTestCase
from mock import patch

from cacheops.transaction import queue_when_in_transaction, transaction_states

from .tests_transactions import get_category, IntentionalRollback
from .utils import run_in_thread


class InterruptedExit(Exception):
    pass


class InterruptedTransactionTests(TransactionTestCase):
    fixtures = ['basic']

    def setUp(self):
        self.addCleanup(self.clear_failed_test_state)
        get_category()

    def clear_failed_test_state(self):
        # Keep a failed regression probe from contaminating the following tests.
        if transaction_states['default']:
            transaction_states['default'][:] = []
            connection.close()

    def interrupt_after(self, method, error):
        original = getattr(connection, method)

        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise error

        return patch.object(connection, method, side_effect=interrupted)

    def change_title(self, title):
        category = get_category()
        category.title = title
        category.save()

    def assert_cached_title(self, title):
        self.assertFalse(transaction_states['default'])
        self.assertEqual(get_category().title, title)
        with self.assertNumQueries(0):
            self.assertEqual(get_category().title, title)
            self.assertEqual(get_category().title, title)

    def assert_retry(self):
        with atomic():
            self.change_title('Retried')
        self.assert_cached_title('Retried')

    def test_interrupted_commit_invalidates_and_discards_old_hooks(self):
        callbacks = []
        error = InterruptedExit('after commit')

        @queue_when_in_transaction
        def notify(using):
            callbacks.append('cacheops')

        with self.assertRaises(InterruptedExit) as raised:
            with self.interrupt_after('_commit', error):
                with atomic():
                    self.change_title('Committed')
                    notify('default')
                    if hasattr(connection, 'on_commit'):
                        connection.on_commit(lambda: callbacks.append('django'))
        self.assertIs(raised.exception, error)
        self.assertEqual(callbacks, [])
        if hasattr(connection, 'run_on_commit'):
            self.assertEqual(connection.run_on_commit, [])
        self.assert_cached_title('Committed')
        self.assert_retry()
        self.assertEqual(callbacks, [])

    def test_interrupted_commit_before_database_write_rolls_back_and_allows_retry(self):
        error = InterruptedExit('before commit')
        # PostgreSQL can reject Django's attempt to restore autocommit before
        # Cacheops regains control. Either exception must leave the worker usable.
        with self.assertRaises((InterruptedExit, ProgrammingError)):
            with patch.object(connection, '_commit', side_effect=error):
                with atomic():
                    self.change_title('Not committed')
        self.assert_cached_title('Django')
        self.assert_retry()

    def test_database_error_after_commit_does_not_leave_stale_cache(self):
        error = IntegrityError('commit acknowledgement lost')
        with self.assertRaises(IntegrityError) as raised:
            with self.interrupt_after('_commit', error):
                with atomic():
                    self.change_title('Committed')
        self.assertIs(raised.exception, error)
        self.assert_cached_title('Committed')
        self.assert_retry()

    def test_keyboard_interrupt_after_commit_cleans_up(self):
        with self.assertRaises(KeyboardInterrupt):
            with self.interrupt_after('_commit', KeyboardInterrupt()):
                with atomic():
                    self.change_title('Committed')
        self.assert_cached_title('Committed')
        self.assert_retry()

    def test_interrupted_rollback_keeps_database_and_cache_unchanged(self):
        with self.assertRaises(InterruptedExit):
            with self.interrupt_after('_rollback', InterruptedExit()):
                with atomic():
                    self.change_title('Rolled back')
                    raise IntentionalRollback()
        self.assert_cached_title('Django')
        self.assert_retry()

    def test_interrupted_savepoint_release_defers_invalidation_until_outer_commit(self):
        with atomic():
            outer = transaction_states['default'][-1]
            with self.assertRaises(InterruptedExit):
                with self.interrupt_after('savepoint_commit', InterruptedExit()):
                    with atomic():
                        self.change_title('Inner committed')
            self.assertIs(transaction_states['default'][-1], outer)
            self.assertTrue(transaction_states.is_dirty(['default']))
            # A concurrent reader can still warm the old committed value.
            self.assertEqual(run_in_thread(get_category).title, 'Django')
        self.assert_cached_title('Inner committed')

    def test_interrupted_savepoint_release_preserves_outer_rollback(self):
        with self.assertRaises(IntentionalRollback):
            with atomic():
                with self.assertRaises(InterruptedExit):
                    with self.interrupt_after('savepoint_commit', InterruptedExit()):
                        with atomic():
                            self.change_title('Rolled back')
                raise IntentionalRollback()
        self.assert_cached_title('Django')
        self.assert_retry()

    def test_interrupted_savepoint_rollback_preserves_later_outer_write(self):
        with atomic():
            with self.assertRaises(InterruptedExit):
                with self.interrupt_after('savepoint_rollback', InterruptedExit()):
                    with atomic():
                        self.change_title('Rolled back')
                        raise IntentionalRollback()
            self.assertEqual(get_category().title, 'Django')
            self.change_title('Outer committed')
        self.assert_cached_title('Outer committed')

    def test_callback_failure_after_commit_does_not_repeat_callbacks_or_close_connection(self):
        calls = []
        error = InterruptedExit('callback failed')

        @queue_when_in_transaction
        def notify(using):
            calls.append('called')
            raise error

        original_connection = connection.connection
        with self.assertRaises(InterruptedExit) as raised:
            with atomic():
                self.change_title('Committed')
                notify('default')
        self.assertIs(raised.exception, error)
        self.assertIs(connection.connection, original_connection)
        self.assert_cached_title('Committed')
        self.assert_retry()
        self.assertEqual(calls, ['called'])

    def test_recovery_callback_failure_preserves_original_error_and_later_invalidations(self):
        calls = []
        error = InterruptedExit('commit interrupted')

        @queue_when_in_transaction(run_on_error=True)
        def fail(using):
            raise ValueError('recovery failed')

        @queue_when_in_transaction(run_on_error=True)
        def later(using):
            calls.append('later')

        with self.assertRaises(InterruptedExit) as raised:
            with self.interrupt_after('_commit', error):
                with atomic():
                    fail('default')
                    self.change_title('Committed')
                    later('default')
        self.assertIs(raised.exception, error)
        self.assertEqual(calls, ['later'])
        self.assert_cached_title('Committed')
        self.assert_retry()
