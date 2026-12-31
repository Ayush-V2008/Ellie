import random
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import art_registry
import assistant
import mood_art
import mood_engine


class MoodEngineTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "mood_state.json"

    def tearDown(self):
        self._tmp.cleanup()

    def engine(self, values=None, *, ts=None, last_art_at=0.0, last_interaction=None):
        e = mood_engine.MoodEngine(self.path)
        e.values.update(values or {})
        if ts is not None:
            e._updated_at = ts
            e._last_interaction = ts if last_interaction is None else last_interaction
            e._last_art_at = last_art_at
            e._label_since = ts - 1000.0
        return e

    def test_starts_neutral_and_persists_values_and_last_scene(self):
        now = time.time()
        e = self.engine(ts=now)
        for key in mood_engine.VALUES:
            self.assertAlmostEqual(e.values[key], mood_engine.NEUTRAL[key], delta=0.001)
        e.on_user_message("thanks, that looks beautiful", now=now)
        e.note_scene("heart")
        values = dict(e.values)
        loaded = mood_engine.MoodEngine(self.path)
        for key in mood_engine.VALUES:
            self.assertAlmostEqual(loaded.values[key], values[key], delta=0.002)
        self.assertEqual(loaded.last_scene, "heart")

    def test_talking_lowers_loneliness_and_raises_valence(self):
        now = time.time()
        e = self.engine({"loneliness": 0.7, "valence": 0.4}, ts=now)
        e.on_user_message("hello there", now=now)
        self.assertLess(e.values["loneliness"], 0.7)
        self.assertGreater(e.values["valence"], 0.4)

    def test_compliment_and_art_praise_raise_valence_and_affection(self):
        now = time.time()
        e = self.engine({"valence": 0.5, "affection": 0.4}, ts=now)
        e.on_user_message("thank you, that's so beautiful", now=now)
        self.assertGreater(e.values["valence"], 0.5)
        self.assertGreater(e.values["affection"], 0.4)
        before = e.values["affection"]
        e.on_art_praised(now=now + 1)
        self.assertGreater(e.values["affection"], before)

    def test_long_silence_raises_loneliness_and_slows_valence(self):
        ts = datetime(2026, 3, 1, 13, 0).timestamp()
        e = self.engine({"loneliness": 0.2, "valence": 0.6}, ts=ts)
        snap = e.snapshot(ts + 3 * 3600)
        self.assertGreater(snap["values"]["loneliness"], 0.2)
        self.assertLess(snap["values"]["valence"], 0.6)

    def test_time_of_day_energy_high_morning_low_late_night(self):
        morning = datetime(2026, 3, 1, 6, 0).timestamp()
        night = datetime(2026, 3, 1, 22, 0).timestamp()
        e_morning = self.engine({"energy": 0.55}, ts=morning, last_interaction=morning + 7200)
        e_night = self.engine({"energy": 0.55}, ts=night, last_interaction=night + 7200)
        self.assertGreater(e_morning.snapshot(morning + 7200)["values"]["energy"], 0.60)
        self.assertLess(e_night.snapshot(night + 7200)["values"]["energy"], 0.50)

    def test_values_decay_toward_neutral_not_stuck_at_extremes(self):
        ts = datetime(2026, 3, 1, 13, 0).timestamp()
        target = ts + 10 * 3600
        e = self.engine(
            {"valence": 0.95, "energy": 0.95, "boredom": 0.95, "affection": 0.95},
            ts=ts,
            last_interaction=target,
        )
        values = e.snapshot(target)["values"]
        for key in ("valence", "energy", "boredom", "affection"):
            current = values[key]
            self.assertGreater(current, 0.0)
            self.assertLess(current, 1.0)
            self.assertLess(
                abs(current - mood_engine.NEUTRAL[key]),
                abs(0.95 - mood_engine.NEUTRAL[key]),
                key,
            )

    def test_derived_labels_cover_all_moods(self):
        ts = datetime(2026, 3, 1, 13, 0).timestamp()
        cases = {
            "happy": {"valence": 0.60, "energy": 0.55, "loneliness": 0.2, "boredom": 0.2},
            "sad": {"valence": 0.30, "energy": 0.55, "loneliness": 0.35, "boredom": 0.2},
            "lonely": {"valence": 0.30, "energy": 0.55, "loneliness": 0.60, "boredom": 0.2},
            "excited": {"valence": 0.75, "energy": 0.80, "loneliness": 0.2, "boredom": 0.2},
            "sleepy": {"valence": 0.55, "energy": 0.25, "loneliness": 0.2, "boredom": 0.2},
            "bored": {"valence": 0.50, "energy": 0.55, "loneliness": 0.2, "boredom": 0.75},
            "mischievous": {"valence": 0.80, "energy": 0.65, "loneliness": 0.2, "boredom": 0.2},
        }
        for label, values in cases.items():
            with self.subTest(label=label):
                e = self.engine(values, ts=ts)
                self.assertEqual(e.mood_label(ts), label)
        e = self.engine({"valence": 0.60}, ts=ts, last_art_at=ts - 5)
        self.assertEqual(e.mood_label(ts), "proud")

    def test_art_creation_marks_proud_and_raising_ends(self):
        now = time.time()
        e = self.engine(ts=now)
        self.assertEqual(e.on_art_created(now=now), "proud")
        self.assertGreater(e.values["valence"], mood_engine.NEUTRAL["valence"])

    def test_feeling_sentence_hides_numbers_until_asked(self):
        now = time.time()
        e = self.engine({"valence": 0.8, "energy": 0.7}, ts=now)
        text = e.feeling_sentence(now=now)
        self.assertNotIn("valence", text.lower())
        self.assertFalse(any(ch.isdigit() for ch in text))
        with_numbers = e.feeling_sentence(include_numbers=True, now=now)
        self.assertIn("valence", with_numbers.lower())
        self.assertTrue(any(ch.isdigit() for ch in with_numbers))

    def test_sad_or_tired_check_is_cheap_and_local(self):
        self.assertTrue(mood_engine.user_seems_sad_or_tired(["I'm so tired today"]))
        self.assertTrue(mood_engine.user_seems_sad_or_tired("feeling down"))
        self.assertFalse(mood_engine.user_seems_sad_or_tired(["make a galaxy"]))


