import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
import control_state
import pc_capabilities
from local_commands import (
    LocalCommandHandler,
    StartMenuIndex,
    UNHANDLED_ACTION_REPLY,
    _flat,
    guard_llm_action_reply,
    reply_claims_action,
)
import speech_to_text


class BrightnessParsingTests(unittest.TestCase):
    def test_brightness_up_down_and_absolute_levels(self):
        self.assertEqual(LocalCommandHandler._brightness_intent(_flat("brightness up")), ("up", None))
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("increase brightness")),
            ("up", None),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("brightness badhao")),
            ("up", None),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("brightness kam karo")),
            ("down", None),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("Hey Ellie, please set brightness to 45 percent")),
            ("set", 45),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("set brightness to 0")),
            ("set", 0),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("set brightness to 100")),
            ("set", 100),
        )
        self.assertIsNone(LocalCommandHandler._brightness_intent(_flat("set brightness to 110")))
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("please increase brightness to 45")),
            ("set", 45),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("my brightness 45 please")),
            ("set", 45),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("please increase brightness")),
            ("up", None),
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("please decrease brightness")),
            ("down", None),
        )
        self.assertIsNone(LocalCommandHandler._brightness_intent(_flat("increase")))
        self.assertIsNone(LocalCommandHandler._brightness_intent(_flat("increase my volume")))


class VolumeParsingTests(unittest.TestCase):
    def test_volume_number_and_relative_intents(self):
        self.assertEqual(
            LocalCommandHandler._volume_intent(_flat("please set my volume to 45 percent")),
            "set:45",
        )
        self.assertEqual(
            LocalCommandHandler._volume_intent(_flat("increase the volume")),
            "up",
        )
        self.assertEqual(
            LocalCommandHandler._volume_intent(_flat("please decrease my volume")),
            "down",
        )
        self.assertEqual(
            LocalCommandHandler._volume_intent(_flat("volume 100")),
            "set:100",
        )
        self.assertEqual(
            LocalCommandHandler._volume_intent(_flat("increase my volume")),
            "up",
        )
        self.assertEqual(
            LocalCommandHandler._brightness_intent(_flat("increase my brightness to 50")),
            ("set", 50),
        )
        self.assertIsNone(LocalCommandHandler._volume_intent(_flat("increase")))


class MediaParsingTests(unittest.TestCase):
    def test_media_phrases_and_non_collisions(self):
        expected = {
            "play": "play",
            "pause": "pause",
            "play pause": "play_pause",
            "next song": "next",
            "next track": "next",
            "previous song": "previous",
            "previous track": "previous",
            "stop music": "stop",
            "gaana chalao": "play",
            "agla gaana": "next",
            "pichla gaana": "previous",
            "music band karo": "stop",
        }
        for phrase, action in expected.items():
            with self.subTest(phrase=phrase):
                self.assertEqual(LocalCommandHandler._media_intent(_flat(phrase)), action)

        self.assertIsNone(LocalCommandHandler._media_intent(_flat("stop")))
        self.assertIsNone(LocalCommandHandler._media_intent(_flat("play lo fi music on youtube")))
        self.assertEqual(
            LocalCommandHandler._youtube_query("play lo fi music on youtube"),
            "lo fi music",
        )


class TimerParsingTests(unittest.TestCase):
    def test_timer_durations_and_hindi_forms(self):
        expected = {
            "set timer for 5 seconds": ("set", 5, "5 seconds"),
            "set a timer for 2 minutes": ("set", 120, "2 minutes"),
            "timer for 1 hour": ("set", 3600, "1 hour"),
            "3 minute ka timer laga do": ("set", 180, "3 minutes"),
            "timer 2 ghante ke liye set karo": ("set", 7200, "2 hours"),
        }
        for phrase, intent in expected.items():
            with self.subTest(phrase=phrase):
                self.assertEqual(LocalCommandHandler._timer_intent(_flat(phrase)), intent)

    def test_timer_cancel_and_remaining_phrases(self):
        self.assertEqual(
            LocalCommandHandler._timer_intent(_flat("Hey Ellie, please cancel timer")),
            ("cancel", None, None),
        )
        self.assertEqual(
            LocalCommandHandler._timer_intent(_flat("timer rok do")),
            ("cancel", None, None),
        )
        self.assertEqual(
            LocalCommandHandler._timer_intent(_flat("how much time is left")),
            ("remaining", None, None),
        )
        self.assertEqual(
            LocalCommandHandler._timer_intent(_flat("timer mein kitna time baaki hai")),
            ("remaining", None, None),
        )


