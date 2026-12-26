"""Django multi-table inheritance: a child of a concrete model has its own table,
linked to the parent's, and does not repeat the parent's columns."""
import importlib.util
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('erd', ROOT / 'erd.py')
erd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(erd)


class Inheritance(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'app').mkdir()
            (Path(tmp) / 'app' / 'models.py').write_text("""
from django.db import models
class Stamped(models.Model):
    created = models.DateTimeField()
    class Meta:
        abstract = True
class Place(Stamped):
    name = models.CharField(max_length=9)
class PlaceProxy(Place):
    class Meta:
        proxy = True
class Shop(models.Model):
    code = models.CharField(max_length=9)
class Cafe(PlaceProxy):
    beans = models.CharField(max_length=9)
class Both(Place, Shop):
    extra = models.IntegerField()
class Own(Place):
    base = models.OneToOneField(Place, on_delete=models.CASCADE, parent_link=True)
class Keyed(Place):
    slug = models.SlugField(primary_key=True)
class Profile(models.Model):
    shop = models.OneToOneField(Shop, on_delete=models.CASCADE, primary_key=True)
""")
            cls.tables = erd.parse_django(Path(tmp))

    def check(self, table, pk, columns, links):
        t = self.tables[table]
        self.assertEqual((t['primary_key'], [c['name'] for c in t['columns']],
                          [(a['type'], a['foreign_key'], a['target']) for a in t['associations']]),
                         (pk, columns, [('has_one', *x) for x in links]))
        self.assertEqual([c['name'] for c in t['columns'] if c['primary']], [pk])

    def test_abstract_parent_is_copied(self):
        self.check('app_place', 'id', ['id', 'created', 'name'], [])

    def test_child_links_to_the_parent_table(self):
        self.check('app_cafe', 'place_ptr_id', ['place_ptr_id', 'beans'], [('place_ptr_id', 'app_place')])

    def test_two_parents(self):
        self.check('app_both', 'place_ptr_id', ['place_ptr_id', 'shop_ptr_id', 'extra'],
                   [('place_ptr_id', 'app_place'), ('shop_ptr_id', 'app_shop')])

    def test_declared_link_or_key(self):
        self.check('app_own', 'base_id', ['base_id'], [('base_id', 'app_place')])
        self.check('app_keyed', 'slug', ['place_ptr_id', 'slug'], [('place_ptr_id', 'app_place')])

    def test_one_to_one_as_primary_key(self):
        self.check('app_profile', 'shop_id', ['shop_id'], [('shop_id', 'app_shop')])


if __name__ == '__main__':
    unittest.main()
