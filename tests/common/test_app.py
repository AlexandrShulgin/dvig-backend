from io import BytesIO
from http import HTTPStatus
from unittest.mock import Mock, patch

from django.db import models
from django.conf import settings
from django.http import HttpResponse
from django.test import TestCase, RequestFactory, SimpleTestCase, override_settings
from django.core.cache import cache
from django.test.utils import isolate_apps
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.contrib.gis.geos import Point
from django.contrib.gis.forms.widgets import OSMWidget
from django.contrib.staticfiles.storage import staticfiles_storage

from PIL import Image
from constance.test import override_config

from common.api import cache_response
from common.admin import BaseModelAdmin
from common.locks import redis_lock, with_redis_lock, delete_redis_locks, LockNotAcquiredError, with_dynamic_redis_lock
from common.fields import INNField, KPPField, SmartImageField, OGRNOrOGRNIPField
from common.models import MapQuerySet
from common.widgets import YandexPointWidget
from common.ratelimit import rate_limit
from common.validators import INNValidator, KPPValidator, OGRNValidator, OGRNIPValidator, OGRNOrOGRNIPValidator
from project.constance import CONSTANCE_PUBLIC_CACHE_KEY
from common.constraints import SmartUniqueConstraint


LOCKS_MODULE_PATH: str = 'common.locks'


class CommonTests(TestCase):
    def test_health_live(self):
        """Проверяет live health endpoint без обращения к внешним зависимостям."""

        response = self.client.get('/api/health/live', secure=True, REMOTE_ADDR='127.0.0.10')

        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_health_ready(self):
        """Проверяет ready health endpoint, который валидирует доступность БД и кеша."""

        response = self.client.get('/api/health/ready', secure=True, REMOTE_ADDR='127.0.0.10')

        self.assertEqual(response.status_code, HTTPStatus.OK)

    def test_system_constants(self):
        """Проверяет API с публичными настройками Django и Constance."""

        with patch('core.signals.send_to_log'):
            response = self.client.get('/api/system/constants', secure=True, REMOTE_ADDR='127.0.0.10')

        self.assertEqual(response.status_code, HTTPStatus.OK)
        assert response['content-type'].startswith('application/json')

    @override_config(SHOPPING_CART_ITEMS_LIMIT=17)
    def test_system_constants_cache_is_invalidated_when_public_setting_changes(self):
        """Проверяет сброс кеша публичных настроек при изменении Constance"""

        cache.delete(CONSTANCE_PUBLIC_CACHE_KEY)
        with patch('core.signals.send_to_log'):
            first_response = self.client.get('/api/system/constants', secure=True)
            self.assertEqual(first_response.json()['SHOPPING_CART_ITEMS_LIMIT'], 17)
            self.assertEqual(first_response['X-Cache'], 'MISS')

            cached_response = self.client.get('/api/system/constants', secure=True)
            self.assertEqual(cached_response['X-Cache'], 'HIT')

            from constance import config

            config.SHOPPING_CART_ITEMS_LIMIT = 18
            second_response = self.client.get('/api/system/constants', secure=True)

        self.assertEqual(second_response.json()['SHOPPING_CART_ITEMS_LIMIT'], 18)
        self.assertEqual(second_response['X-Cache'], 'MISS')

    def test_robots_txt(self):
        """Проверяет, что robots.txt доступен по HTTPS и отдается как plain text."""

        response = self.client.get(
            '/robots.txt',
            secure=True,
            headers={'user_agent': 'Googlebot/2.1 (+https://www.google.com/bot.html)'},
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        assert response['content-type'] == 'text/plain'

    def test_index_now_key_txt(self):
        """Проверяет публичный файл подтверждения IndexNow с ключом из настроек."""

        response = self.client.get(f'/{settings.INDEX_NOW_KEY}.txt', secure=True)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        assert response['content-type'] == 'text/plain'
        assert response.content.decode() == settings.INDEX_NOW_KEY

    def test_sitemap(self):
        """Проверяет, что sitemap.xml строится и отдается как XML."""

        response = self.client.get(
            '/sitemap.xml',
            secure=True,
            headers={'user_agent': 'Googlebot/2.1 (+https://www.google.com/bot.html)'},
        )

        self.assertEqual(response.status_code, HTTPStatus.OK)
        assert response['content-type'].startswith('application/xml')

    def test_admin(self):
        """Проверяет, что админка доступна."""

        response = self.client.get('/admin/', secure=True)

        self.assertEqual(response.status_code, HTTPStatus.FOUND)
        self.assertIn('/admin/login/', response.url)

    @override_settings(
        STORAGES={
            'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
        }
    )
    def test_pvz_manager_instructions_page(self):
        """Проверяет, что инструкция ПВЗ доступна staff-пользователю."""

        user = get_user_model().objects.create_user(
            username='pvz-instructions-manager',
            email='pvz-instructions-manager@example.com',
            phone='+79990123456',
            first_name='Иван',
            last_name='Менеджер',
            is_staff=True,
        )
        self.client.force_login(user)

        response = self.client.get('/admin/instructions_for_pvz_managers/', secure=True)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertNotContains(response, 'Операции суперпользователя')

        original_url = staticfiles_storage.url

        def outdated_manifest_url(path):
            if path.startswith('admin/instructions_for_pvz_managers/'):
                raise ValueError(f"Missing staticfiles manifest entry for '{path}'")
            return original_url(path)

        with patch.object(staticfiles_storage, 'url', side_effect=outdated_manifest_url):
            response = self.client.get('/admin/instructions_for_pvz_managers/', secure=True)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, 'Иллюстрация временно недоступна')
        self.assertNotContains(response, '<img src=""')

    @override_settings(
        STORAGES={
            'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
        }
    )
    def test_pvz_manager_instructions_show_superuser_operations_only_to_superuser(self):
        """Проверяет доступность служебной инструкции только суперпользователю"""

        user = get_user_model().objects.create_superuser(
            username='pvz-instructions-superuser',
            email='pvz-instructions-superuser@example.com',
            phone='+79990123457',
            password='test-password',
        )
        self.client.force_login(user)

        response = self.client.get('/admin/instructions_for_pvz_managers/', secure=True)

        self.assertEqual(response.status_code, HTTPStatus.OK)
        self.assertContains(response, 'Операции суперпользователя')
        self.assertContains(response, 'Ручное создание заказа')


