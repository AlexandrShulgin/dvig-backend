from decimal import Decimal
from unittest.mock import patch, MagicMock

from django.test import TestCase, SimpleTestCase, override_settings

from utils.dict import dict_cleaner
from utils.browser import browser_page, fetch_browser_html, BrowserServiceError
from utils.hashing import get_hash
from utils.passwords import generate_password, PASSWORD_ALPHABET
from utils.conversions import (
    cm_to_m,
    m_to_cm,
    m_to_mm,
    mm_to_m,
    cm_to_mm,
    mm_to_cm,
    bar_to_kpa,
    kpa_to_bar,
    grams_to_kg,
    kg_to_grams,
    convert_length,
    convert_volume,
    cubic_cm_to_liters,
    cubic_mm_to_liters,
    liters_to_cubic_cm,
    liters_to_cubic_mm,
    cubic_mm_to_cubic_cm,
    celsius_to_fahrenheit,
    fahrenheit_to_celsius,
    liters_to_milliliters,
    milliliters_to_liters,
    cubic_meters_to_liters,
    liters_to_cubic_meters,
    cubic_cm_to_cubic_meters,
    cubic_meters_to_cubic_cm,
    cubic_meters_to_cubic_mm,
    cubic_mm_to_cubic_meters,
    calculate_volume_from_dimensions,
)


class BrowserTestCase(SimpleTestCase):
    @override_settings(PLAYWRIGHT_WS_URL='ws://camoufox:1234/dvig', PLAYWRIGHT_TIMEOUT_MS=1234)
    @patch('utils.browser._get_playwright_api')
    def test_fetch_browser_html_uses_configured_ws_url(self, get_playwright_api_mock):
        sync_playwright_mock = MagicMock()
        get_playwright_api_mock.return_value = (RuntimeError, sync_playwright_mock)
        playwright = sync_playwright_mock.return_value.__enter__.return_value
        browser = playwright.firefox.connect.return_value
        context = browser.new_context.return_value
        page = context.new_page.return_value
        page.content.return_value = '<html></html>'

        result = fetch_browser_html('https://example.test/', wait_until='load')

        self.assertEqual(result, '<html></html>')
        playwright.firefox.connect.assert_called_once_with('ws://camoufox:1234/dvig', timeout=1234)
        page.goto.assert_called_once_with('https://example.test/', wait_until='load', timeout=1234)
        context.close.assert_called_once()
        browser.close.assert_called_once()

    @override_settings(PLAYWRIGHT_WS_URL='camoufox:1234')
    def test_browser_page_rejects_invalid_ws_url(self):
        with self.assertRaisesMessage(BrowserServiceError, 'PLAYWRIGHT_WS_URL'):
            with browser_page():
                pass


class PasswordTestCase(TestCase):
    def test_generate_password_uses_requested_length_and_alphabet(self):
        password = generate_password(16)

        self.assertEqual(len(password), 16)
        self.assertLessEqual(set(password), set(PASSWORD_ALPHABET))

    def test_generate_password_rejects_short_length(self):
        with self.assertRaises(ValueError):
            generate_password(7)


