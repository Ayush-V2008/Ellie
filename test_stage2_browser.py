import unittest
from unittest.mock import patch

import browser_control


class BrowserControlTests(unittest.TestCase):
    def test_search_site_engines_build_encoded_urls(self):
        expected = {
            "default": "https://www.google.com/search?q=hello+world",
            "google": "https://www.google.com/search?q=hello+world",
            "brave": "https://search.brave.com/search?q=hello+world",
            "duckduckgo": "https://duckduckgo.com/?q=hello+world",
            "ddg": "https://duckduckgo.com/?q=hello+world",
        }
        for engine, url in expected.items():
            with self.subTest(engine=engine):
                with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": "google"}):
                    with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                        msg, ok = browser_control.search_site("hello world", engine=engine)
                self.assertTrue(ok)
                open_fn.assert_called_once_with(url, new=2)
                self.assertIn("Searching", msg)

    def test_search_site_rejects_empty_unknown_engine_and_long_query(self):
        with patch.object(browser_control.webbrowser, "open") as open_fn:
            self.assertFalse(browser_control.search_site("   ")[1])
            self.assertFalse(browser_control.search_site("cats", "bing")[1])
            self.assertFalse(browser_control.search_site("x" * 301)[1])
        open_fn.assert_not_called()

    def test_default_falls_back_to_configured_default_engine(self):
        with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": "brave"}):
            url, error = browser_control.build_search_url("hello world", "default")
        self.assertEqual(error, "")
        self.assertEqual(url, "https://search.brave.com/search?q=hello+world")
        with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": "duckduckgo"}):
            with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                msg, ok = browser_control.search_site("hello world")
        self.assertTrue(ok)
        open_fn.assert_called_once_with("https://duckduckgo.com/?q=hello+world", new=2)
        self.assertIn("DuckDuckGo", msg)

    def test_default_and_browser_aliases_honor_env_and_fallback_when_unset(self):
        with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": "brave"}):
            for engine in ("default", "browser"):
                with self.subTest(engine=engine):
                    with patch.object(browser_control.webbrowser, "open", return_value=True) as open_fn:
                        _msg, ok = browser_control.search_site("hello world", engine=engine)
                    self.assertTrue(ok)
                    open_fn.assert_called_once_with(
                        "https://search.brave.com/search?q=hello+world", new=2
                    )
        with patch.dict("os.environ", {}, clear=False):
            import os

            os.environ.pop("ELLIE_DEFAULT_SEARCH_ENGINE", None)
            url, error = browser_control.build_search_url("hello world", "default")
        self.assertEqual(error, "")
        self.assertEqual(url, "https://www.google.com/search?q=hello+world")

    def test_unknown_env_engine_falls_back_to_google(self):
        with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": "bing"}):
            with self.assertLogs("browser_control", level="WARNING") as logs:
                url, error = browser_control.build_search_url("hello world", "default")
        self.assertEqual(error, "")
        self.assertEqual(url, "https://www.google.com/search?q=hello+world")
        self.assertTrue(
            any("ELLIE_DEFAULT_SEARCH_ENGINE" in line and "falling back" in line for line in logs.output),
            logs.output,
        )

    def test_mixed_case_engine_aliases_resolve(self):
        cases = {
            " Brave ": "https://search.brave.com/search?q=cats",
            "Google": "https://www.google.com/search?q=cats",
            "DDG": "https://duckduckgo.com/?q=cats",
            " Duck Duck Go ": "https://duckduckgo.com/?q=cats",
            "BRAVE SEARCH": "https://search.brave.com/search?q=cats",
        }
        for engine, expected in cases.items():
            with self.subTest(engine=engine):
                url, error = browser_control.build_search_url("cats", engine)
                self.assertEqual(error, "")
                self.assertEqual(url, expected)

    def test_env_default_engine_normalizes_whitespace_and_case(self):
        cases = {
            " Brave ": "https://search.brave.com/search?q=cats",
            " DDG ": "https://duckduckgo.com/?q=cats",
            "GOOGLE": "https://www.google.com/search?q=cats",
        }
        for value, expected in cases.items():
            with self.subTest(value=value):
                with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": value}):
                    url, error = browser_control.build_search_url("cats", "default")
                self.assertEqual(error, "")
                self.assertEqual(url, expected)

    def test_explicit_engine_aliases_ignore_env_default(self):
        with patch.dict("os.environ", {"ELLIE_DEFAULT_SEARCH_ENGINE": " DDG "}):
            google_url, _ = browser_control.build_search_url("cats", "Google")
            ddg_url, _ = browser_control.build_search_url("cats", "DDG")
        self.assertEqual(google_url, "https://www.google.com/search?q=cats")
        self.assertEqual(ddg_url, "https://duckduckgo.com/?q=cats")

    def test_launch_browser_rejects_non_http(self):
        with patch.object(browser_control.webbrowser, "open") as open_fn:
            for url in ("javascript:alert(1)", "file:///C:/Windows/win.ini"):
                opened, _reason = browser_control.launch_browser(url)
                self.assertFalse(opened)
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