class CacheResponseTests(SimpleTestCase):
    def test_stampede_protection_rechecks_cache_after_waiting_for_lock(self):
        """Проверяет, что ожидающий запрос получает результат первого пересчёта кеша."""

        cache_key = 'cache-response-stampede-test'
        cache.delete(cache_key)
        calls = []

        class FillingLock:
            def __enter__(self):
                cache.set(cache_key, HttpResponse('cached'), timeout=60)

            def __exit__(self, exc_type, exc_value, traceback):
                return False

        @cache_response(timeout=60, key=cache_key, stampede_protection=True)
        def view(_request):
            calls.append('build')
            return HttpResponse('fresh')

        with patch('common.api.redis_lock', return_value=FillingLock()):
            response = view(RequestFactory().get('/cached'))

        self.assertEqual(response.content, b'cached')
        self.assertEqual(calls, [])
        cache.delete(cache_key)


class RateLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def test_rate_limit_renders_error_page(self):
        @rate_limit(key='test', limit=1, window=60)
        def view(_request):
            return HttpResponse('ok')

        request = self.factory.get('/limited')
        request.client_ip = '127.0.0.1'
        request.request_id = 'request-id'

        self.assertEqual(view(request).status_code, HTTPStatus.OK)

        response = view(request)

        self.assertEqual(response.status_code, HTTPStatus.TOO_MANY_REQUESTS)
        self.assertIn('429', response.content.decode())
        self.assertIn('Слишком много запросов', response.content.decode())
        self.assertIn('request-id', response.content.decode())


