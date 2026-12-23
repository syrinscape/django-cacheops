from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth.models import Group
from django.db import connection, connections, models
from django.db.models.functions import Upper
from django.test import SimpleTestCase, TransactionTestCase, skipUnlessDBFeature
from django.test.utils import isolate_apps


class UpdateSnapshotTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_update_only_rows_locked_by_the_initial_query(self):
        first = Group.objects.create(name="ready")
        late = Group.objects.create(name="pending")

        def make_ready():
            try:
                Group.objects.filter(pk=late.pk).invalidated_update(name="ready-late")
                Group.objects.cache().get(pk=late.pk)
            finally:
                connections.close_all()

        def after_lock(execute, sql, params, many, context):
            result = execute(sql, params, many, context)
            if "FOR UPDATE" in sql:
                with ThreadPoolExecutor(1) as pool:
                    pool.submit(make_ready).result(timeout=10)
            return result

        with connection.execute_wrapper(after_lock):
            rows = Group.objects.filter(name__startswith="ready").invalidated_update(
                name=Upper("name")
            )

        self.assertEqual(rows, 1)
        self.assertEqual(Group.objects.get(pk=first.pk).name, "READY")
        self.assertEqual(Group.objects.nocache().get(pk=late.pk).name, "ready-late")
        self.assertEqual(Group.objects.cache().get(pk=late.pk).name, "ready-late")

    def test_invalidate_deferred_old_value(self):
        group = Group.objects.create(name="original")
        original = Group.objects.filter(name="original")

        self.assertEqual(list(original.cache()), [group])
        Group.objects.only("pk").filter(pk=group.pk).invalidated_update(name="changed")
        self.assertEqual(list(original.all().cache()), [])

    @isolate_apps()
    def test_update_without_objects_manager(self):
        class NamedGroup(models.Model):
            id = models.AutoField(primary_key=True)
            name = models.CharField(max_length=150)
            groups = models.Manager()

            class Meta:
                app_label = "auth"
                managed = False
                db_table = Group._meta.db_table

        group = Group.objects.create(name="original")
        NamedGroup.groups.filter(pk=group.pk).invalidated_update(name="renamed")
        group.refresh_from_db()
        self.assertEqual(group.name, "renamed")

    @isolate_apps()
    def test_invalidate_new_value_hidden_by_default_manager(self):
        class VisibleGroups(models.Manager):
            def get_queryset(self):
                return super().get_queryset().exclude(name="hidden")

        class VisibleGroup(Group):
            objects = VisibleGroups()

            class Meta:
                app_label = "auth"
                proxy = True

        group = Group.objects.create(name="visible")
        self.assertEqual(list(Group.objects.cache().filter(name="hidden")), [])
        VisibleGroup.objects.filter(pk=group.pk).invalidated_update(name="hidden")
        self.assertEqual(list(Group.objects.cache().filter(name="hidden")), [group])

    def test_invalidate_updated_values_even_if_another_write_follows(self):
        group = Group.objects.create(name="before")
        queryset = Group.objects.filter(pk=group.pk)
        seen = []

        def record(instance, using):
            seen.append(instance.name)
            if len(seen) == 1:
                queryset.update(name="later")

        with patch("cacheops.query.invalidate_obj", side_effect=record):
            self.assertEqual(queryset.invalidated_update(name="after"), 1)

        self.assertEqual(seen, ["before", "after"])


class InheritanceTests(SimpleTestCase):
    def test_grandchild_invalidates_all_ancestors(self):
        from cacheops.invalidation import _get_invalidation_models

        with isolate_apps():
            class Parent(models.Model):
                class Meta:
                    app_label = "tests"

            class Child(Parent):
                class Meta:
                    app_label = "tests"

            class Grandchild(Child):
                class Meta:
                    app_label = "tests"

            self.assertCountEqual(
                _get_invalidation_models(Grandchild), [Grandchild, Child, Parent]
            )