class AppMatcherTests(unittest.TestCase):
    def setUp(self):
        self.handler = LocalCommandHandler(start_menu=StartMenuIndex(roots=[]))

    def test_misheard_brave_resolves_with_alias_map(self):
        for heard in ("brief", "breathe", "breathing", "grave"):
            with self.subTest(heard=heard):
                self.assertEqual(self.handler._match_target(f"open {heard}", close=False), heard)
                with self.assertLogs("local_commands", level="INFO") as logs:
                    resolved = self.handler.resolve_app(heard)
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved.display_name, "Brave")
                self.assertEqual(resolved.common.key, "brave")
                self.assertGreaterEqual(resolved.score, 0.6)
                self.assertTrue(any("App match:" in line and "'Brave'" in line for line in logs.output))

    def test_fuzzy_sequence_matcher_accepts_threshold_060(self):
        # "brve" has no alias; SequenceMatcher("brve", "brave") >= 0.6.
        resolved = self.handler.resolve_app("brve")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.display_name, "Brave")
        self.assertGreaterEqual(resolved.score, 0.6)

    def test_vs_code_and_code_aliases(self):
        for phrase in ("vs code", "vs code editor", "code"):
            with self.subTest(phrase=phrase):
                resolved = self.handler.resolve_app(phrase)
                self.assertIsNotNone(resolved)
                self.assertEqual(resolved.common.key, "vscode")

    def test_unknown_app_below_threshold_is_rejected(self):
        self.assertIsNone(self.handler.resolve_app("zzqxwv"))

    def test_resolve_discovers_blender_and_whatsapp_with_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Blender.lnk").write_text("", encoding="utf-8")
            (root / "WhatsApp.url").write_text("", encoding="utf-8")
            (root / "Notepad++.lnk").write_text("", encoding="utf-8")
            index = StartMenuIndex(
                roots=[root],
                start_apps_provider=lambda: [
                    ("Blender 5.3.1.0", "BlenderFoundation.Blender_ppwjx1n5r4v9t!BLENDER"),
                    ("Blender", "Blender"),
                    ("WhatsApp", "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"),
                    ("WhatsApp", "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App"),
                ],
            )
            # Blender duplicates (versioned + plain + .lnk) collapse to one entry.
            self.assertEqual(len(list(index.entries)), 3)
            handler = LocalCommandHandler(start_menu=index)

            blender = handler.resolve_app("blender")
            self.assertIsNotNone(blender)
            self.assertEqual(blender.score, 1.0)
            self.assertEqual(blender.source, "start_apps")
            self.assertEqual(blender.shortcut.app_id, "BlenderFoundation.Blender_ppwjx1n5r4v9t!BLENDER")

            whatsapp = handler.resolve_app("whatsapp")
            self.assertIsNotNone(whatsapp)
            self.assertEqual(whatsapp.score, 1.0)
            self.assertEqual(whatsapp.source, "start_apps")
            self.assertEqual(whatsapp.shortcut.app_id, "5319275A.WhatsAppDesktop_cv1g1gvanyjgm!App")

            notepad = handler.resolve_app("notepad++")
            self.assertIsNotNone(notepad)
            self.assertEqual(notepad.score, 1.0)
            self.assertEqual(notepad.source, "start_menu")
            self.assertEqual(notepad.shortcut.path, root / "Notepad++.lnk")

    def test_exact_name_beats_fuzzy_and_common_paths_resolve(self):
        index = StartMenuIndex(
            roots=[],
            start_apps_provider=lambda: [("Blend", "Blend"), ("Blender", "Blender")],
        )
        handler = LocalCommandHandler(start_menu=index)
        resolved = handler.resolve_app("blender")
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.display_name, "Blender")
        self.assertEqual(resolved.score, 1.0)
        self.assertEqual(resolved.source, "start_apps")

        brave = handler.resolve_app("brave")
        self.assertIsNotNone(brave)
        self.assertEqual(brave.display_name, "Brave")
        self.assertEqual(brave.score, 1.0)
        self.assertEqual(brave.source, "common")

    def test_default_discovery_includes_start_menu_desktop_and_taskbar(self):
        specs = StartMenuIndex._default_root_specs()
        sources = {source for _path, source in specs}
        self.assertIn("start_menu", sources)
        self.assertIn("desktop", sources)
        self.assertIn("taskbar", sources)

    def test_whisper_prompt_starts_with_app_vocabulary(self):
        prompt = speech_to_text.build_initial_prompt()
        self.assertTrue(prompt.startswith("Open Brave, VS Code, Blender, Godot, Antigravity, File Explorer, Chrome, Spotify, YouTube Music, Ellie"))


class LocalActionGuardTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._state_patch = patch.object(
            control_state, "STATE_PATH", Path(self._tmp.name) / "control_state.json"
        )
        self._state_patch.start()
        self._log_patch = patch.object(
            pc_capabilities, "ACTION_LOG_PATH", Path(self._tmp.name) / "action_log.jsonl"
        )
        self._log_patch.start()
        control_state.set_enabled(True, "test")
        self.handler = LocalCommandHandler(start_menu=StartMenuIndex(roots=[]))

    def tearDown(self):
        self._log_patch.stop()
        self._state_patch.stop()
        self._tmp.cleanup()

    def test_llm_is_forbidden_from_claiming_unhandled_actions(self):
        cases = [
            ("open brave", "Done. Let me guess, more reels?"),
            ("open brave", "Opened Brave for you."),
            ("lock the pc", "Locked it. Try not to forget your password."),
            ("shut down the pc", "Shutting down now!"),
            ("shut down", "Done, shut down."),
            ("volume up", "Turned it up for you."),
            ("increase brightness", "Done, brightness increased."),
            ("turn on power saver", "Power saver is on now."),
        ]
        for user_text, llm_reply in cases:
            with self.subTest(user_text=user_text, llm_reply=llm_reply):
                self.assertTrue(reply_claims_action(llm_reply))
                self.assertEqual(
                    guard_llm_action_reply(user_text, llm_reply),
                    UNHANDLED_ACTION_REPLY,
                )

    def test_in_character_refusals_pass_through_unchanged(self):
        cases = [
            ("open brave", "Yeah, I can't do that yet, Ayush. That one's still out of my reach."),
            ("lock the pc", "I can't lock the PC yet, sorry."),
            ("shut down the pc", "I can't shut down the PC yet."),
            ("volume up", "I can't change the volume yet, Ayush."),
        ]
        for user_text, llm_reply in cases:
            with self.subTest(user_text=user_text, llm_reply=llm_reply):
                self.assertFalse(reply_claims_action(llm_reply))
                self.assertEqual(guard_llm_action_reply(user_text, llm_reply), llm_reply)

    def test_non_action_chat_is_never_rewritten(self):
        self.assertEqual(guard_llm_action_reply("tell me a joke", "Done. Here's one."), "Done. Here's one.")

    def test_system_prompt_forbids_fake_action_success(self):
        prompt = config.SYSTEM_PROMPT.lower()
        self.assertIn("never say done, opened, launched, locked, shut down", prompt)
        self.assertIn("can't do that yet", prompt)
        self.assertIn("only a local command success message", prompt)

    def test_shutdown_requires_confirmation_then_runs_local(self):
        first = self.handler.handle("shut down the pc")
        self.assertTrue(first.handled)
        self.assertEqual(first.action, "shutdown_pc_confirm")

        with patch.object(self.handler, "_shutdown_pc", return_value=("Shutting down the PC.", True)) as action:
            second = self.handler.handle("confirm shutdown")
        action.assert_called_once()
        self.assertTrue(second.handled)
        self.assertTrue(second.success)
        self.assertEqual(second.action, "shutdown_pc")
        self.assertEqual(second.message, "Shutting down the PC.")

    def test_shutdown_can_be_cancelled(self):
        self.handler.handle("shut down")
        with patch.object(self.handler, "_shutdown_pc") as action:
            result = self.handler.handle("no")
        action.assert_not_called()
        self.assertTrue(result.handled)
        self.assertEqual(result.action, "shutdown_pc_cancelled")

    def test_power_saver_is_handled_locally(self):
        with patch.object(self.handler, "_power_saver", return_value=("Power saver mode is on.", True)) as action:
            result = self.handler.handle("turn on power saver")
        action.assert_called_once()
        self.assertTrue(result.handled)
        self.assertTrue(result.success)
        self.assertEqual(result.action, "power_saver")
        self.assertEqual(result.message, "Power saver mode is on.")


if __name__ == "__main__":
    unittest.main()
