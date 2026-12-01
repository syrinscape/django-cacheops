import os
import shutil
import tempfile
import time

from django.test import override_settings
from django.test.client import RequestFactory

from cacheops import cached, cached_view
from cacheops.redis import redis_client
from cacheops.simple import FileCache, cache

from .utils import BaseTestCase, make_inc


class SimpleTimeoutTests(BaseTestCase):
    def assert_timeout(self, key, timeout):
        ttl = redis_client.ttl(key)
        if timeout is None:
            self.assertEqual(ttl, -1)
        else:
            self.assertGreater(ttl, 0)
            self.assertLessEqual(ttl, timeout)

    def test_unconfigured_timeout_is_unlimited(self):
        func = make_inc(cached())
        self.assertEqual(func(), 1)
        self.assertEqual(func(), 1)
        self.assert_timeout(func.key(), None)

    @override_settings(CACHEOPS_SIMPLE_DEFAULT_TIMEOUT=60)
    def test_omitted_function_timeout(self):
        for decorator in (cached, cached()):
            func = make_inc(decorator)
            func.invalidate()
            self.assertEqual(func(), 1)
            self.assertEqual(func(), 1)
            self.assert_timeout(func.key(), 60)

    @override_settings(CACHEOPS_SIMPLE_DEFAULT_TIMEOUT=60)
    def test_omitted_view_timeout(self):
        request = RequestFactory().get('/timeout')
        for decorator in (cached_view, cached_view()):
            view = make_inc(decorator)
            view.invalidate(request)
            self.assertEqual(view(request), 1)
            self.assertEqual(view(request), 1)
            self.assert_timeout(view.key(request), 60)

    @override_settings(CACHEOPS_SIMPLE_DEFAULT_TIMEOUT=60)
    def test_explicit_timeouts(self):
        request = RequestFactory().get('/timeout')
        for timeout in (None, 120):
            for decorator, args in ((cached(timeout=timeout), ()),
                                    (cached_view(timeout=timeout), (request,))):
                func = make_inc(decorator)
                func.invalidate(*args)
                self.assertEqual(func(*args), 1)
                self.assert_timeout(func.key(*args), timeout)

    @override_settings(CACHEOPS_SIMPLE_DEFAULT_TIMEOUT=60)
    def test_manual_function_result_uses_decorator_timeout(self):
        for decorator, timeout in ((cached(), 60), (cached(timeout=None), None),
                                   (cached(timeout=120), 120)):
            func = make_inc(decorator)
            func.key().set(42)
            self.assertEqual(func(), 42)
            self.assert_timeout(func.key(), timeout)

    @override_settings(CACHEOPS_SIMPLE_DEFAULT_TIMEOUT=60)
    def test_direct_cache_set_remains_unlimited(self):
        cache.set('simple-timeout-test', 42)
        self.assertEqual(cache.get('simple-timeout-test'), 42)
        self.assert_timeout('simple-timeout-test', None)

    @override_settings(CACHEOPS_SIMPLE_DEFAULT_TIMEOUT=60)
    def test_file_cache_retains_its_timeout(self):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        file_cache = FileCache(directory, timeout=3600)
        for decorator in (file_cache.cached(), file_cache.cached(timeout=None)):
            func = make_inc(decorator)
            before = time.time()
            self.assertEqual(func(), 1)
            filename = file_cache._key_to_filename(func.key())
            self.assertGreater(os.path.getmtime(filename), before + 3500)
            file_cache.delete(filename)
