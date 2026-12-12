from unittest.mock import patch

from django.test import SimpleTestCase
from django.core.checks import run_checks

from etl.wrapper import flow, ETLWrapper


class ETLCheckTests(SimpleTestCase):
    def test_check_reports_undocumented_inherited_flow(self):
        class BaseETL(ETLWrapper):
            @flow(1)
            def missing(self, items):
                return items

            @flow(2)
            def documented(self, items):
                """Документированный этап"""
                return items

        class RegisteredETL(BaseETL):
            pass

        with patch('etl.checks.get_registered_etls', return_value={'example': RegisteredETL}):
            errors = [error for error in run_checks() if error.id == 'etl.E001']

        self.assertEqual(len(errors), 1)
        self.assertIs(errors[0].obj, RegisteredETL)
        self.assertIn('#1 missing', errors[0].msg)
        self.assertIn('example', errors[0].msg)

    def test_registered_etls_have_documented_flows(self):
        self.assertFalse([error for error in run_checks() if error.id == 'etl.E001'])