class SmartImageFieldPathTests(SimpleTestCase):
    @staticmethod
    def _normalize(path_value: str) -> str:
        return path_value.replace('\\', '/')

    @isolate_apps('common')
    def test_builds_default_path_when_upload_to_is_missing(self):
        """Проверяет дефолтный путь загрузки: app/model/field/uuid.webp."""

        class AvatarModel(models.Model):
            avatar = SmartImageField()

            class Meta:
                app_label = 'core'

            def __str__(self):
                return 'avatar-model'

        field = AvatarModel._meta.get_field('avatar')

        with patch('common.fields.uuid7', return_value='uuid7-fixed'):
            result = field.generate_upload_path(AvatarModel(), 'Photo.JPG')

        assert self._normalize(result) == 'core/avatarmodel/avatar/uuid7-fixed.webp'

    @isolate_apps('common')
    def test_uses_string_upload_to_as_directory(self):
        """Проверяет, что строковый upload_to трактуется как директория."""

        class AvatarModel(models.Model):
            avatar = SmartImageField(upload_to='user/avatar')

            class Meta:
                app_label = 'core'

            def __str__(self):
                return 'avatar-model'

        field = AvatarModel._meta.get_field('avatar')

        with patch('common.fields.uuid7', return_value='uuid7-fixed'):
            result = field.generate_upload_path(AvatarModel(), 'pic.png')

        assert self._normalize(result) == 'user/avatar/uuid7-fixed.webp'

    @isolate_apps('common')
    def test_callable_upload_to_with_full_path_uses_only_directory(self):
        """Проверяет, что callable upload_to берет только директорию из возвращенного пути."""

        def upload_to(_instance, _filename):
            return 'pictures/original-name.webp'

        class AvatarModel(models.Model):
            avatar = SmartImageField(upload_to=upload_to)

            class Meta:
                app_label = 'core'

            def __str__(self):
                return 'avatar-model'

        field = AvatarModel._meta.get_field('avatar')

        with patch('common.fields.uuid7', return_value='uuid7-fixed'):
            result = field.generate_upload_path(AvatarModel(), 'photo.webp')

        assert self._normalize(result) == 'pictures/uuid7-fixed.webp'

    @isolate_apps('common')
    def test_callable_upload_to_with_empty_directory_falls_back_to_default(self):
        """Проверяет fallback на дефолтный путь, если callable upload_to вернул только имя файла."""

        def upload_to(_instance, _filename):
            return 'original-name.webp'

        class AvatarModel(models.Model):
            avatar = SmartImageField(upload_to=upload_to)

            class Meta:
                app_label = 'core'

            def __str__(self):
                return 'avatar-model'

        field = AvatarModel._meta.get_field('avatar')

        with patch('common.fields.uuid7', return_value='uuid7-fixed'):
            result = field.generate_upload_path(AvatarModel(), 'photo.webp')

        assert self._normalize(result) == 'core/avatarmodel/avatar/uuid7-fixed.webp'


class YandexPointWidgetTests(SimpleTestCase):
    def test_renders_point_widget_with_existing_coordinates(self):
        widget = YandexPointWidget()

        html = widget.render('location', Point(x=60.6057, y=56.8389, srid=settings.SRID), attrs={'id': 'id_location'})

        self.assertIn('data-yandex-point-widget', html)
        self.assertIn(settings.YANDEX_MAPS_API_KEY, html)
        self.assertIn('POINT', html)
        self.assertIn('60.6057', html)
        self.assertIn('56.8389', html)


class BaseModelAdminGisWidgetTests(SimpleTestCase):
    @staticmethod
    def _admin():
        return object.__new__(BaseModelAdmin)

    @override_settings(YANDEX_MAPS_USE=False)
    def test_uses_default_osm_widget_when_yandex_maps_disabled(self):
        self.assertIs(self._admin().gis_widget, OSMWidget)

    @override_settings(YANDEX_MAPS_USE=True)
    def test_uses_yandex_widget_when_yandex_maps_enabled(self):
        self.assertIs(self._admin().gis_widget, YandexPointWidget)


def make_image_file(*, width: int = 4, height: int = 4, name: str = 'photo.jpg') -> ContentFile:
    buffer = BytesIO()
    image = Image.new('RGB', (width, height), color='red')
    image.save(buffer, format='JPEG')
    image.close()
    return ContentFile(buffer.getvalue(), name=name)


class SmartImageFieldValidationTests(SimpleTestCase):
    def test_webp_preserves_png_alpha_and_transparency_metadata(self):
        examples = (
            ('RGBA', [(255, 0, 0, 0), (0, 0, 255, 127)], {}),
            ('P', [0, 1], {'transparency': 0}),
            ('RGB', [(255, 0, 0), (0, 0, 255)], {'transparency': (255, 0, 0)}),
            ('L', [0, 255], {'transparency': 0}),
        )
        field = SmartImageField()
        for mode, pixels, png_options in examples:
            with self.subTest(mode=mode), BytesIO() as png, Image.new(mode, (2, 1)) as image:
                image.putdata(pixels)
                image.save(png, format='PNG', **png_options)
                source = ContentFile(png.getvalue(), name='tile.png')
                with field._convert_to_webp_content(source, '.png') as webp, Image.open(webp) as result:
                    self.assertEqual(result.format, 'WEBP')
                    self.assertEqual(result.mode, 'RGBA')
                    self.assertEqual(result.getpixel((0, 0))[-1], 0)
                    self.assertEqual(result.getpixel((1, 0))[-1], 127 if mode == 'RGBA' else 255)

    def test_validate_upload_keeps_source_file_open(self):
        field = SmartImageField()
        file = make_image_file()

        field._validate_upload(file)

        file.seek(0)
        self.assertFalse(file.closed)

    @override_settings(MAX_UPLOAD_IMAGE_BYTES=1)
    def test_rejects_image_larger_than_configured_limit(self):
        field = SmartImageField()

        with self.assertRaisesMessage(ValidationError, 'Размер изображения не должен превышать'):
            field._validate_upload(make_image_file())

    @override_settings(MAX_UPLOAD_IMAGE_PIXELS=1)
    def test_rejects_image_with_too_many_pixels(self):
        field = SmartImageField()

        with self.assertRaisesMessage(ValidationError, 'Разрешение изображения не должно превышать'):
            field._validate_upload(make_image_file(width=2, height=2))

    def test_rejects_file_that_is_not_an_image(self):
        field = SmartImageField()

        with self.assertRaisesMessage(ValidationError, 'Файл не является поддерживаемым изображением'):
            field._validate_upload(ContentFile(b'not an image', name='photo.jpg'))


