import re

from xml.etree.ElementTree import ParseError

from django.core.exceptions import ValidationError
from django.core.validators import FileExtensionValidator

from defusedxml.common import DefusedXmlException
from defusedxml.ElementTree import fromstring


SVG_NAMESPACE = '{http://www.w3.org/2000/svg}'
SVG_ELEMENTS = frozenset(
    [
        'svg',
        'g',
        'path',
        'rect',
        'circle',
        'ellipse',
        'line',
        'polyline',
        'polygon',
        'title',
        'desc',
        'defs',
        'clipPath',
        'mask',
        'linearGradient',
        'radialGradient',
        'stop',
        'symbol',
        'use',
    ]
)
SVG_ATTRIBUTES = frozenset(
    [
        'id',
        'class',
        'version',
        'viewBox',
        'width',
        'height',
        'x',
        'y',
        'x1',
        'y1',
        'x2',
        'y2',
        'cx',
        'cy',
        'r',
        'rx',
        'ry',
        'fx',
        'fy',
        'fr',
        'd',
        'points',
        'transform',
        'preserveAspectRatio',
        'fill',
        'fill-rule',
        'fill-opacity',
        'stroke',
        'stroke-width',
        'stroke-opacity',
        'stroke-linecap',
        'stroke-linejoin',
        'stroke-miterlimit',
        'stroke-dasharray',
        'stroke-dashoffset',
        'opacity',
        'color',
        'vector-effect',
        'clip-path',
        'clip-rule',
        'clipPathUnits',
        'mask',
        'maskUnits',
        'maskContentUnits',
        'gradientUnits',
        'gradientTransform',
        'spreadMethod',
        'offset',
        'stop-color',
        'stop-opacity',
        'role',
        'aria-label',
        'aria-hidden',
        'focusable',
        'href',
    ]
)
SVG_LOCAL_REFERENCE = re.compile(r'#[\w.:-]+')
SVG_LOCAL_PAINT = re.compile(r'url\(\s*#[\w.:-]+\s*\)', re.IGNORECASE)
SVG_PAINT_VALUE = re.compile(r'[\w#.,%+\s-]+|(?:rgba?|hsla?)\([\d.,%+\s/-]+\)', re.IGNORECASE)


def validate_category_svg(file):
    """Разрешает статические SVG-иконки с локальными ссылками внутри файла"""

    FileExtensionValidator(['svg'])(file)
    max_bytes = 256 * 1024
    position = file.tell()
    try:
        file.seek(0)
        content = file.read(max_bytes + 1)
    finally:
        file.seek(position)
    if len(content) > max_bytes:
        raise ValidationError('Размер SVG-иконки не должен превышать 256 КБ')

    try:
        source = content.decode('utf-8-sig')
        if re.search(r'<\?(?!xml\s)', source):
            raise ValidationError('SVG-иконка содержит инструкции обработки XML')
        root = fromstring(source, forbid_dtd=True)
    except (ParseError, DefusedXmlException, UnicodeError, ValueError) as exc:
        raise ValidationError('Загрузите корректный SVG в кодировке UTF-8') from exc

    if root.tag != f'{SVG_NAMESPACE}svg':
        raise ValidationError('Файл должен содержать SVG-изображение')
    for element in root.iter():
        if not element.tag.startswith(SVG_NAMESPACE) or element.tag.removeprefix(SVG_NAMESPACE) not in SVG_ELEMENTS:
            raise ValidationError('SVG-иконка содержит неподдерживаемые элементы')
        for attribute, value in element.attrib.items():
            name = 'href' if attribute == '{http://www.w3.org/1999/xlink}href' else attribute
            if name not in SVG_ATTRIBUTES:
                raise ValidationError('SVG-иконка содержит неподдерживаемые атрибуты')
            if name == 'href' and not SVG_LOCAL_REFERENCE.fullmatch(value.strip()):
                raise ValidationError('SVG-иконка может ссылаться только на элементы внутри файла')
            if name in {'fill', 'stroke', 'clip-path', 'mask', 'color', 'stop-color'} and not (
                SVG_PAINT_VALUE.fullmatch(value.strip()) or SVG_LOCAL_PAINT.fullmatch(value.strip())
            ):
                raise ValidationError('SVG-иконка содержит неподдерживаемый цвет или ссылку')