class ConversionTestCase(TestCase):
    """Тесты конвертации длины и объема."""

    def test_length_conversions(self):
        """Проверяет прямые конвертации между мм, см и м с Decimal-результатом."""

        self.assertEqual(mm_to_cm(123), Decimal('12.3'))
        self.assertEqual(cm_to_mm('12.3'), Decimal(123))
        self.assertEqual(mm_to_m(1500), Decimal('1.5'))
        self.assertEqual(m_to_mm(Decimal('1.5')), Decimal(1500))
        self.assertEqual(cm_to_m(250), Decimal('2.5'))
        self.assertEqual(m_to_cm(2), Decimal(200))

    def test_generic_length_conversion_accepts_aliases(self):
        """Проверяет общий convert_length и поддержку алиасов единиц измерения."""

        self.assertEqual(convert_length(1000, 'MM', 'meter'), Decimal(1))

    def test_volume_conversions(self):
        """Проверяет прямые конвертации между кубическими единицами и литрами."""

        self.assertEqual(cubic_mm_to_cubic_cm(1000), Decimal(1))
        self.assertEqual(cubic_mm_to_liters(1_000_000), Decimal(1))
        self.assertEqual(cubic_cm_to_liters(2500), Decimal('2.5'))
        self.assertEqual(milliliters_to_liters(2500), Decimal('2.5'))
        self.assertEqual(liters_to_milliliters('2.5'), Decimal(2500))
        self.assertEqual(liters_to_cubic_mm('2.5'), Decimal(2500000))
        self.assertEqual(liters_to_cubic_cm('2.5'), Decimal(2500))
        self.assertEqual(cubic_mm_to_cubic_meters(1_000_000_000), Decimal(1))
        self.assertEqual(cubic_meters_to_cubic_mm(Decimal('1.5')), Decimal(1500000000))
        self.assertEqual(cubic_cm_to_cubic_meters(1_000_000), Decimal(1))
        self.assertEqual(cubic_meters_to_cubic_cm(Decimal('1.5')), Decimal(1500000))
        self.assertEqual(cubic_meters_to_liters(1), Decimal(1000))
        self.assertEqual(liters_to_cubic_meters(2500), Decimal('2.5'))

    def test_weight_conversions(self):
        """Проверяет прямые конвертации веса."""

        self.assertEqual(grams_to_kg(1500), Decimal('1.5'))
        self.assertEqual(grams_to_kg('250'), Decimal('0.25'))
        self.assertEqual(kg_to_grams(Decimal('1.5')), Decimal(1500))

    def test_pressure_conversions(self):
        """Проверяет прямые конвертации давления."""

        self.assertEqual(bar_to_kpa('1.5'), Decimal(150))
        self.assertEqual(kpa_to_bar(250), Decimal('2.5'))

    def test_temperature_conversions(self):
        """Проверяет прямые конвертации температуры."""

        self.assertEqual(fahrenheit_to_celsius(32), Decimal(0))
        self.assertEqual(fahrenheit_to_celsius(212), Decimal(100))
        self.assertEqual(celsius_to_fahrenheit(100), Decimal(212))

    def test_generic_volume_conversion_accepts_equivalent_units(self):
        """Проверяет общий convert_volume и эквивалентные обозначения cm3/ml и dm3/l."""

        self.assertEqual(convert_volume(1, 'cm3', 'ml'), Decimal(1))
        self.assertEqual(convert_volume(1, 'dm3', 'l'), Decimal(1))

    def test_calculate_volume_from_dimensions(self):
        """Проверяет расчет объема по габаритам в разных единицах длины."""

        self.assertEqual(
            calculate_volume_from_dimensions(100, 200, 300, length_unit='mm', volume_unit='l'),
            Decimal(6),
        )
        self.assertEqual(
            calculate_volume_from_dimensions(10, 20, 30, length_unit='cm', volume_unit='l'),
            Decimal(6),
        )

    def test_unsupported_unit_raises_value_error(self):
        """Проверяет явную ошибку для неподдерживаемых единиц длины и объема."""

        with self.assertRaisesMessage(ValueError, 'Unsupported unit'):
            convert_length(1, 'inch', 'mm')

        with self.assertRaisesMessage(ValueError, 'Unsupported unit'):
            convert_volume(1, 'gallon', 'l')