class SmartUniqueConstraintTests(SimpleTestCase):
    @isolate_apps('common')
    def test_builds_short_deterministic_name_when_name_is_missing(self):
        """Проверяет автогенерацию короткого и стабильного имени unique constraint."""

        class ProductAttributeValue(models.Model):
            product = models.IntegerField()
            attribute = models.IntegerField()

            class Meta:
                app_label = 'catalog'
                constraints = [SmartUniqueConstraint(fields=['product', 'attribute'])]

            def __str__(self):
                return 'product-attribute-value'

        constraint = ProductAttributeValue._meta.constraints[0]
        assert isinstance(constraint, SmartUniqueConstraint)
        assert constraint.name.startswith('uq_catalog_productattributevalue_')
        assert len(constraint.name) <= 63

    @isolate_apps('common')
    def test_keeps_explicit_name(self):
        """Проверяет, что явно заданное имя constraint не перезаписывается."""

        class TestModel(models.Model):
            value = models.IntegerField()

            class Meta:
                app_label = 'catalog'
                constraints = [SmartUniqueConstraint(fields=['value'], name='uq_custom_value')]

            def __str__(self):
                return 'test-model'

        constraint = TestModel._meta.constraints[0]
        assert constraint.name == 'uq_custom_value'


class _StubMapObject:
    def __init__(self, pk):
        self.pk = pk


class _StubMapQuerySet:
    def __init__(self, objects):
        self._objects = objects

    def iterator(self, chunk_size=2500):
        return iter(self._objects)


class MapQuerySetTests(SimpleTestCase):
    def test_get_map_rejects_duplicates_by_default(self):
        queryset = _StubMapQuerySet([_StubMapObject('duplicate'), _StubMapObject('duplicate')])

        with self.assertRaisesMessage(ValueError, 'Дублирующийся ключ duplicate'):
            MapQuerySet.get_map(queryset)

    def test_get_map_can_keep_last_duplicate_for_legacy_callers(self):
        first_obj = _StubMapObject('duplicate')
        second_obj = _StubMapObject('duplicate')
        queryset = _StubMapQuerySet([first_obj, second_obj])

        result = MapQuerySet.get_map(queryset, strict=False)

        self.assertIs(result['duplicate'], second_obj)


class FieldValidatorSerializationTests(SimpleTestCase):
    def test_inn_field_deduplicates_equivalent_validators(self):
        """Проверяет, что INNField сериализует миграции без дублей одинаковых валидаторов."""

        field = INNField(validators=[INNValidator(), INNValidator()])

        validators = field.deconstruct()[3]['validators']

        self.assertEqual(len(validators), second=1)
        self.assertIsInstance(validators[0], INNValidator)

    def test_kpp_field_deduplicates_equivalent_validators(self):
        """Проверяет, что KPPField сериализует миграции без дублей одинаковых валидаторов."""

        field = KPPField(validators=[KPPValidator(), KPPValidator()])

        validators = field.deconstruct()[3]['validators']

        self.assertEqual(len(validators), second=1)
        self.assertIsInstance(validators[0], KPPValidator)

    def test_ogrn_or_ogrnip_field_deduplicates_equivalent_validators(self):
        """Проверяет, что OGRNOrOGRNIPField сериализует миграции без дублей валидаторов."""

        field = OGRNOrOGRNIPField(validators=[OGRNOrOGRNIPValidator(), OGRNOrOGRNIPValidator()])

        validators = field.deconstruct()[3]['validators']

        self.assertEqual(len(validators), second=1)
        self.assertIsInstance(validators[0], OGRNOrOGRNIPValidator)


