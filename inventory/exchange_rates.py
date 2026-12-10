"""Indicative exchange rates; never used to post transactions."""
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
import fcntl
import json
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import time
from urllib.parse import urlencode
from urllib.request import urlopen
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET

CURRENCIES = {
    'CNY': '人民币', 'USD': '美元', 'EUR': '欧元', 'TWD': '新台币', 'JPY': '日元',
    'KRW': '韩元', 'RUB': '俄罗斯卢布', 'INR': '印度卢比', 'VND': '越南盾',
    'HKD': '港币', 'GBP': '英镑', 'SGD': '新加坡元', 'AUD': '澳元', 'CAD': '加元',
}
URL = 'https://api.frankfurter.dev/v2/rates?' + urlencode({
    'base': 'CNY', 'quotes': ','.join(code for code in CURRENCIES if code != 'CNY'),
})
REFRESH_SECONDS = 15 * 60
MAX_RESPONSE = 64 * 1024
logger = logging.getLogger(__name__)


def parse_rates(rows):
    if not isinstance(rows, list):
        raise ValueError('Unexpected exchange-rate response')
    today = datetime.now(ZoneInfo(settings.TIME_ZONE)).date()
    rates = {}
    for row in rows:
        if not isinstance(row, dict) or row.get('base') != 'CNY':
            continue
        code = row.get('quote')
        if not isinstance(code, str) or code == 'CNY' or code not in CURRENCIES:
            continue
        try:
            rate = Decimal(str(row['rate']))
            as_of = date.fromisoformat(row['date'])
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if (not rate.is_finite() or not Decimal('0.00000001') <= rate <= Decimal('100000000')
                or not today - timedelta(days=7) <= as_of <= today + timedelta(days=1)):
            continue
        if code not in rates or as_of.isoformat() >= rates[code]['date']:
            rates[code] = {'date': as_of.isoformat(), 'rate': str(rate)}
    return rates


def fetch_rates():
    with urlopen(URL, timeout=4) as response:
        payload = response.read(MAX_RESPONSE + 1)
    if len(payload) > MAX_RESPONSE:
        raise ValueError('Exchange-rate response too large')
    rates = parse_rates(json.loads(payload, parse_float=Decimal))
    if not rates:
        raise ValueError('No usable CNY exchange rate')
    return rates


def read_cache(path):
    try:
        cached = json.loads(path.read_text(encoding='utf-8'))
        attempted = float(cached['attempted'])
        if not 0 <= time() - attempted <= 14 * 86400:
            return {}
        rates = parse_rates([dict(value, base='CNY', quote=code)
                             for code, value in cached['rates'].items()])
        return {'rates': rates, 'attempted': attempted, 'stale': cached['stale']}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def exchange_snapshot():
    root = Path(getattr(settings, 'FACTORY_FX_CACHE_DIR', settings.BASE_DIR / 'logs' / 'fx-cache'))
    path = root / 'rates.json'
    current = read_cache(path)
    if time() - current.get('attempted', 0) < REFRESH_SECONDS:
        return current
    try:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (root / 'refresh.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return {**read_cache(path), 'stale': True}
            current = read_cache(path)
            if time() - current.get('attempted', 0) < REFRESH_SECONDS:
                return current
            try:
                current = {'rates': fetch_rates(), 'stale': False}
            except (OSError, ValueError) as exc:
                logger.warning('Unable to refresh exchange rates: %s', exc)
                current['stale'] = True
            current.setdefault('rates', {})
            current['attempted'] = time()
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=root, delete=False) as tmp:
                temporary = Path(tmp.name)
                try:
                    json.dump(current, tmp)
                    tmp.flush()
                    temporary.replace(path)
                finally:
                    temporary.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning('Unable to access exchange-rate cache: %s', exc)
        current['stale'] = True
    return current


@login_required
@require_GET
@never_cache
def rates_json(request):
    snapshot = exchange_snapshot()
    return JsonResponse({'rates': snapshot.get('rates', {}), 'stale': snapshot.get('stale', True),
                         'source': 'Frankfurter v2'})