class ArtRegistryTests(unittest.TestCase):
    def test_every_scene_has_mood_tags_and_valid_parameter_ranges(self):
        self.assertEqual(set(art_registry.SCENES), {"bouquet", "galaxy", "tree", "heart", "rain"})
        for name, spec in art_registry.SCENES.items():
            self.assertTrue(spec["moods"], name)
            for mood in spec["moods"]:
                self.assertIn(
                    mood, set(mood_engine.LABELS) | {"affection"}, f"{name}:{mood}"
                )
            self.assertTrue(spec["params"], name)
            for param, bounds in spec["params"].items():
                self.assertLessEqual(bounds["min"], bounds["max"], f"{name}:{param}")
                self.assertGreaterEqual(bounds["default"], bounds["min"], f"{name}:{param}")
                self.assertLessEqual(bounds["default"], bounds["max"], f"{name}:{param}")
            for mood in ("sleepy", "lonely", "excited"):
                if name == "galaxy":
                    self.assertIn(mood, spec["moods"])
            self.assertTrue(spec["lines"], name)

    def test_every_mood_has_scene_candidates_and_avoid_repeat(self):
        rng = random.Random(7)
        for label in mood_engine.LABELS:
            candidates = art_registry.scenes_for_mood(label)
            self.assertTrue(candidates, label)
        for label in ("happy", "excited", "proud", "mischievous", "sleepy", "bored"):
            candidates = art_registry.scenes_for_mood(label)
            if len(candidates) > 1:
                last = candidates[0]
                for _ in range(20):
                    self.assertNotEqual(
                        art_registry.choose_scene(label, rng, last_scene=last), last
                    )

    def test_randomized_params_stay_in_range_and_mood_overrides_apply(self):
        rng = random.Random(11)
        for name in art_registry.SCENES:
            for _ in range(30):
                params = art_registry.params_for(name, "happy", rng)
                for key, bounds in art_registry.SCENES[name]["params"].items():
                    self.assertGreaterEqual(params[key], bounds["min"], f"{name}:{key}")
                    self.assertLessEqual(params[key], bounds["max"], f"{name}:{key}")
        sad_tree = art_registry.params_for("tree", "sad", rng)
        self.assertLessEqual(sad_tree["bloom"], 0.25)
        happy_tree = art_registry.params_for("tree", "happy", rng)
        self.assertGreaterEqual(happy_tree["bloom"], 0.7)

    def test_comfort_picks_tree_or_heart_with_comfort_line(self):
        rng = random.Random(3)
        for _ in range(20):
            scene = art_registry.choose_scene(
                "lonely", rng, last_scene="rain", comfort=True
            )
            self.assertIn(scene, art_registry.COMFORT_SCENES)
            params = art_registry.params_for(scene, "lonely", rng, comfort=True)
            line = art_registry.line_for(scene, "lonely", comfort=True, params=params, rng=rng)
            self.assertIn("you seem", line.lower())


