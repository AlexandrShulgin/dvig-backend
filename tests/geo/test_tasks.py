from types import SimpleNamespace
from pathlib import Path
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from geo.tasks import update_geoip_databases


@override_settings(GEOIPUPDATE_ENABLED=True, GEOIPUPDATE_LICENSE_KEY='test-secret')
class GeoIPUpdateTests(SimpleTestCase):
    @patch('geo.tasks.get_geoip2')
    @patch('geo.tasks._build_geoipupdate_config', return_value='test-config')
    @patch('geo.tasks.subprocess.run')
    def test_failure_contains_redacted_diagnostic_and_removes_config(self, run, config, reload):
        run.return_value = SimpleNamespace(returncode=1, stdout='', stderr='Unauthorized: test-secret')
        with self.assertLogs('geo.tasks', level='WARNING') as logs:
            with self.assertRaisesRegex(RuntimeError, 'Unauthorized: <redacted>') as raised:
                update_geoip_databases()
        self.assertNotIn('test-secret', str(raised.exception))
        self.assertNotIn('test-secret', str(logs.output))
        self.assertFalse(Path(run.call_args.args[0][2]).exists())
        reload.assert_not_called()
