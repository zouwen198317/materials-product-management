"""Word print files made from the retained engineering-label image."""

import os
from io import BytesIO
from pathlib import Path
from signal import SIGKILL
from subprocess import DEVNULL, Popen, TimeoutExpired
from tempfile import TemporaryDirectory

from docx import Document
from docx.oxml import OxmlElement
from docx.shared import Mm

from .engineering_labels import SIZE_MM


DOC_MAGIC = b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1'
WRITER = '/usr/bin/libreoffice'


class LabelWordUnavailable(Exception):
    pass


def print_docx(png):
    document = Document()
    document.core_properties.title = f'{SIZE_MM} x {SIZE_MM} mm'
    section = document.sections[0]
    section.page_width = section.page_height = Mm(SIZE_MM)
    section.top_margin = section.bottom_margin = section.left_margin = section.right_margin = Mm(0)
    section.header_distance = section.footer_distance = Mm(0)
    paragraph = document.add_paragraph()
    paragraph.paragraph_format.space_before = paragraph.paragraph_format.space_after = Mm(0)
    picture = paragraph.add_run().add_picture(BytesIO(png), width=Mm(SIZE_MM), height=Mm(SIZE_MM))

    # Anchor the picture to the page so Word does not fit it around a text baseline or add a sheet.
    drawing = picture._inline.getparent()
    anchor = OxmlElement('wp:anchor')
    for key, value in {'distT': '0', 'distB': '0', 'distL': '0', 'distR': '0', 'simplePos': '0',
                       'relativeHeight': '0', 'behindDoc': '0', 'locked': '0', 'layoutInCell': '1',
                       'allowOverlap': '1'}.items():
        anchor.set(key, value)
    origin = OxmlElement('wp:simplePos')
    origin.set('x', '0')
    origin.set('y', '0')
    anchor.append(origin)
    for axis in ('H', 'V'):
        position = OxmlElement(f'wp:position{axis}')
        position.set('relativeFrom', 'page')
        offset = OxmlElement('wp:posOffset')
        offset.text = '0'
        position.append(offset)
        anchor.append(position)
    anchor.append(picture._inline.extent)
    anchor.append(OxmlElement('wp:wrapNone'))
    for child in list(picture._inline):
        anchor.append(child)
    drawing.replace(picture._inline, anchor)

    output = BytesIO()
    document.save(output)
    return output.getvalue()


def print_doc(png):
    with TemporaryDirectory(prefix='factory-label-word-') as name:
        directory = Path(name)
        source = directory / 'label.docx'
        source.write_bytes(print_docx(png))
        # A separate Writer profile per export, without inheriting the site's DB settings.
        command = [WRITER, f'-env:UserInstallation={(directory / "profile").as_uri()}',
                   '--headless', '--convert-to', 'doc:MS Word 97', '--outdir', name, str(source)]
        try:
            with Popen(command, cwd=name, env={'PATH': '/usr/bin:/bin', 'HOME': name, 'LANG': 'C.UTF-8'},
                       stdin=DEVNULL, stdout=DEVNULL, stderr=DEVNULL, start_new_session=True) as process:
                try:
                    status = process.wait(timeout=20)
                except TimeoutExpired as exc:
                    try:
                        os.killpg(process.pid, SIGKILL)
                    except ProcessLookupError:
                        pass
                    raise LabelWordUnavailable('Writer conversion timed out') from exc
            if status:
                raise LabelWordUnavailable(f'Writer conversion exited with status {status}')
            result = (directory / 'label.doc').read_bytes()
        except OSError as exc:
            raise LabelWordUnavailable('Writer conversion unavailable') from exc
        if not result.startswith(DOC_MAGIC):
            raise LabelWordUnavailable('Writer did not return a Word binary document')
        return result
