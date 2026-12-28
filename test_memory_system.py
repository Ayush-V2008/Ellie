import tempfile
import unittest
from pathlib import Path

import config
from gemini_client import GeminiChat
from memory_manager import PROFILE_SECTIONS, UserMemory


class UserMemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.profile_path = Path(self.temp_dir.name) / "profile.md"
        self.memory = UserMemory(
            path=self.profile_path,
            extractor=lambda turns, profile: profile,
            enabled=True,
        )

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_remember_forget_and_summary_commands(self):
        handled, reply = self.memory.handle_command("remember I prefer concise answers")
        self.assertTrue(handled)
        self.assertIn("remember", reply.lower())
        self.assertIn("- I prefer concise answers", self.profile_path.read_text(encoding="utf-8"))

        handled, reply = self.memory.handle_command("what do you remember")
        self.assertTrue(handled)
        self.assertIn("concise answers", reply)

        handled, reply = self.memory.handle_command("forget concise answers")
        self.assertTrue(handled)
        self.assertIn("forgot", reply.lower())
        self.assertNotIn("concise answers", self.profile_path.read_text(encoding="utf-8"))

    def test_remember_deduplicates_existing_entries_case_and_punctuation(self):
        self.profile_path.write_text(
            "# Ellie User Profile\n\n## Facts\n- Ayush likes chai.\n"
            "\n## Preferences\n- ayush LIKES chai!\n" +
            "".join(f"\n## {section}\n" for section in PROFILE_SECTIONS[2:]),
            encoding="utf-8",
        )
        memory = UserMemory(path=self.profile_path, enabled=True)
        profile = self.profile_path.read_text(encoding="utf-8")
        self.assertEqual(profile.casefold().count("ayush likes chai"), 1)

        handled, reply = memory.handle_command("remember AYUSH likes chai")
        self.assertTrue(handled)
        self.assertIn("already", reply.lower())
        self.assertEqual(self.profile_path.read_text(encoding="utf-8").casefold().count("ayush likes chai"), 1)

    def test_forget_matches_typo_and_correction_replaces_preference(self):
        handled, _ = self.memory.handle_command("remember I like waking up early")
        self.assertTrue(handled)
        handled, reply = self.memory.handle_command("actually I hate waking up early")
        self.assertTrue(handled)
        self.assertIn("correction", reply.lower())
        profile = self.profile_path.read_text(encoding="utf-8")
        self.assertNotIn("- I like waking up early", profile)
        self.assertIn("- I hate waking up early", profile)

        self.profile_path.write_text(
            "# Ellie User Profile\n\n## Facts\n- I ate waking up early.\n"
            + "".join(f"\n## {section}\n" for section in PROFILE_SECTIONS[1:]),
            encoding="utf-8",
        )
        typo_memory = UserMemory(path=self.profile_path, enabled=True)
        handled, reply = typo_memory.handle_command("forget I hate waking up early")
        self.assertTrue(handled)
        self.assertIn("forgot", reply.lower())
        self.assertNotIn("I ate waking up early", self.profile_path.read_text(encoding="utf-8"))

    def test_extractor_response_is_atomically_saved_and_receives_turns(self):
        received = {}
        updated_profile = (
            "# Ellie User Profile\n\n"
            + "\n\n".join(f"## {section}\n" + ("- Ayush studies computer science." if section == "Facts" else "")
                          for section in PROFILE_SECTIONS)
            + "\n"
        )

        def fake_extractor(turns, profile):
            received["turns"] = turns
            received["profile"] = profile
            return updated_profile

        memory = UserMemory(path=self.profile_path, extractor=fake_extractor, enabled=True)
        before = memory.read_profile()
        turns = [{"role": "user", "text": "I study computer science."}]
        self.assertTrue(memory.extract(turns))
        self.assertEqual(received["turns"], turns)
        self.assertEqual(received["profile"], before)
        self.assertIn("Ayush studies computer science.", self.profile_path.read_text(encoding="utf-8"))
        self.assertEqual(self.profile_path.with_name("profile.bak").read_text(encoding="utf-8"), before)
        self.assertFalse(self.profile_path.with_name("profile.tmp").exists())

    def test_profile_is_injected_into_gemini_system_prompt(self):
        class FakeMemory:
            def profile_for_prompt(self):
                return "Durable user profile:\n- Prefers concise answers."

        chat = object.__new__(GeminiChat)
        chat.memory = FakeMemory()
        instruction = chat._system_instruction()
        self.assertIn("Durable user profile", instruction)
        self.assertIn("Prefers concise answers", instruction)
        self.assertIn(config.SYSTEM_PROMPT, instruction)

    def test_extraction_runs_on_tenth_turn_and_failure_is_nonfatal(self):
        calls = []

        def fake_extractor(turns, profile):
            calls.append(turns)
            return profile

        memory = UserMemory(path=self.profile_path, extractor=fake_extractor, extract_every=10, enabled=True)
        for turn_number in range(9):
            memory.record_turn(f"user {turn_number}", f"reply {turn_number}", [])
        self.assertEqual(len(calls), 0)
        memory.record_turn("tenth user", "tenth reply", [{"role": "user", "text": "tenth user"}])
        self.assertEqual(len(calls), 1)

        def fail_extraction(turns, profile):
            raise RuntimeError("mock failure")

        failing_memory = UserMemory(
            path=self.profile_path,
            extractor=fail_extraction,
            enabled=True,
        )
        with self.assertLogs("memory_manager", level="ERROR"):
            self.assertFalse(failing_memory.extract([{"role": "user", "text": "test"}]))

    def test_extractor_drops_one_off_commands_questions_and_duplicates(self):
        response = (
            "# Ellie User Profile\n\n"
            "## Facts\n- Ayush studies computer science.\n- Ayush studies computer science!\n"
            "- What is the capital of France?\n"
            "## Preferences\n- Prefers concise replies.\n"
            "## Projects\n- open chrome\n"
            "## Routines\n- Studies every evening.\n"
            "## Mood/Patterns\n## Inside Jokes\n## Important Dates\n"
        )
        memory = UserMemory(path=self.profile_path, extractor=lambda turns, profile: response, enabled=True)
        self.assertTrue(memory.extract([{"role": "user", "text": "test"}]))
        saved = self.profile_path.read_text(encoding="utf-8")
        self.assertEqual(saved.count("Ayush studies computer science"), 1)
        self.assertNotIn("What is the capital", saved)
        self.assertNotIn("open chrome", saved)
        self.assertIn("Prefers concise replies", saved)
        self.assertIn("Studies every evening", saved)


if __name__ == "__main__":
    unittest.main(verbosity=2)
