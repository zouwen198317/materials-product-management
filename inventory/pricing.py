from decimal import Decimal

from django.db.models import (DecimalField, ExpressionWrapper, F, OuterRef,
                              Subquery, Sum)

from .models import InboundLine, ItemPriceHistory


def item_purchase_price_map(item_ids=None):
    """Return purchase-price metrics and whether a new inbound is anomalous."""
    lines = InboundLine.objects.filter(unit_price__isnull=False)
    if item_ids is not None:
        lines = lines.filter(item_id__in=item_ids)

    amount_expr = ExpressionWrapper(
        F('quantity') * F('unit_price'),
        output_field=DecimalField(max_digits=20, decimal_places=2),
    )
    totals = {
        row['item_id']: row
        for row in lines.values('item_id').annotate(
            priced_quantity=Sum('quantity'),
            priced_amount=Sum(amount_expr),
        )
    }
    inbound_quantities = dict(
        InboundLine.objects.filter(item_id__in=totals.keys())
        .values('item_id').annotate(quantity=Sum('quantity'))
        .values_list('item_id', 'quantity')
    ) if totals else {}
    latest = (lines.filter(item_id=OuterRef('item_id'))
              .order_by('-order__inbound_date', '-id'))
    latest_rows = (lines.values('item_id').distinct()
                   .annotate(latest_price=Subquery(latest.values('unit_price')[:1]),
                             latest_date=Subquery(latest.values('order__inbound_date')[:1]))
                   .values('item_id', 'latest_price', 'latest_date'))

    prices = {}
    for row in latest_rows:
        totals_row = totals[row['item_id']]
        quantity = totals_row['priced_quantity'] or 0
        average = (totals_row['priced_amount'] / quantity).quantize(Decimal('0.01')) if quantity else None
        prices[row['item_id']] = {
            'latest_price': row['latest_price'],
            'latest_date': row['latest_date'],
            'average_price': average,
            'priced_quantity': quantity,
            'priced_amount': totals_row['priced_amount'] or Decimal('0.00'),
            'unpriced_quantity': max(
                0, (inbound_quantities.get(row['item_id']) or 0) - quantity),
        }

    # A manual adjustment confirms the current price and clears an old alert.
    # A later inbound event re-enables the comparison against the prior inbound.
    latest_events = {}
    events = ItemPriceHistory.objects.filter(
        item_id__in=prices, active=True,
    ).order_by('item_id', '-id').values_list('item_id', 'source')
    for item_id, source in events:
        latest_events.setdefault(item_id, source)

    recent_inbounds = {}
    for item_id, unit_price in (
            lines.order_by('item_id', '-order__inbound_date', '-id')
            .values_list('item_id', 'unit_price')):
        recent_inbounds.setdefault(item_id, []).append(unit_price)

    _, threshold = pricing_policy()
    for item_id, price_row in prices.items():
        recent = recent_inbounds.get(item_id, [])
        current_price = recent[0] if recent else None
        previous_price = recent[1] if len(recent) > 1 else None
        manually_confirmed = (
            latest_events.get(item_id) == ItemPriceHistory.Source.MANUAL
        )
        if manually_confirmed:
            manual = ItemPriceHistory.objects.filter(
                item_id=item_id, active=True,
                source=ItemPriceHistory.Source.MANUAL,
            ).order_by('-id').first()
            current_price = manual.unit_price if manual else current_price
        price_row['price_warning'] = bool(
            not manually_confirmed
            and current_price is not None and previous_price is not None
            and max(current_price, previous_price) > 0
            and abs(current_price - previous_price) / max(current_price, previous_price) >= threshold
        )

    return prices


def inventory_value(stock, average_price):
    if average_price is None:
        return None
    return (Decimal(stock) * average_price).quantize(Decimal('0.01'))


def pricing_policy():
    from .models import TablePreference
    policy = TablePreference.objects.order_by('pk').first()
    return (policy.cost_policy, policy.warning_percent / Decimal('100')) if policy else ('inventory_first', Decimal('0.30'))


def estimated_unit_cost(item, as_of_date=None):
    """An estimate with a dated source; caller snapshots it onto a posted line."""
    from .models import weighted_purchase_price
    policy, _ = pricing_policy()
    stock_price = weighted_purchase_price(item.pk, as_of_date)
    reference = item.purchase_price
    if item.purchase_price_date and as_of_date and item.purchase_price_date > as_of_date:
        reference = None
    return choose_estimated_cost(stock_price, reference, policy)


def choose_estimated_cost(stock_price, reference, policy):
    candidates = [(stock_price,'有效入库加权库存计价'), (reference,'物料档案参考价')]
    if policy == 'reference_first':candidates.reverse()
    for price,source in candidates:
        if price is not None:return price,source
    return None,'无有效价格'
