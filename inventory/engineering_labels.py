"""One renderer for preview, retained PNG and the 60 mm print page."""
from functools import lru_cache
from io import BytesIO
from django.conf import settings

from django.core.exceptions import ValidationError
from PIL import Image, ImageDraw, ImageFont


SIZE_MM = 60
PIXELS = 709
DPI = PIXELS * 25.4 / SIZE_MM
ROWS = (
    ('customer', '客　　户'), ('supplier', '供 应 商'), ('product_name', '产品名称'), ('part_number', '料　　号'),
    ('specification', '产品规格'), ('conductivity', '导热系数'), ('quantity', '数　　量'), ('production_date', '生产日期'),
)


class LabelFontUnavailable(Exception):
    pass


def snapshot(label):
    data = {key: getattr(label, key) for key, _ in ROWS}
    qty = format(label.quantity, 'f')
    if '.' in qty:
        qty = qty.rstrip('0').rstrip('.')
    return {**data, 'quantity': f'{qty} {label.unit}', 'production_date': label.production_date.strftime('%Y.%m.%d')}


@lru_cache(maxsize=24)
def font(size):
    try:
        return ImageFont.truetype(settings.LABEL_FONT_PATH, size=size, index=settings.LABEL_FONT_INDEX)
    except OSError as exc:
        raise LabelFontUnavailable('标签字体不可用。') from exc


def fit(text, width, height):
    text = ' '.join(text.split())
    for size in range(41, 27, -1):
        face = font(size)

        def fits(line):
            return face.getbbox(line)[2] <= width

        if fits(text):
            return face, [text]
        if size <= 34 and size * 2 + 6 <= height:
            for index in range(len(text) - 1, 0, -1):
                first, second = text[:index].rstrip(), text[index:].lstrip()
                if fits(first) and fits(second):
                    return face, [first, second]
    return None, []


def render_png(data):
    image = Image.new('RGB', (PIXELS, PIXELS), 'white')
    draw = ImageDraw.Draw(image)
    left, top, col, row_height = 30, 29, 238, 81
    errors = {}
    for index, (key, caption) in enumerate(ROWS):
        midpoint = top + row_height * index + row_height / 2
        draw.text((left, midpoint), f'{caption}：', font=font(41), fill='black', anchor='lm')
        face, lines = fit(data[key], PIXELS - left - col, row_height - 6)
        if face is None:
            errors[key] = '内容过长，在 60 × 60 mm 标签上无法完整打印，请缩短。'
            continue
        for offset, line in enumerate(lines):
            y = midpoint + (offset - (len(lines) - 1) / 2) * (face.size + 5)
            draw.text((col, y), line, font=face, fill='black', anchor='lm')
    if errors:
        raise ValidationError(errors)
    output = BytesIO()
    image.save(output, 'PNG', dpi=(DPI, DPI), optimize=True)
    return output.getvalue()


def print_pdf(png):
    output = BytesIO()
    with Image.open(BytesIO(png)) as image:
        image.save(output, 'PDF', dpi=(DPI, DPI), quality=100, subsampling=0, title='60 x 60 mm')
    return output.getvalue()