class CompanyValidatorsTestCase(SimpleTestCase):
    """Тесты валидаторов ИНН, КПП, ОГРН и ОГРНИП"""

    def assert_valid(self, validator, value):
        try:
            validator(value)
        except ValidationError as exc:
            self.fail(f'Значение {value!r} должно быть валидным, но получена ошибка: {exc}')

    def assert_invalid(self, validator, value):
        with self.assertRaises(ValidationError):
            validator(value)

    def test_valid_organization_inn(self):
        """Валидный ИНН юридического лица: 10 цифр"""

        validator = INNValidator()

        self.assert_valid(validator, value='7707083893')

    def test_valid_person_inn(self):
        """Валидный ИНН физлица / ИП: 12 цифр"""

        validator = INNValidator()

        self.assert_valid(validator, value='500100732259')

    def test_invalid_organization_inn_checksum(self):
        """ИНН юрлица с неправильной контрольной цифрой не проходит"""

        validator = INNValidator()

        self.assert_invalid(validator, value='7707083892')

    def test_invalid_person_inn_checksum(self):
        """ИНН физлица с неправильными контрольными цифрами не проходит"""

        validator = INNValidator()

        self.assert_invalid(validator, value='500100732258')

    def test_invalid_inn_length(self):
        """ИНН неверной длины не проходит"""

        validator = INNValidator()

        self.assert_invalid(validator, value='123')
        self.assert_invalid(validator, value='123456789')
        self.assert_invalid(validator, value='12345678901')
        self.assert_invalid(validator, value='1234567890123')

    def test_invalid_inn_only_zeroes(self):
        """ИНН из одних нулей не проходит"""

        validator = INNValidator()

        self.assert_invalid(validator, value='0000000000')
        self.assert_invalid(validator, value='000000000000')

    def test_invalid_inn_with_letters(self):
        """ИНН с буквами не проходит"""

        validator = INNValidator()

        self.assert_invalid(validator, value='770708389A')
        self.assert_invalid(validator, value='50010073225A')

    def test_organization_inn_validator_allows_only_10_digits(self):
        """INNValidator можно ограничить только ИНН юрлица"""

        validator = INNValidator(allowed_lengths=(10,))

        self.assert_valid(validator, value='7707083893')
        self.assert_invalid(validator, value='500100732259')

    def test_person_inn_validator_allows_only_12_digits(self):
        """INNValidator можно ограничить только ИНН физлица / ИП"""

        validator = INNValidator(allowed_lengths=(12,))

        self.assert_valid(validator, value='500100732259')
        self.assert_invalid(validator, value='7707083893')

    def test_valid_kpp_digits_only(self):
        """Валидный КПП только с цифрами"""

        validator = KPPValidator()

        self.assert_valid(validator, value='770701001')

    def test_valid_kpp_with_latin_letters(self):
        """Валидный КПП с латинскими буквами в 5-6 позициях"""

        validator = KPPValidator()

        self.assert_valid(validator, value='7707AB001')
        self.assert_valid(validator, value='7707ab001')

    def test_invalid_kpp_length(self):
        """КПП неверной длины не проходит"""

        validator = KPPValidator()

        self.assert_invalid(validator, value='7707')
        self.assert_invalid(validator, value='7707010011')

    def test_invalid_kpp_with_cyrillic_letters(self):
        """КПП с кириллическими буквами не проходит"""

        validator = KPPValidator()

        self.assert_invalid(validator, value='7707АБ001')

    def test_invalid_kpp_wrong_format(self):
        """КПП неправильного формата не проходит"""

        validator = KPPValidator()

        self.assert_invalid(validator, value='abcdefghi')
        self.assert_invalid(validator, value='7707ABC01')
        self.assert_invalid(validator, value='ABCD01001')

    def test_valid_ogrn(self):
        """Валидный ОГРН"""

        validator = OGRNValidator()

        self.assert_valid(validator, value='1027700132195')

    def test_invalid_ogrn_checksum(self):
        """ОГРН с неправильной контрольной цифрой не проходит"""

        validator = OGRNValidator()

        self.assert_invalid(validator, value='1027700132194')

    def test_invalid_ogrn_length(self):
        """ОГРН неверной длины не проходит"""

        validator = OGRNValidator()

        self.assert_invalid(validator, value='102770013219')
        self.assert_invalid(validator, value='10277001321955')

    def test_invalid_ogrn_only_zeroes(self):
        """ОГРН из одних нулей не проходит"""

        validator = OGRNValidator()

        self.assert_invalid(validator, value='0000000000000')

    def test_valid_ogrnip(self):
        """Валидный ОГРНИП"""

        validator = OGRNIPValidator()

        self.assert_valid(validator, value='304500116000157')

    def test_invalid_ogrnip_checksum(self):
        """ОГРНИП с неправильной контрольной цифрой не проходит"""

        validator = OGRNIPValidator()

        self.assert_invalid(validator, value='304500116000156')

    def test_invalid_ogrnip_length(self):
        """ОГРНИП неверной длины не проходит"""

        validator = OGRNIPValidator()

        self.assert_invalid(validator, value='30450011600015')
        self.assert_invalid(validator, value='3045001160001577')

    def test_invalid_ogrnip_only_zeroes(self):
        """ОГРНИП из одних нулей не проходит"""

        validator = OGRNIPValidator()

        self.assert_invalid(validator, value='000000000000000')

    def test_ogrn_or_ogrnip_accepts_ogrn(self):
        """Универсальный валидатор принимает ОГРН"""

        validator = OGRNOrOGRNIPValidator()

        self.assert_valid(validator, value='1027700132195')

    def test_ogrn_or_ogrnip_accepts_ogrnip(self):
        """Универсальный валидатор принимает ОГРНИП"""

        validator = OGRNOrOGRNIPValidator()

        self.assert_valid(validator, value='304500116000157')

    def test_ogrn_or_ogrnip_rejects_invalid_length(self):
        """Универсальный валидатор отклоняет значения не на 13 и не на 15 цифр"""

        validator = OGRNOrOGRNIPValidator()

        self.assert_invalid(validator, value='123')
        self.assert_invalid(validator, value='123456789012')
        self.assert_invalid(validator, value='12345678901234')

    def test_validators_ignore_empty_values(self):
        """
        Валидаторы пропускают пустые значения

        Обязательность поля должна проверяться не валидатором, а параметрами поля: blank=False / null=False
        """

        validators = [
            INNValidator(),
            KPPValidator(),
            OGRNValidator(),
            OGRNIPValidator(),
            OGRNOrOGRNIPValidator(),
        ]

        for validator in validators:
            self.assert_valid(validator, value=None)
            self.assert_valid(validator, value='')


