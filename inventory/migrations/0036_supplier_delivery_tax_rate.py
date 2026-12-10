from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('inventory', '0035_supplier_delivery_data')]

    operations = [
        migrations.AddField(
            model_name='supplierdeliverydata',
            name='tax_rate',
            field=models.DecimalField('税率（%）', blank=True, null=True, max_digits=5, decimal_places=2,
                                      validators=[MinValueValidator(Decimal('0')), MaxValueValidator(Decimal('100'))]),
        ),
    ]