class DictCleanerTestCase(TestCase):
    """Тесты для функции dict_cleaner"""

    def test_basic_removal_of_empty_values(self):
        """Тест базового удаления пустых значений"""

        input_dict = {
            'name': 'John',
            'age': None,
            'email': '',
            'tags': [],
            'settings': {},
            'empty_set': set(),
            'active': True,
        }

        result = dict_cleaner(input_dict)

        self.assertEqual(result, second={'name': 'John', 'active': True})
        self.assertNotIn(member='age', container=result)
        self.assertNotIn(member='email', container=result)
        self.assertNotIn(member='tags', container=result)
        self.assertNotIn(member='settings', container=result)
        self.assertNotIn(member='empty_set', container=result)

    def test_removal_of_specific_keys(self):
        """Тест удаления конкретных ключей через keys_to_remove"""

        input_dict = {
            'name': 'John',
            'password': 'secret',
            'token': 'abc123',
            'email': 'john@example.com',
        }

        result = dict_cleaner(input_dict, keys_to_remove=['password', 'token'])

        self.assertEqual(result, second={'name': 'John', 'email': 'john@example.com'})
        self.assertNotIn(member='password', container=result)
        self.assertNotIn(member='token', container=result)

    def test_combination_of_both_rules(self):
        """Тест комбинации удаления пустых значений и конкретных ключей"""

        input_dict = {
            'name': 'John',
            'age': None,
            'password': 'secret',
            'email': '',
            'token': 'abc123',
        }

        result = dict_cleaner(input_dict, keys_to_remove=['password'])

        self.assertEqual(result, second={'name': 'John', 'token': 'abc123'})
        self.assertNotIn(member='age', container=result)  # удалено как пустое
        self.assertNotIn(member='email', container=result)  # удалено как пустое
        self.assertNotIn(member='password', container=result)  # удалено по списку
        self.assertIn('token', container=result)  # осталось

    def test_false_and_zero_are_preserved(self):
        """Тест, что False и 0 не удаляются"""

        input_dict = {'is_active': False, 'balance': 0, 'count': 0.0, 'name': None, 'email': ''}

        result = dict_cleaner(input_dict)

        self.assertEqual(result, second={'is_active': False, 'balance': 0, 'count': 0.0})
        self.assertNotIn(member='name', container=result)
        self.assertNotIn(member='email', container=result)

    def test_empty_dict(self):
        """Тест с пустым словарем"""

        input_dict = {}
        result = dict_cleaner(input_dict)
        self.assertEqual(result, second={})

    def test_all_empty_values(self):
        """Тест когда все значения пустые"""

        input_dict = {'a': None, 'b': '', 'c': [], 'd': {}, 'e': set()}

        result = dict_cleaner(input_dict)
        self.assertEqual(result, second={})

    def test_no_empty_values(self):
        """Тест когда нет пустых значений"""

        input_dict = {
            'name': 'John',
            'age': 30,
            'tags': ['python', 'django'],
            'settings': {'theme': 'dark'},
            'numbers': {1, 2, 3},
        }

        result = dict_cleaner(input_dict)
        self.assertEqual(result, input_dict)  # Все значения должны сохраниться

    def test_nested_structures_are_preserved(self):
        """Тест, что вложенные структуры не считаются пустыми"""

        input_dict = {
            'name': 'John',
            'data': {'nested': None},  # словарь не пустой
            'list': [None, ''],  # список не пустой
            'empty': None,
        }

        result = dict_cleaner(input_dict)

        # Вложенные структуры с пустыми значениями внутри НЕ удаляются
        self.assertIn(member='data', container=result)
        self.assertIn(member='list', container=result)
        self.assertNotIn(member='empty', container=result)
        self.assertEqual(result['data'], second={'nested': None})
        self.assertEqual(result['list'], second=[None, ''])

    def test_returns_new_dict(self):
        """Тест, что возвращается новый словарь, а не изменяется оригинал"""

        input_dict = {'name': 'John', 'age': None}
        result = dict_cleaner(input_dict)

        # Результат должен быть новым словарем
        self.assertIsNot(result, input_dict)
        # Оригинальный словарь не должен измениться
        self.assertEqual(input_dict, second={'name': 'John', 'age': None})

    def test_keys_to_remove_is_none(self):
        """Тест когда keys_to_remove не указан (None)"""

        input_dict = {'name': 'John', 'age': 30}
        result = dict_cleaner(input_dict, keys_to_remove=None)

        self.assertEqual(result, input_dict)

    def test_keys_to_remove_is_empty_list(self):
        """Тест когда keys_to_remove - пустой список"""

        input_dict = {'name': 'John', 'age': 30}
        result = dict_cleaner(input_dict, keys_to_remove=[])

        self.assertEqual(result, input_dict)

    def test_string_with_spaces_not_considered_empty(self):
        """Тест, что строка с пробелами не считается пустой"""

        input_dict = {
            'name': '   ',  # строка с пробелами
            'empty': '',
            'value': 'text',
        }

        result = dict_cleaner(input_dict)

        self.assertEqual(result, second={'name': '   ', 'value': 'text'})
        self.assertIn(member='name', container=result)
        self.assertNotIn(member='empty', container=result)

    def test_false_values_list(self):
        """Тест различных "ложных" значений"""

        input_dict = {
            'zero': 0,
            'zero_float': 0.0,
            'false_bool': False,
            'empty_string': '',
            'none': None,
            'empty_list': [],
            'empty_dict': {},
            'empty_set': set(),
        }

        result = dict_cleaner(input_dict)

        # Должны остаться только 0, 0.0, False
        expected = {'zero': 0, 'zero_float': 0.0, 'false_bool': False}
        self.assertEqual(result, expected)

    def test_with_actual_django_model_data(self):
        """Тест с данными, типичными для Django моделей"""

        input_dict = {
            'id': 1,
            'username': 'john_doe',
            'email': 'john@example.com',
            'password': None,  # пароль обычно не включается
            'last_login': None,  # если пользователь еще не логинился
            'is_active': True,
            'groups': [],  # пустой список групп
            'permissions': set(),  # пустой набор разрешений
            'extra_data': {},  # пустой словарь дополнительных данных
        }

        result = dict_cleaner(input_dict)

        # Должны остаться только непустые значения
        expected = {'id': 1, 'username': 'john_doe', 'email': 'john@example.com', 'is_active': True}
        self.assertEqual(result, expected)

    def test_cleaner_with_complex_removal(self):
        """Тест комплексного сценария"""

        user_data = {
            'id': 123,
            'username': 'testuser',
            'password': 'hashed_password',  # должен быть удален
            'password_confirmation': '',  # должен быть удален (пустой)
            'temporary_token': 'temp123',  # должен быть удален
            'session_data': {},  # должен быть удален (пустой dict)
            'preferences': {'theme': 'dark'},  # должен остаться
            'old_data': None,  # должен быть удален
            'is_active': True,
            'failed_attempts': 0,  # должен остаться (0 не считается пустым)
            'tags': [],  # должен быть удален (пустой список)
        }

        sensitive_keys = ['password', 'temporary_token', 'session_data']
        result = dict_cleaner(user_data, keys_to_remove=sensitive_keys)

        expected = {
            'id': 123,
            'username': 'testuser',
            'preferences': {'theme': 'dark'},
            'is_active': True,
            'failed_attempts': 0,
        }

        self.assertEqual(result, expected)
        self.assertNotIn(member='password', container=result)
        self.assertNotIn(member='password_confirmation', container=result)
        self.assertNotIn(member='temporary_token', container=result)
        self.assertNotIn(member='old_data', container=result)
        self.assertNotIn(member='tags', container=result)


