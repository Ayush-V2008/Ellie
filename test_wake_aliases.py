"""CPU-only tests for strict wake alias prefix parsing."""

from __future__ import annotations

import unittest

from wake_aliases import parse_wake_alias


class WakeAliasTests(unittest.TestCase):
    def test_all_introducers_accept_each_alias_and_strip_the_prefix(self):
        introducers = ("okay", "ok", "hey", "hi")
        aliases = ("ellie", "ellei", "elly", "elli", "ely", "elie", "ali", "ally", "allie")
        for introducer in introducers:
            for alias in aliases:
                with self.subTest(introducer=introducer, alias=alias):
                    self.assertEqual(
                        parse_wake_alias(f"{introducer} {alias}"),
                        (f"{introducer} {alias}", ""),
                    )
                    self.assertEqual(
                        parse_wake_alias(f"{introducer} {alias}, open settings"),
                        (f"{introducer} {alias}", "open settings"),
                    )

    def test_name_only_aliases_accept_a_command_or_open_listen(self):
        aliases = ("ellie", "ellei", "elly", "elli", "ely", "elie")
        for alias in aliases:
            with self.subTest(alias=alias):
                self.assertEqual(parse_wake_alias(f"{alias} open settings"), (alias, "open settings"))
                self.assertEqual(parse_wake_alias(alias), (alias, ""))

    def test_ali_ally_and_allie_are_not_name_only(self):
        for alias in ("ali", "ally", "allie"):
            with self.subTest(alias=alias):
                self.assertEqual(parse_wake_alias(alias), (None, alias))
                self.assertEqual(parse_wake_alias(f"{alias} said"), (None, f"{alias} said"))

    def test_mid_sentence_alias_and_normal_speech_are_ignored(self):
        for text in ("tell ellie later", "normal speech", "ali said"):
            with self.subTest(text=text):
                self.assertEqual(parse_wake_alias(text), (None, text))


if __name__ == "__main__":
    unittest.main()