class FakeRedisLock:
    def __init__(
        self,
        *,
        name: str,
        timeout: int | None = None,
        blocking: bool = False,
        blocking_timeout: int | None = None,
        acquired: bool = True,
        release_raises: bool = False,
    ):
        self.name = name
        self.timeout = timeout
        self.blocking = blocking
        self.blocking_timeout = blocking_timeout
        self.acquired = acquired
        self.release_raises = release_raises

        self.acquire_called = False
        self.release_called = False

    def acquire(self):
        self.acquire_called = True
        return self.acquired

    def release(self):
        self.release_called = True

        if self.release_raises:
            raise RuntimeError('Release failed')


class FakeRedisConnection:
    def __init__(self, *, acquired: bool = True, release_raises: bool = False):
        self.acquired = acquired
        self.release_raises = release_raises

        self.lock_called = False
        self.lock_instance: FakeRedisLock | None = None
        self.lock_kwargs: dict | None = None

    def lock(
        self,
        *,
        name: str,
        timeout: int | None = None,
        blocking: bool = False,
        blocking_timeout: int | None = None,
    ):
        self.lock_called = True
        self.lock_kwargs = {
            'name': name,
            'timeout': timeout,
            'blocking': blocking,
            'blocking_timeout': blocking_timeout,
        }

        self.lock_instance = FakeRedisLock(
            name=name,
            timeout=timeout,
            blocking=blocking,
            blocking_timeout=blocking_timeout,
            acquired=self.acquired,
            release_raises=self.release_raises,
        )

        return self.lock_instance


