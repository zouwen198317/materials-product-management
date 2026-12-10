from copy import deepcopy
from datetime import date
from decimal import Decimal
from io import BytesIO
import os
from pathlib import Path
import re
from signal import SIGKILL
from subprocess import DEVNULL, Popen, TimeoutExpired
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile

from django.conf import settings
from django.http import FileResponse
from django.utils.cache import add_never_cache_headers


TEMPLATE = Path(__file__).with_name('assets') / 'purchase_contract.xlsx'
SHEET = 'xl/worksheets/sheet1.xml'
WORKBOOK = 'xl/workbook.xml'
WORKBOOK_RELS = 'xl/_rels/workbook.xml.rels'
STYLES = 'xl/styles.xml'
TYPES = '[Content_Types].xml'
M = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
R = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
P = '{http://schemas.openxmlformats.org/package/2006/relationships}'
C = '{http://schemas.openxmlformats.org/package/2006/content-types}'
ET.register_namespace('', M[1:-1])
ET.register_namespace('r', R[1:-1])
ROWS_PER_PAGE = 7
XML_CONTROL = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]')
PRINT_FONT_CONFIG = '''<?xml version="1.0"?>
<!DOCTYPE fontconfig SYSTEM "urn:fontconfig:fonts.dtd">
<fontconfig>
  <include>/etc/fonts/fonts.conf</include>
  <alias binding="strong"><family>SimSun</family><prefer><family>Noto Serif CJK SC</family></prefer></alias>
  <alias binding="strong"><family>宋体</family><prefer><family>Noto Serif CJK SC</family></prefer></alias>
  <alias binding="strong"><family>Times New Roman</family><prefer><family>Liberation Serif</family></prefer></alias>
</fontconfig>
'''


class ContractPrintError(Exception):
    pass


def xml(node):
    return ET.tostring(node, encoding='utf-8', xml_declaration=True)


def cells(sheet):
    return {cell.get('r'): cell for cell in sheet.iter(M + 'c')}


def write(cell, value=None):
    for child in list(cell):
        cell.remove(child)
    cell.attrib.pop('t', None)
    if value is None or value == '':
        return
    if isinstance(value, (int, Decimal)):
        ET.SubElement(cell, M + 'v').text = str(value)
    else:
        cell.set('t', 'inlineStr')
        element = ET.SubElement(ET.SubElement(cell, M + 'is'), M + 't', {
            '{http://www.w3.org/XML/1998/namespace}space': 'preserve',
        })
        element.text = ' '.join(XML_CONTROL.sub('', value).split())


def move_purchase_header(sheet):
    # Move the original metadata row into the header without adding a printed row.
    def destination(row):
        return 5 if row == 29 else row + 1 if 5 <= row < 29 else row

    data = sheet.find(M + 'sheetData')
    for row in data:
        before = int(row.get('r'))
        after = destination(before)
        if after != before:
            row.set('r', str(after))
            for cell in row.findall(M + 'c'):
                cell.set('r', cell.get('r').removesuffix(str(before)) + str(after))
    data[:] = sorted(data, key=lambda row: int(row.get('r')))
    for merge in sheet.find(M + 'mergeCells'):
        merge.set('ref', re.sub(r'\d+', lambda match: str(destination(int(match[0]))), merge.get('ref')))


