from unittest.mock import patch

from django.test import SimpleTestCase

from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from utils.browser import BrowserServiceError
from suppliers.rossko.session import RosskoBrowserSession, get_rossko_browser_session


class RosskoSessionRetryTests(SimpleTestCase):
    def timeout_error(self):
        error = BrowserServiceError('Ошибка Playwright: Page.goto: Timeout 30000ms exceeded')
        error.__cause__ = PlaywrightTimeoutError('Page.goto: Timeout 30000ms exceeded')
        return error

    @patch('suppliers.rossko.session.cache')
    @patch('suppliers.rossko.session.sleep')
    @patch('suppliers.rossko.session._fetch_rossko_browser_session')
    def test_timeout_then_success_is_cached(self, fetch, sleep, cache):
        session = RosskoBrowserSession([], 'test')
        fetch.side_effect = [self.timeout_error(), self.timeout_error(), session]

        self.assertEqual(get_rossko_browser_session(force_refresh=True), session)

        self.assertEqual(fetch.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10])
        cache.set.assert_called_once()

    @patch('suppliers.rossko.session.cache')
    @patch('suppliers.rossko.session.sleep')
    @patch('suppliers.rossko.session._fetch_rossko_browser_session')
    def test_timeouts_stop_after_three_attempts(self, fetch, sleep, cache):
        error = self.timeout_error()
        fetch.side_effect = error

        with self.assertRaises(BrowserServiceError) as raised:
            get_rossko_browser_session(force_refresh=True)

        self.assertIs(raised.exception, error)
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(sleep.call_count, 2)
        cache.set.assert_not_called()

    @patch('suppliers.rossko.session.cache')
    @patch('suppliers.rossko.session.sleep')
    @patch('suppliers.rossko.session._fetch_rossko_browser_session')
    def test_other_errors_are_not_retried(self, fetch, sleep, cache):
        for error in (BrowserServiceError('Invalid configuration'), ValueError('Invalid domain')):
            with self.subTest(error=error):
                fetch.reset_mock()
                fetch.side_effect = error
                with self.assertRaises(type(error)):
                    get_rossko_browser_session(force_refresh=True)
                fetch.assert_called_once()
        sleep.assert_not_called()
        cache.set.assert_not_called()

    @patch('suppliers.rossko.session.cache')
    @patch('suppliers.rossko.session._fetch_rossko_browser_session')
    def test_cached_session_does_not_open_browser(self, fetch, cache):
        cache.get.return_value = {'cookies': [], 'user_agent': 'cached'}

        self.assertEqual(get_rossko_browser_session().user_agent, 'cached')
        fetch.assert_not_called()
