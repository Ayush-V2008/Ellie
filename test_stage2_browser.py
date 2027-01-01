import unittest
from unittest.mock import patch

import browser_control


class BrowserControlTests(unittest.TestCase):
    def test_search_site_engines_build_encoded_urls(self):
        expected = {
            "default": "https://www.google.com/search?q=hello+world",
            "google": "https://www.google.com/search?q=hello+world",
            "brave": "https://search.brave.com/search?q=hello+world",
        }
        for engine, url in expected.items():
            with self.subTest(engine=engine):
                with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                    msg, ok = browser_control.search_site("hello world", engine=engine)
                self.assertTrue(ok)
                open_fn.assert_called_once_with(url, new=2)
                self.assertIn("Searching", msg)

    def test_search_site_rejects_empty_unknown_engine_and_long_query(self):
        with patch.object(browser_control.webbrowser, "open") as open_fn:
            self.assertFalse(browser_control.search_site("   ")[1])
            self.assertFalse(browser_control.search_site("cats", "duckduckgo")[1])
            self.assertFalse(browser_control.search_site("x" * 301)[1])
        open_fn.assert_not_called()

    def test_search_site_reports_browser_failure(self):
        with patch.object(browser_control.webbrowser, "open", return_value=False):
            msg, ok = browser_control.search_site("cats", "brave")
        self.assertFalse(ok)
        self.assertIn("couldn't open", msg.lower())

    def test_open_url_allows_http_and_https(self):
        for url in ("https://example.com/a?b=1", "http://example.com"):
            with self.subTest(url=url):
                with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                    msg, ok = browser_control.open_url(url)
                self.assertTrue(ok)
                open_fn.assert_called_once_with(url, new=2)
                self.assertIn("Opened", msg)

    def test_open_url_rejects_dangerous_schemes_and_bad_urls(self):
        bad = [
            "javascript:alert(1)",
            "file:///C:/Windows/System32/",
            "data:text/html,<script>alert(1)</script>",
            "vbscript:msgbox(1)",
            "ftp://example.com/file",
            "https://",
            "https://example.com/has space",
            "",
            "https://example.com/\ncalc",
        ]
        with patch.object(browser_control.webbrowser, "open") as open_fn:
            for url in bad:
                with self.subTest(url=url):
                    _msg, ok = browser_control.open_url(url)
                    self.assertFalse(ok)
        open_fn.assert_not_called()

    def test_validate_url_is_explicit(self):
        self.assertTrue(browser_control.validate_url("https://example.com")[0])
        self.assertFalse(browser_control.validate_url("javascript:void(0)")[0])


if __name__ == "__main__":
    unittest.main()
