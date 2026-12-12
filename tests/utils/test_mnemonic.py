from unittest.mock import patch

from django.test import SimpleTestCase

from utils.mnemonic import PATTERNS, format_numeric_code, generate_easy_numeric_code, generate_random_numeric_code


class NumericCodeTests(SimpleTestCase):
    def test_random_code_preserves_leading_zeroes(self):
        for number, expected in ((0, '0000'), (7, '0007'), (9999, '9999')):
            with self.subTest(number=number), patch('utils.mnemonic.secrets.randbelow', return_value=number) as random:
                self.assertEqual(generate_random_numeric_code(), expected)
                random.assert_called_once_with(10000)

    def test_mnemonic_patterns_keep_original_format(self):
        for pattern in PATTERNS:
            with self.subTest(pattern=pattern), patch('utils.mnemonic.secrets.choice', return_value=pattern):
                self.assertRegex(generate_easy_numeric_code(), r'^[0-9]{3}-[0-9]{3}$')

    def test_six_digit_format(self):
        self.assertEqual(format_numeric_code('012345'), '012-345')
