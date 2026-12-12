from io import BytesIO
from base64 import b64decode
from binascii import Error as Base64Error
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from django.db import transaction
from django.utils import timezone
from django.core.files.base import ContentFile

from PIL import Image
from httpx import Client
from constance import config

from catalog.models import Picture, normalize_product_sku

from .models import FAPicture, FAProduct


BASE_URL = 'https://itrade.forum-auto.ru'
MAX_RESPONSE_SIZE = 32 * 1024 * 1024
NO_IMAGES_TEXT = 'Дополнительная информация по данному товару пока отсутствует.'


class ForumAutoImageError(RuntimeError):
    pass


class ForumAutoHTMLParser(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.inputs = {}
        self.images = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'input':
            self.inputs[attrs.get('name')] = attrs.get('value', '')
        if tag == 'a' and attrs.get('href', '').startswith('data:image/'):
            self.images.append(attrs['href'])


def parse_images(html):
    parser = ForumAutoHTMLParser(html)
    if 'password' in parser.inputs:
        raise ForumAutoImageError('Сессия ForumAuto недействительна')
    if not parser.images:
        if NO_IMAGES_TEXT in html:
            return []
        raise ForumAutoImageError('Неизвестный ответ карточки ForumAuto; старые фото сохранены')
    images = []
    for data_url in dict.fromkeys(parser.images):
        try:
            header, payload = data_url.split(',', 1)
            if not header.endswith(';base64'):
                raise ValueError('Expected base64')
            content = b64decode(payload, validate=True)
            with Image.open(BytesIO(content)) as image:
                image.verify()
        except (ValueError, Base64Error, OSError, Image.DecompressionBombError) as exc:
            raise ForumAutoImageError('Некорректное изображение ForumAuto') from exc
        images.append(content)
    return images


class ForumAutoImageClient:
    def __init__(self):
        self.client = Client(timeout=30, follow_redirects=False, base_url=BASE_URL)
        self.authenticated = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.client.close()

    def request(self, method, path, **kwargs):
        """Читает ограниченный ответ, не передавая сессию на сторонние адреса"""

        url = urljoin(BASE_URL, path)
        for _ in range(4):
            if urlsplit(url).scheme != 'https' or urlsplit(url).netloc != 'itrade.forum-auto.ru':
                raise ForumAutoImageError('Неожиданный адрес перенаправления ForumAuto')
            with self.client.stream(method, url, **kwargs) as response:
                if response.status_code in (301, 302, 303):
                    url = urljoin(url, response.headers['location'])
                    method, kwargs = 'GET', {}
                    continue
                response.raise_for_status()
                content = bytearray()
                for chunk in response.iter_bytes():
                    content.extend(chunk)
                    if len(content) > MAX_RESPONSE_SIZE:
                        raise ForumAutoImageError('Слишком большой ответ ForumAuto')
                return content.decode('windows-1251')
        raise ForumAutoImageError('Слишком много перенаправлений ForumAuto')

    def login(self):
        if not config.FORUM_AUTO_LOGIN or not config.FORUM_AUTO_PASSWORD:
            raise ForumAutoImageError('Укажите логин и пароль ForumAuto в Constance')
        parser = ForumAutoHTMLParser(self.request('GET', '/'))
        token = parser.inputs.get('csrf_token')
        if not token:
            raise ForumAutoImageError('Не найдена форма входа ForumAuto')
        html = self.request(
            'POST',
            '/shop/index.html',
            data={
                'login': config.FORUM_AUTO_LOGIN,
                'password': config.FORUM_AUTO_PASSWORD,
                'csrf_token': token,
                'check': 'stopSpam',
                'enter': 'Войти',
            },
        )
        if 'password' in ForumAutoHTMLParser(html).inputs:
            raise ForumAutoImageError('ForumAuto отклонил авторизацию')
        self.authenticated = True

    def download(self, external_id):
        if not self.authenticated:
            self.login()
        path = f'/shop/tovop.php?tid={int(external_id)}'
        html = self.request('GET', path)
        if not html.strip() or 'password' in ForumAutoHTMLParser(html).inputs:
            self.client.cookies.clear()
            self.login()
            html = self.request('GET', path)
        return parse_images(html)


@transaction.atomic
def copy_catalog_pictures(source):
    if not source.product_id:
        return 0
    if (
        source.product.seller_id != 1
        or source.product.brand_id != source.brand.brand_id
        or source.product.sku_normalized != normalize_product_sku(source.article)
    ):
        return 0
    images = list(source.pictures.all())
    if not images:
        return 0
    old = list(Picture.objects.filter(product_id=source.product_id, source='forum_auto').values_list('pk', flat=True))
    for position, source_picture in enumerate(images, start=1):
        picture = Picture(product_id=source.product_id, source='forum_auto', sort_order=position)
        with source_picture.image.open('rb') as file:
            picture.image.save('forum-auto.webp', ContentFile(file.read()), save=False)
        picture.save()
    Picture.objects.filter(pk__in=old).delete()
    return len(images)


def update_product_images(source, client):
    images = client.download(source.external_id)
    with transaction.atomic():
        source = FAProduct.objects.select_for_update().get(pk=source.pk)
        old = list(source.pictures.values_list('pk', flat=True))
        for content in images:
            picture = FAPicture(product=source)
            picture.image = ContentFile(content, name='forum-auto.jpg')
            picture.save()
        # Absence of a photo is recorded, but does not erase previously obtained images.
        if images:
            FAPicture.objects.filter(pk__in=old).delete()
            copy_catalog_pictures(source)
        source.images_checked_at = timezone.now()
        source.save(update_fields=['images_checked_at', 'updated_at'])
    return len(images)
