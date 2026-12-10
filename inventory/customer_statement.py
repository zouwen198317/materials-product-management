"""Customer statement using the original workbook's page geometry and styles."""
from calendar import monthrange
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from django.conf import settings
from openpyxl import load_workbook

from .models import CustomerOrder


TEMPLATE = Path(__file__).with_name('document_templates') / 'customer_statement.xlsx'
HEADERS = ('行号', '日期', '送货单号', '订单号', '产品编码', '产品名称', '规格型号', '单位', '数量', '单价', '税率', '金额', '备注')
COLUMNS = ('A', 'F', 'J', 'K', 'P', 'U', 'X', 'AI', 'AL', 'AO', 'AQ', 'AS', 'AX')
CENT = Decimal('0.01')


def month_end(month):
    return date(month.year, month.month, monthrange(month.year, month.month)[1])


def statement_rows(customer, shipments):
    orders = {order.order_no: order for order in CustomerOrder.objects.filter(
        customer=customer, order_no__in={shipment.sales_order_no for shipment in shipments if shipment.sales_order_no}
    ).prefetch_related('lines')}
    rows, missing = [], 0
    for shipment in shipments:
        order = orders.get(shipment.sales_order_no)
        by_product = {}
        if order:
            for line in order.lines.all():
                by_product.setdefault(line.product_id, set()).add((line.customer_item_code, line.customer_item_spec))
        lines = list(shipment.lines.all())
        complete = bool(lines) and all(line.unit_price is not None for line in lines)
        missing += not complete
        reference = (shipment.outbound_date, shipment.delivery_no or shipment.order_no,
                     (order.customer_po_no if order else '') or shipment.sales_order_no)
        amounts = []
        for line in lines:
            item = line.item
            variants = by_product.get(item.pk, ())
            code, spec = next(iter(variants)) if len(variants) == 1 else ('', '')
            amount = (line.quantity * line.unit_price).quantize(CENT) if complete else None
            remarks = '；'.join(filter(None, ('送样' if shipment.is_sample else '',
                                            '缺价，整单不计入合计' if not complete else '', line.remark)))
            rows.append((*reference, code or item.code, item.name, spec or item.material_specification,
                         item.unit, line.quantity, line.unit_price, None, amount, remarks))
            amounts.append(amount)
        if not lines:
            rows.append((*reference, '', '', '', '', None, None, None, None, '无明细，不计入合计'))
        if complete:
            net = (sum(line.quantity * line.unit_price for line in lines) - shipment.discount).quantize(CENT)
            if net != sum(amounts) or shipment.discount:
                rows.append((*reference, '', '单据优惠' if shipment.discount else '金额舍入调整', '', '',
                             None, None, None, net - sum(amounts), ''))
    return [(index, *row) for index, row in enumerate(rows, 1)], missing


def uppercase(amount):
    digits = '零壹贰叁肆伍陆柒捌玖'
    cents = int(abs(amount) * 100)
    yuan, fraction = divmod(cents, 100)

    def group(n):
        chars, zero = '', False
        for power, unit in ((3, '仟'), (2, '佰'), (1, '拾'), (0, '')):
            digit = (n // (10 ** power)) % 10
            if digit:
                chars += ('零' if zero else '') + digits[digit] + unit
                zero = False
            elif chars:
                zero = True
        return chars

    parts = []
    scale = ('', '万', '亿', '兆', '京')
    while yuan:
        yuan, low = divmod(yuan, 10000)
        parts.append(low)
    text, zero = '', False
    for index in reversed(range(len(parts))):
        value = parts[index]
        if not value:
            zero = bool(text)
        else:
            if text and (zero or value < 1000):
                text += '零'
            text += group(value) + scale[index]
            zero = False
    jiao, fen = divmod(fraction, 10)
    integer = ('负' if amount < 0 else '') + (text or '零') + '元'
    if not fraction:
        return integer + '整'
    return integer + (digits[jiao] + '角' if jiao else ('零' if text else '')) + (digits[fen] + '分' if fen else '')


def statement_workbook(customer, month, rows):
    workbook = load_workbook(TEMPLATE)
    original = workbook.active
    pages = [rows[i:i + 26] for i in range(0, len(rows), 26)] or [[]]
    sheets = [original] + [workbook.copy_worksheet(original) for _ in pages[1:]]

    def set_cell(sheet, cell, value):
        target = sheet[cell]
        target.value = value
        if isinstance(value, str):
            target.data_type = 's'
        if isinstance(value, date):
            target.number_format = 'yyyy-mm-dd'

    for index, (sheet, data) in enumerate(zip(sheets, pages), 1):
        sheet.title = f'对账单 {index}'
        sheet.print_area = 'A1:AY46'
        sheet.sheet_properties.pageSetUpPr.fitToPage = True
        sheet.page_setup.fitToWidth = sheet.page_setup.fitToHeight = 1
        sheet.print_options.horizontalCentered = True
        company = settings.COMPANY_NAME
        total = sum((row[11] for row in data if row[11] is not None), Decimal('0.00'))
        quantity = sum((row[8] for row in data if row[8] is not None), Decimal('0'))
        for cell, value in {
            'L2': company, 'R4': f'{month.year}年{month.month}月份对账单',
            'S5': f'对账日期:{month.isoformat()}至{month_end(month).isoformat()}',
            'G6': customer.name, 'AC6': company, 'H8': customer.address or customer.delivery_address,
            'AD8': settings.COMPANY_ADDRESS,
            'H9': customer.contact_person, 'AD9': getattr(settings, 'CUSTOMER_STATEMENT_CONTACT', ''),
            'H10': customer.phone or customer.mobile,
            'AD10': settings.COMPANY_PHONE,
            'I44': customer.name, 'AK44': company,
            'AJ38': '本页合计:' if len(pages) > 1 else '合计:', 'AL38': quantity,
            'AR38': '小计:' if len(pages) > 1 else '总计:', 'AS38': total, 'T38': uppercase(total),
            'V46': f'第 {index} 页/共 {len(pages)} 页',
        }.items():
            set_cell(sheet, cell, value)
        if len(pages) > 1 and index == len(pages):
            grand_total = sum((row[11] for row in rows if row[11] is not None), Decimal('0.00'))
            sheet.merge_cells('N39:AX39')
            sheet['N39']._style = sheet['N38']._style
            set_cell(sheet, 'N39', f'全月合计（人民币）：{grand_total:,.2f}　{uppercase(grand_total)}')
        for row_number, row in enumerate(data, 12):
            for column, value in zip(COLUMNS, row):
                set_cell(sheet, f'{column}{row_number}', value)
            sheet[f'AS{row_number}'].number_format = '#,##0.00'
        sheet['AS38'].number_format = '#,##0.00'
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output