class DictCleanerEdgeCasesTestCase(TestCase):
    """Тесты для крайних случаев функции dict_cleaner"""

    def test_none_as_keys_to_remove(self):
        """Тест когда keys_to_remove содержит None"""

        input_dict = {'name': 'John', 'age': 30}
        result = dict_cleaner(input_dict, keys_to_remove=[None, 'age'])

        # None в списке ключей для удаления должно игнорироваться
        self.assertEqual(result, second={'name': 'John'})

    def test_duplicate_keys_in_removal_list(self):
        """Тест с дублирующимися ключами в списке удаления"""

        input_dict = {'name': 'John', 'age': 30, 'city': 'Moscow'}
        result = dict_cleaner(input_dict, keys_to_remove=['age', 'age', 'age'])

        # Дубликаты не должны вызывать ошибку
        self.assertEqual(result, second={'name': 'John', 'city': 'Moscow'})

    def test_key_not_in_dict(self):
        """Тест когда keys_to_remove содержит ключи, которых нет в словаре"""

        input_dict = {'name': 'John', 'age': 30}
        result = dict_cleaner(input_dict, keys_to_remove=['email', 'phone'])

        # Ключи, которых нет в словаре, должны игнорироваться
        self.assertEqual(result, input_dict)


class HashingTestCase(TestCase):
    """Тесты для функции hashing"""

    def test_basic(self):
        """Проверяет стабильность хеша для словарей и чувствительность к изменению данных."""

        first_hash = get_hash(
            {
                'b': 2,
                'a': {
                    'd': 4,
                    'c': 3,
                },
            }
        )

        second_hash = get_hash(
            {
                'a': {
                    'c': 3,
                    'd': 4,
                },
                'b': 2,
            }
        )

        self.assertEqual(first_hash, second=second_hash)
        self.assertNotEqual(get_hash([1, 2, 3, 4, 5]), second=get_hash([1, 3, 5, 4, 2]))
        self.assertNotEqual(get_hash({'a': 1}), second=get_hash({'a': 2}))