class RedisLockTestCase(SimpleTestCase):
    """Тесты redis_lock context manager."""

    def test_delete_redis_locks_deletes_only_requested_lock_keys(self):
        redis = Mock()
        redis.delete.return_value = 2

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=redis):
            deleted = delete_redis_locks({'supplier:rossko', 'supplier:autotrade'})

        self.assertEqual(deleted, 2)
        redis.delete.assert_called_once_with('lock:supplier:autotrade', 'lock:supplier:rossko')

    def test_redis_lock_acquires_and_releases_lock(self):
        """Проверяет базовый happy path: Redis lock захватывается и освобождается."""

        fake_redis = FakeRedisConnection()

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis), redis_lock('test'):
            self.assertTrue(fake_redis.lock_instance.acquire_called)

        self.assertTrue(fake_redis.lock_called)
        self.assertTrue(fake_redis.lock_instance.release_called)

    def test_redis_lock_uses_expected_default_lock_key(self):
        """Проверяет дефолтный namespace ключа lock:<key>."""

        fake_redis = FakeRedisConnection()

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis), redis_lock('test'):
            pass

        self.assertEqual(fake_redis.lock_kwargs['name'], second='lock:test')

    def test_redis_lock_uses_custom_key_prefix(self):
        """Проверяет возможность задать свой префикс ключа блокировки."""

        fake_redis = FakeRedisConnection()

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with redis_lock(lock_key='test', key_prefix='custom-lock'):
                pass

        self.assertEqual(fake_redis.lock_kwargs['name'], second='custom-lock:test')

    def test_redis_lock_passes_timeout_blocking_and_blocking_timeout(self):
        """Проверяет передачу timeout, blocking и blocking_timeout в Redis lock."""

        fake_redis = FakeRedisConnection()

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with redis_lock(lock_key='test:sync', timeout=120, blocking=True, blocking_timeout=10):
                pass

        self.assertEqual(fake_redis.lock_kwargs['timeout'], second=120)
        self.assertTrue(fake_redis.lock_kwargs['blocking'])
        self.assertEqual(fake_redis.lock_kwargs['blocking_timeout'], second=10)

    def test_redis_lock_uses_selected_redis_alias(self):
        """Проверяет, что redis_lock подключается к указанному Redis alias."""

        fake_redis = FakeRedisConnection()

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis) as mocked:
            with redis_lock(lock_key='test:sync', redis_alias='locks'):
                pass

        mocked.assert_called_once_with('locks')

    def test_redis_lock_raises_when_lock_not_acquired(self):
        """Проверяет ошибку и отсутствие release, если блокировку не удалось получить."""

        fake_redis = FakeRedisConnection(acquired=False)

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with self.assertRaises(LockNotAcquiredError) as context:
                with redis_lock('test'):
                    pass

        self.assertIn(member='Could not acquire lock: lock:test', container=str(context.exception))
        self.assertTrue(fake_redis.lock_instance.acquire_called)
        self.assertFalse(fake_redis.lock_instance.release_called)

    def test_redis_lock_releases_lock_when_inner_code_raises(self):
        """Проверяет освобождение блокировки при исключении внутри protected block."""

        fake_redis = FakeRedisConnection()

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with self.assertRaises(ValueError):
                with redis_lock('test'):
                    raise ValueError('Failed')

        self.assertTrue(fake_redis.lock_instance.acquire_called)
        self.assertTrue(fake_redis.lock_instance.release_called)

    def test_redis_lock_logs_release_error(self):
        """Проверяет, что ошибка release логируется и не маскирует основной поток."""

        fake_redis = FakeRedisConnection(release_raises=True)

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with self.assertLogs(LOCKS_MODULE_PATH, level='ERROR') as logs:
                with redis_lock('test'):
                    pass

        self.assertTrue(fake_redis.lock_instance.acquire_called)
        self.assertTrue(fake_redis.lock_instance.release_called)
        self.assertTrue(any('Could not release Redis lock: lock:test' in message for message in logs.output))


