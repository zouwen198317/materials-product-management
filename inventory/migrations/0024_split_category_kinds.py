from django.db import migrations, models


def split_categories(apps, schema_editor):
    db = schema_editor.connection.alias
    categories = apps.get_model('inventory', 'Category').objects.using(db)
    items = apps.get_model('inventory', 'Item').objects.using(db)
    tree = {c.pk: c for c in categories.all()}

    def ancestors(ids):
        seen = set()
        for pk in ids:
            while pk is not None and pk not in seen:
                seen.add(pk)
                pk = tree[pk].parent_id
        return seen

    used_by_products = set(items.filter(kind='finished').values_list('category_id', flat=True))
    product_tree = ancestors(used_by_products)
    material_tree = ancestors(set(tree).difference(product_tree) | set(
        items.exclude(kind='finished').values_list('category_id', flat=True)))

    product_ids = {}
    for pk in sorted(product_tree):
        category = tree[pk]
        if pk in material_tree:
            product_ids[pk] = categories.create(kind='finished', name=category.name,
                sort_order=category.sort_order, note=category.note).pk
        else:
            categories.filter(pk=pk).update(kind='finished')
            product_ids[pk] = pk
    for pk, product_pk in product_ids.items():
        categories.filter(pk=product_pk).update(parent_id=product_ids.get(tree[pk].parent_id))
        if pk in used_by_products and product_pk != pk:
            items.filter(kind='finished', category_id=pk).update(category_id=product_pk)


class Migration(migrations.Migration):
    dependencies = [('inventory', '0023_product_completion')]

    operations = [
        migrations.AddField(model_name='category', name='kind', field=models.CharField(
            choices=[('purchased', '采购件'), ('finished', '成品')], default='purchased',
            max_length=16, verbose_name='分类归属')),
        migrations.AlterField(model_name='category', name='name', field=models.CharField(max_length=64, verbose_name='分类名称')),
        migrations.AlterModelOptions(name='category', options={'ordering': ['sort_order', 'name'],
            'verbose_name': '原料及产品分类', 'verbose_name_plural': '原料及产品分类'}),
        migrations.AddConstraint(model_name='category', constraint=models.UniqueConstraint(
            fields=('kind', 'name'), name='inventory_category_kind_name_unique')),
        migrations.AddConstraint(model_name='category', constraint=models.CheckConstraint(
            check=models.Q(kind__in=['purchased', 'finished']), name='inventory_category_valid_kind')),
        migrations.RunPython(split_categories),
    ]