def contract_workbook(order, lines):
    """Fill only business cells of the original print layout, one sheet per page."""
    result = BytesIO()
    buyer = settings.COMPANY_NAME
    buyer_address = settings.COMPANY_ADDRESS
    buyer_phone = settings.COMPANY_PHONE
    supplier = order.supplier
    chunks = [lines[i:i + ROWS_PER_PAGE] for i in range(0, len(lines), ROWS_PER_PAGE)] or [[]]
    grand_total = sum((line.amount for line in lines), Decimal('0.00'))
    terms = order.terms or '由供需双方另行书面约定'
    if order.due_date:
        terms += f'；约定付款日期：{order.due_date:%Y-%m-%d}'
    invoice = '需要发票，税种与税率以双方约定为准。' if order.invoice_required else '不要求提供发票。'

    with ZipFile(TEMPLATE) as source, ZipFile(result, 'w', ZIP_DEFLATED) as target:
        layout = ET.fromstring(source.read(SHEET))
        styles = ET.fromstring(source.read(STYLES))
        formats = styles.find(M + 'cellXfs')
        header = cells(layout)['A29']
        header_style = deepcopy(formats[int(header.get('s'))])
        header_style.find(M + 'alignment').set('horizontal', 'right')
        header.set('s', str(len(formats)))
        formats.append(header_style)
        formats.set('count', str(len(formats)))
        book = ET.fromstring(source.read(WORKBOOK))
        relationships = ET.fromstring(source.read(WORKBOOK_RELS))
        types = ET.fromstring(source.read(TYPES))
        tabs = book.find(M + 'sheets')
        print_ranges = ET.Element(M + 'definedNames')
        book.insert(list(book).index(tabs) + 1, print_ranges)
        sheet_type = next(node.get('ContentType') for node in types if node.get('PartName') == '/' + SHEET)
        for part in source.namelist():
            if part not in (SHEET, WORKBOOK, WORKBOOK_RELS, STYLES, TYPES):
                target.writestr(part, source.read(part))
        target.writestr(STYLES, xml(styles))
        for page, chunk in enumerate(chunks, 1):
            sheet = deepcopy(layout)
            content = cells(sheet)
            values = {
                'A3': f'供方：{supplier.name}', 'A4': f'需方：{buyer}',
                'A21': f'六：结算方式：{terms}', 'A22': f'七：发票：{invoice}',
                'A29': f'采购单号：{order.order_no}    采购日期：{order.order_date:%Y-%m-%d}',
                'A30': '甲方：', 'B30': supplier.name, 'F30': f'乙方：{buyer}',
                'A32': '地址：', 'B32': supplier.address, 'F32': f'地址：{buyer_address}',
                'A34': '电话：', 'B34': supplier.phone or supplier.mobile, 'F34': f'电话：{buyer_phone}',
                'A36': '传真：', 'F36': '传真：',
                'A38': '代表签字 （盖章）：', 'F38': '代表签字 （盖章）：',
                'A39': '日期：', 'F39': '日期：',
                'D15': grand_total,
            }
            if len(chunks) > 1:
                values['A15'] = '本页小计（人民币）：'
                values['D15'] = sum((line.amount for line in chunk), Decimal('0.00'))
                values['A29'] += f'    第 {page}/{len(chunks)} 页    合同总额：¥{grand_total:,.2f}'
            if order.expected_date:
                delivery = (order.expected_date - date(1899, 12, 30)).days
            for row, line in enumerate(chunk, 8):
                values.update({f'A{row}': line.item.name, f'C{row}': line.spec,
                               f'D{row}': line.unit, f'E{row}': line.quantity,
                               f'F{row}': line.unit_price, f'G{row}': line.amount})
                if order.expected_date:
                    values[f'H{row}'] = delivery
                if row == 14:
                    # The last empty line uses a date format for numeric columns in the source.
                    for column in 'EFG':
                        content[f'{column}14'].set('s', content[f'{column}13'].get('s'))
            for coordinate, value in values.items():
                write(content[coordinate], value)
            move_purchase_header(sheet)
            sheet_part = f'xl/worksheets/sheet{page}.xml'
            tab_name = '购销合同' if len(chunks) == 1 else f'购销合同 {page}'
            if page > 1:
                sheet.find(f'{M}sheetViews/{M}sheetView').attrib.pop('tabSelected', None)
                relation = f'rIdPurchasePage{page}'
                ET.SubElement(tabs, M + 'sheet', {'name': tab_name, 'sheetId': str(page), R + 'id': relation})
                ET.SubElement(relationships, P + 'Relationship', {'Id': relation, 'Type': R[1:-1] + '/worksheet',
                              'Target': f'worksheets/sheet{page}.xml'})
                ET.SubElement(types, C + 'Override', {'PartName': '/' + sheet_part, 'ContentType': sheet_type})
            else:
                tabs[0].set('name', tab_name)
            # Exclude the template's overhanging J column without scaling the A:I layout.
            ET.SubElement(print_ranges, M + 'definedName', {'name': '_xlnm.Print_Area',
                          'localSheetId': str(page - 1)}).text = f"'{tab_name}'!$A$1:$I$44"
            target.writestr(sheet_part, xml(sheet))
        target.writestr(WORKBOOK, xml(book))
        target.writestr(WORKBOOK_RELS, xml(relationships))
        target.writestr(TYPES, xml(types))
    result.seek(0)
    return result


def contract_response(order):
    return FileResponse(contract_workbook(order, list(order.lines.all())), as_attachment=True,
                        filename=f'{order.order_no}_购销合同.xlsx',
                        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


def workbook_to_pdf(workbook):
    with TemporaryDirectory(prefix='factory-contract-') as name:
        directory = Path(name)
        source = directory / 'contract.xlsx'
        source.write_bytes(workbook.getbuffer())
        # Pin font substitutes only for the converter; Calc derives column widths from font metrics.
        font_config = directory / 'fonts.conf'
        font_config.write_text(PRINT_FONT_CONFIG, encoding='utf-8')
        cmd = ['/usr/bin/libreoffice', f'-env:UserInstallation={(directory / "profile").as_uri()}',
               '--headless', '--convert-to', 'pdf:calc_pdf_Export', '--outdir', name, str(source)]
        try:
            with Popen(cmd, cwd=name, env={'PATH': '/usr/bin:/bin', 'HOME': name, 'LANG': 'C.UTF-8',
                                          'FONTCONFIG_FILE': str(font_config)},
                       stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL, start_new_session=True) as process:
                try:
                    status = process.wait(timeout=30)
                except TimeoutExpired as exc:
                    try:
                        os.killpg(process.pid, SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise ContractPrintError('Spreadsheet conversion timed out') from exc
            if status != 0:
                raise ContractPrintError(f'Spreadsheet conversion exited with status {status}')
            pdf = (directory / 'contract.pdf').read_bytes()
        except OSError as exc:
            raise ContractPrintError('Spreadsheet conversion unavailable') from exc
        if not pdf.startswith(b'%PDF-'):
            raise ContractPrintError('Spreadsheet conversion did not return a PDF')
        return pdf


def contract_print_response(order):
    pdf = workbook_to_pdf(contract_workbook(order, list(order.lines.all())))
    response = FileResponse(BytesIO(pdf), filename=f'{order.order_no}_购销合同.pdf', content_type='application/pdf')
    add_never_cache_headers(response)
    response['X-Content-Type-Options'] = 'nosniff'
    return response