class _FixedRng:
    def __init__(self, seed=1):
        self._rng = random.Random(seed)

    def random(self):
        return 0.0

    def choice(self, seq):
        return seq[0]

    def randint(self, a, b):
        return a

    def uniform(self, a, b):
        return a


class MoodFlowTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_mood = mood_art.current_art_snapshot()

    def tearDown(self):
        mood_art.set_current_art(
            "playful", mood_art.MOOD_ART["playful"], visible=False,
            generated=False, saveable=True,
        )
        self._tmp.cleanup()

    def make_assistant(self, rng_seed=1234, history=None):
        instance = object.__new__(assistant.EllieAssistant)
        instance.hud = Mock()
        instance._art_visible = False
        instance._art_pinned = False
        instance._art_face_visible = False
        instance._art_draw_lock = threading.Lock()
        instance._art_draw_seq = 0
        instance._mood_engine = mood_engine.MoodEngine(
            Path(self._tmp.name) / "mood_state.json"
        )
        instance._art_rng = random.Random(rng_seed)
        instance.chat = Mock()
        instance.chat.history_messages.return_value = list(history or [])
        return instance

    def test_surprise_me_twice_uses_mood_and_never_repeats_last_scene(self):
        instance = self.make_assistant()
        reply1 = instance._maybe_handle_local_content_intent("surprise me")
        reply2 = instance._maybe_handle_local_content_intent("make something")
        self.assertIsNotNone(reply1)
        self.assertIsNotNone(reply2)
        calls = instance.hud.show_content_scene.call_args_list
        self.assertEqual(len(calls), 2)
        scene1, params1 = calls[0].args[0], calls[0].args[1]
        scene2, params2 = calls[1].args[0], calls[1].args[1]
        self.assertIn(scene1, art_registry.SCENES)
        self.assertIn(scene2, art_registry.SCENES)
        self.assertNotEqual(scene1, scene2)
        self.assertTrue(params1)
        self.assertTrue(params2)
        self.assertTrue(any(mood in reply1.lower() for mood in mood_engine.LABELS))
        self.assertTrue(any(mood in reply2.lower() for mood in mood_engine.LABELS))
        instance.chat.chat.assert_not_called()
        instance.chat.generate_art.assert_not_called()

    def test_direct_scene_commands_still_work(self):
        for text, expected in (
            ("make a bouquet", "bouquet"),
            ("make a galaxy", "galaxy"),
            ("show me a tree", "tree"),
            ("make a heart", "heart"),
        ):
            with self.subTest(text=text):
                instance = self.make_assistant()
                reply = instance._maybe_handle_local_content_intent(text)
                self.assertIsNotNone(reply)
                self.assertEqual(
                    instance.hud.show_content_scene.call_args.args[0], expected
                )
                instance.chat.chat.assert_not_called()

    def test_how_are_you_feeling_answers_in_character_or_numbers(self):
        instance = self.make_assistant()
        reply = instance._maybe_handle_local_content_intent("how are you feeling")
        self.assertIsNotNone(reply)
        self.assertFalse(any(ch.isdigit() for ch in reply))
        self.assertNotIn("valence", reply.lower())
        numeric = instance._maybe_handle_local_content_intent(
            "how are you feeling in numbers"
        )
        self.assertIsNotNone(numeric)
        self.assertIn("valence", numeric.lower())
        instance.chat.chat.assert_not_called()

    def test_comfort_scene_against_own_mood_when_user_seems_tired(self):
        history = [{"role": "user", "text": "I'm so tired and sad today"}]
        instance = self.make_assistant(history=history)
        instance._art_rng = _FixedRng()
        reply = instance._maybe_handle_local_content_intent("surprise me")
        self.assertIn("you seem", reply.lower())
        scene, params = instance.hud.show_content_scene.call_args.args[:2]
        self.assertIn(scene, art_registry.COMFORT_SCENES)
        if scene == "tree":
            self.assertGreaterEqual(params["bloom"], 0.75)
            self.assertEqual(params["palette"], 2)

    def test_hud_sends_scene_params_to_renderer(self):
        import queue
        import hud

        instance = object.__new__(hud.HUD)
        instance._queue = queue.Queue()
        instance.show_content_scene("galaxy", {"palette": 2, "speed": 1.4})
        kind, value, extra = instance._queue.get_nowait()
        self.assertEqual((kind, value), ("content_scene", "galaxy"))
        self.assertIn('"palette":2', extra)
        self.assertIn('"speed":1.4', extra)


if __name__ == "__main__":
    unittest.main()
