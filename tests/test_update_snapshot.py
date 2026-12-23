from unittest.mock import patch

from django.contrib.auth.models import Group
from django.test import TransactionTestCase


class UpdateSnapshotTests(TransactionTestCase):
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
