import unittest
from unittest.mock import patch

import capabilities
import control_state
import local_commands
import model_control
from gemini_client import GeminiChat
from local_chat import OllamaChat


class CapabilityRegistryTests(unittest.TestCase):
    def setUp(self):
        capabilities.clear_cache()

    def tearDown(self):
        capabilities.clear_cache()

    def test_registry_is_derived_from_actual_handlers_and_parsers(self):
        caps = {cap.key: cap for cap in capabilities.get_capabilities(force=True)}

        # Safe actions bypass the PC-control gate; confirm/dangerous stay gated.
        self.assertIsNone(caps["open_app"].gate)
        self.assertEqual(caps["open_app"].action, "open_app")
        self.assertIsNone(caps["screenshot"].gate)
        self.assertIsNone(caps["scroll"].gate)
        self.assertIsNone(caps["switch_window"].gate)
        # Power actions still confirm explicitly but are exempt from the gate.
        for key in ("shutdown_pc", "restart_pc", "lock_pc", "sleep_pc"):
            self.assertIsNone(caps[key].gate)
        self.assertEqual(caps["kill_app"].gate, "pc_control")
        self.assertEqual(caps["delete"].gate, "pc_control")
        self.assertEqual(caps["hibernate_pc"].gate, "pc_control")

        # Ungated local tools.
        self.assertIsNone(caps["time"].gate)
        self.assertIsNone(caps["timer_cancel"].gate)
        self.assertIsNone(caps["voice_edge"].gate)
        self.assertIsNone(caps["voice_xtts"].gate)
        self.assertIsNone(caps["mode_qwen"].gate)
        self.assertIsNone(caps["draw"].gate)
        self.assertIsNone(caps["dismiss"].gate)

        # Screen peek is only available behind the screen-awareness gate.
        self.assertEqual(caps["peek_screen"].gate, "screen_awareness")
        self.assertEqual(caps["peek_screen"].action, "vision")

    def test_removing_a_real_handler_removes_its_capabilities(self):
        before = {cap.key for cap in capabilities.get_capabilities(force=True)}
        self.assertIn("open_app", before)
        self.assertIn("close_app", before)

        with patch.object(local_commands.LocalCommandHandler, "_match_target", return_value=None):
            capabilities.clear_cache()
            after = {cap.key for cap in capabilities.get_capabilities(force=True)}

        self.assertNotIn("open_app", after)
        self.assertNotIn("close_app", after)
        # Other capabilities remain derived from their actual handlers/parsers.
        self.assertIn("screenshot", after)
        self.assertIn("voice_edge", after)

    def test_removing_a_parser_removes_only_its_capabilities(self):
        with patch.object(model_control, "parse_mode_command", return_value=None):
            capabilities.clear_cache()
            keys = {cap.key for cap in capabilities.get_capabilities(force=True)}

        self.assertFalse(any(key.startswith("mode_") for key in keys))
        self.assertIn("voice_edge", keys)
        self.assertIn("open_app", keys)

    def test_gates_come_from_real_parser_phrases(self):
        gates = capabilities.get_gates(force=True)
        self.assertEqual(gates["pc_control"].enable_phrase, "take control")
        self.assertEqual(gates["pc_control"].disable_phrase, "release control")
        self.assertEqual(gates["screen_awareness"].enable_phrase, "start watching")
        self.assertEqual(gates["screen_awareness"].disable_phrase, "stop watching")


class CapabilityPromptTests(unittest.TestCase):
    def setUp(self):
        capabilities.clear_cache()

    def tearDown(self):
        capabilities.clear_cache()

    def test_prompt_is_compact_and_lists_only_real_capabilities_and_rules(self):
        with patch.object(control_state, "is_enabled", return_value=False), patch.object(
            model_control, "get_screen_awareness_enabled", return_value=False
        ):
            prompt = capabilities.prompt_section()

        self.assertLess(len(prompt), 2000)
        self.assertIn("PC control gate=OFF", prompt)
        self.assertIn("screen awareness gate=OFF", prompt)
        self.assertIn('open app="open notepad"', prompt)
        self.assertIn('take a screenshot', prompt)
        self.assertIn('voice: Edge TTS="switch to edge tts"', prompt)
        self.assertIn('look at my screen="what\'s on my screen"', prompt)
        self.assertIn('"take control"', prompt)
        self.assertIn('"start watching"', prompt)
        # Yes / gated / no behavior rules are explicit for the brain.
        self.assertIn("gate ON/not needed -> yes + exact quoted trigger phrase", prompt)
        self.assertIn("gate OFF -> say it is off + tell him to say the exact quoted enable phrase", prompt)
        self.assertIn('user must say exactly "take control" to enable', prompt)
        self.assertIn("not listed -> plain no, never promise", prompt)

    def test_prompt_reflects_live_gate_state(self):
        with patch.object(control_state, "is_enabled", return_value=False), patch.object(
            model_control, "get_screen_awareness_enabled", return_value=False
        ):
            off_prompt = capabilities.prompt_section()
        with patch.object(control_state, "is_enabled", return_value=True), patch.object(
            model_control, "get_screen_awareness_enabled", return_value=True
        ):
            on_prompt = capabilities.prompt_section()

        self.assertIn("PC control gate=OFF", off_prompt)
        self.assertIn("screen awareness gate=OFF", off_prompt)
        self.assertIn("PC control gate=ON", on_prompt)
        self.assertIn("screen awareness gate=ON", on_prompt)

    def test_registry_is_injected_into_gemini_and_qwen_system_prompts(self):
        with patch.object(control_state, "is_enabled", return_value=False), patch.object(
            model_control, "get_screen_awareness_enabled", return_value=True
        ):
            section = capabilities.prompt_section()
            gemini = GeminiChat(api_key="test-key")._system_instruction()
            local = OllamaChat()._system_prompt()

        self.assertIn(section, gemini)
        self.assertIn(section, local)
        self.assertIn("CAPABILITIES", gemini)
        self.assertIn("Can-you X rules", gemini)
        self.assertIn("Do not announce screen awareness", gemini)
        self.assertIn("no capability-announcement preamble", gemini)
        self.assertIn("a screenshot was actually captured and attached in this turn", gemini)
        self.assertNotIn("watching you stare at the screen", gemini)
        self.assertIn("no capability-announcement preamble", local)


if __name__ == "__main__":
    unittest.main()