class RedisLockDecoratorTestCase(SimpleTestCase):
    """Тесты with_redis_lock decorator."""

    def test_with_redis_lock_runs_wrapped_function(self):
        """Проверяет, что декоратор выполняет функцию внутри Redis lock."""

        fake_redis = FakeRedisConnection()
        calls = []

        @with_redis_lock('test:sync')
        def sync_suppliers():
            calls.append('called')
            return 'ok'

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            result = sync_suppliers()

        self.assertEqual(result, second='ok')
        self.assertEqual(calls, second=['called'])
        self.assertTrue(fake_redis.lock_instance.acquire_called)
        self.assertTrue(fake_redis.lock_instance.release_called)
        self.assertEqual(fake_redis.lock_kwargs['name'], second='lock:test:sync')

    def test_with_redis_lock_passes_arguments_to_wrapped_function(self):
        """Проверяет, что декоратор не теряет args и kwargs исходной функции."""

        fake_redis = FakeRedisConnection()

        @with_redis_lock('test:sync')
        def sync_supplier(supplier_id: int, force: bool = False):
            return {
                'supplier_id': supplier_id,
                'force': force,
            }

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            result = sync_supplier(supplier_id=123, force=True)

        self.assertEqual(result, second={'supplier_id': 123, 'force': True})
        self.assertTrue(fake_redis.lock_instance.release_called)

    def test_with_redis_lock_preserves_function_metadata(self):
        """Проверяет сохранение имени и docstring через functools.wraps."""

        @with_redis_lock('test:sync')
        def sync_suppliers():
            """Sync suppliers docstring."""
            return 'ok'

        self.assertEqual(sync_suppliers.__name__, 'sync_suppliers')
        self.assertEqual(sync_suppliers.__doc__, 'Sync suppliers docstring.')

    def test_with_redis_lock_does_not_call_function_when_lock_not_acquired(self):
        """Проверяет, что функция не вызывается, если Redis lock не получен."""

        fake_redis = FakeRedisConnection(acquired=False)
        calls = []

        @with_redis_lock('test:sync')
        def sync_suppliers():
            calls.append('called')

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with self.assertRaises(LockNotAcquiredError):
                sync_suppliers()

        self.assertEqual(calls, second=[])
        self.assertTrue(fake_redis.lock_instance.acquire_called)
        self.assertFalse(fake_redis.lock_instance.release_called)

    def test_with_redis_lock_passes_lock_options(self):
        """Проверяет передачу настроек блокировки из декоратора в Redis lock."""

        fake_redis = FakeRedisConnection()

        @with_redis_lock(lock_key='test:sync', timeout=300, blocking=True, blocking_timeout=15)
        def sync_suppliers():
            return 'ok'

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            sync_suppliers()

        self.assertEqual(fake_redis.lock_kwargs['timeout'], second=300)
        self.assertTrue(fake_redis.lock_kwargs['blocking'])
        self.assertEqual(fake_redis.lock_kwargs['blocking_timeout'], second=15)


class DynamicRedisLockDecoratorTestCase(SimpleTestCase):
    """Тесты with_dynamic_redis_lock decorator."""

    def test_with_dynamic_redis_lock_builds_key_from_args(self):
        """Проверяет построение ключа блокировки из позиционных аргументов."""

        fake_redis = FakeRedisConnection()

        @with_dynamic_redis_lock(
            lambda supplier_id: f'test:sync:{supplier_id}',
            timeout=300,
        )
        def sync_supplier(supplier_id: int):
            return supplier_id

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            result = sync_supplier(123)

        self.assertEqual(result, second=123)
        self.assertEqual(fake_redis.lock_kwargs['name'], second='lock:test:sync:123')
        self.assertEqual(fake_redis.lock_kwargs['timeout'], second=300)
        self.assertTrue(fake_redis.lock_instance.release_called)

    def test_with_dynamic_redis_lock_builds_key_from_kwargs(self):
        """Проверяет построение ключа блокировки из именованных аргументов."""

        fake_redis = FakeRedisConnection()

        @with_dynamic_redis_lock(
            lambda supplier_id, force=False: f'test:sync:{supplier_id}:force:{int(force)}',
        )
        def sync_supplier(supplier_id: int, force: bool = False):
            return {'supplier_id': supplier_id, 'force': force}

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            result = sync_supplier(supplier_id=123, force=True)

        self.assertEqual(result, second={'supplier_id': 123, 'force': True})
        self.assertEqual(fake_redis.lock_kwargs['name'], second='lock:test:sync:123:force:1')
        self.assertTrue(fake_redis.lock_instance.release_called)

    def test_with_dynamic_redis_lock_does_not_call_function_when_lock_not_acquired(self):
        """Проверяет, что dynamic-декоратор не вызывает функцию без полученной блокировки."""

        fake_redis = FakeRedisConnection(acquired=False)
        calls = []

        @with_dynamic_redis_lock(lambda supplier_id: f'test:sync:{supplier_id}')
        def sync_supplier(supplier_id: int):
            calls.append(supplier_id)

        with patch(f'{LOCKS_MODULE_PATH}.get_redis_connection', return_value=fake_redis):
            with self.assertRaises(LockNotAcquiredError):
                sync_supplier(123)

        self.assertEqual(calls, second=[])
        self.assertEqual(fake_redis.lock_kwargs['name'], second='lock:test:sync:123')
        self.assertTrue(fake_redis.lock_instance.acquire_called)
        self.assertFalse(fake_redis.lock_instance.release_called)

    def test_with_dynamic_redis_lock_preserves_function_metadata(self):
        """Проверяет сохранение метаданных функции в dynamic-декораторе."""

        @with_dynamic_redis_lock(lambda supplier_id: f'test:sync:{supplier_id}')
        def sync_supplier(supplier_id: int):
            """Sync one supplier docstring"""
            return supplier_id

        self.assertEqual(sync_supplier.__name__, second='sync_supplier')
        self.assertEqual(sync_supplier.__doc__, second='Sync one supplier docstring')
