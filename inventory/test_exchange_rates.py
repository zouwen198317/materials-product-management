from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import skipUnless
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from . import exchange_rates as fx
from .models import Category, Item


def quote_row(code='USD', days_ago=0, rate='0.15', base='CNY'):
    today = datetime.now(ZoneInfo(settings.TIME_ZONE)).date()
    return dict(base=base, quote=code, date=(today - timedelta(days=days_ago)).isoformat(), rate=rate)


class ExchangeCacheTests(SimpleTestCase):
    def test_invalid_unknown_expired_and_wrong_base_rates_are_rejected(self):
        rows = [quote_row(), quote_row(days_ago=1, rate='0.14'), quote_row('JPY', rate='NaN'),
                quote_row('EUR', days_ago=8), quote_row('RUB', rate=-1), quote_row('VND', base='USD'),
                quote_row('GBP', rate='Infinity'), quote_row('XYZ'), quote_row('TWD', rate='4.99')]
        self.assertEqual(fx.parse_rates(rows), {
            'USD': {'date': rows[0]['date'], 'rate': '0.15'},
            'TWD': {'date': rows[-1]['date'], 'rate': '4.99'},
        })

    def test_cache_shared_and_failure_reuses_last_good_rates(self):
        with TemporaryDirectory() as root, self.settings(FACTORY_FX_CACHE_DIR=Path(root)):
            rates = fx.parse_rates([quote_row()])
            with patch.object(fx, 'fetch_rates', return_value=rates) as fetch:
                first = fx.exchange_snapshot()
                self.assertEqual(fx.exchange_snapshot(), first)
                fetch.assert_called_once()
            with patch.object(fx, 'time', return_value=first['attempted'] + fx.REFRESH_SECONDS + 1), \
                    patch.object(fx, 'fetch_rates', side_effect=TimeoutError) as fetch:
                snapshot = fx.exchange_snapshot()
                self.assertTrue(snapshot['stale'])
                self.assertEqual(snapshot['rates'], rates)
                self.assertEqual(fx.exchange_snapshot(), snapshot)
                fetch.assert_called_once()

    def test_empty_failure_is_cached_without_inventing_rates(self):
        with TemporaryDirectory() as root, self.settings(FACTORY_FX_CACHE_DIR=Path(root)), \
                patch.object(fx, 'fetch_rates', side_effect=TimeoutError) as fetch:
            self.assertEqual(fx.exchange_snapshot()['rates'], {})
            self.assertTrue(fx.exchange_snapshot()['stale'])
            fetch.assert_called_once()


@skipUnless(getattr(settings, 'DEPLOY_SITE_ID', '') == 'factory', 'Factory only')
class ExchangeDisplayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.admin = users.create_user(username='fx-admin', role='admin')
        cls.engineer = users.create_user(username='fx-engineer', role='engineer', department='生产部')
        category = Category.objects.create(name='汇率测试分类')
        cls.item = Item.objects.create(code='FX-01', name='汇率测试原料', category=category,
                                       purchase_price=Decimal('42.35'))

    @patch.object(fx, 'exchange_snapshot')
    def test_rate_route_requires_login_and_returns_only_reference_rates(self, snapshot):
        url = reverse('exchange_rates')
        self.assertEqual(self.client.get(url).status_code, 302)
        snapshot.assert_not_called()
        self.client.force_login(self.admin)
        rates = fx.parse_rates([quote_row()])
        snapshot.return_value = {'rates': rates, 'stale': False, 'attempted': 321}
        response = self.client.get(url)
        self.assertEqual(response.json(), {'rates': rates, 'stale': False, 'source': 'Frankfurter v2'})
        self.assertEqual(self.client.post(url).status_code, 405)

    def test_money_metadata_and_labels_obey_existing_permissions(self):
        data_url = reverse('table_data', args=['items'])
        self.client.force_login(self.admin)
        page = self.client.get(reverse('dashboard'))
        self.assertContains(page, 'data-cny="42.35"')
        self.assertContains(page, 'CNY 42.35')
        data = self.client.get(data_url).json()
        columns = {col['key']: col['money'] for col in data['columns']}
        self.assertTrue(columns['purchase_price'])
        self.assertFalse(columns['stock'])
        self.assertContains(self.client.get(data_url, {'format': 'print'}), '金额币种：人民币（CNY）')
        self.client.force_login(self.engineer)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'data-cny=')
        self.assertNotIn('purchase_price', [col['key'] for col in self.client.get(data_url).json()['columns']])
