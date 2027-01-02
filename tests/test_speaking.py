"""Tests for speaking pedagogy, alignment, recording, DB v6, OpenRouter API and GTK UI."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import tests  # noqa: F401
from src.api import openrouter
from src.core.database import SCHEMA_VERSION, Database
from src.core.review import ReviewDeck
from src.core.speaking import (
    SpeakingTarget,
    align_utterance,
    detect_used_targets,
    select_targets,
)
from src.core.study_library import StudyLibrary
from src.models import Episode, Podcast, StudyNote
from tests.helpers import run_until


class AlignmentAndTargetTests(unittest.TestCase):
    def test_align_exact_match_and_contractions(self):
        res = align_utterance("We’ll figure it out, step by step!", "we'll figure it out step by step", 3.0)
        self.assertEqual(res.accuracy, 100.0)
        self.assertEqual(res.matched_count, 7)
        self.assertEqual(res.wpm, 140)
        self.assertNotIn("<s>", res.markup)

    def test_align_substitutions_missing_extra_and_escapes_markup(self):
        res = align_utterance("Take <care> & listen closely", "take share & listen now very", 4.0)
        self.assertLess(res.accuracy, 100.0)
        self.assertEqual(res.matched_count, 2)  # "take", "listen"
        self.assertIn("&lt;care&gt;", res.markup)
        self.assertIn("<s>share</s>", res.markup)
        kinds = [d.kind for d in res.diffs]
        self.assertIn("sub", kinds)
        self.assertIn("extra", kinds)

    def test_detect_used_targets(self):
        targets = [
            SpeakingTarget("figure it out"),
            SpeakingTarget("one step at a time"),
            SpeakingTarget("ran into"),
        ]
        hits = detect_used_targets("Yesterday I ran into Ana and we'll figure it out soon.", targets)
        self.assertEqual(hits, ["figure it out", "ran into"])

    def test_select_targets_prioritizes_difficult_and_due_and_falls_back(self):
        db = Database(":memory:", seed=False)
        self.addCleanup(db.close)
        lib = StudyLibrary(db)

        # Empty notebook gives starter targets for offline practice
        starters = select_targets(lib, limit=3)
        self.assertEqual(len(starters), 3)

        db.upsert_podcast(Podcast("p1", "English Pod"))
        db.upsert_episodes("p1", [Episode("e1", "p1", "Ep 1")])
        db.save_study_note(StudyNote("n_new", "e1", "We set off early.", translation="Saímos cedo.", saved=True),
                           cards=[("set off", "partir", "")])
        db.save_study_note(StudyNote("n_hard", "e1", "I ran into him.", translation="Encontrei ele.", saved=True),
                           cards=[("ran into", "encontrar por acaso", "")])
        deck = ReviewDeck(db)
        hard_card = next(c for c in lib.cards() if c.front == "ran into")
        self.assertTrue(deck.rate(hard_card, 1))  # Again -> difficult

        chosen = select_targets(lib, podcast_id="p1", limit=2)
        self.assertEqual(chosen[0].term, "ran into")
        self.assertEqual(len(chosen), 2)

        by_note = select_targets(lib, note_id="n_new", limit=2)
        self.assertEqual([t.term for t in by_note], ["set off"])


class DatabaseSpeakingTests(unittest.TestCase):
    def test_v5_database_migrates_to_v6(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "podflow.db"
            conn = sqlite3.connect(path)
            conn.executescript(
                """
                CREATE TABLE podcasts (id TEXT PRIMARY KEY, itunes_id INTEGER, feed_url TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '', author TEXT NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '',
                    artwork_url TEXT NOT NULL DEFAULT '', genre TEXT NOT NULL DEFAULT '', genre_id INTEGER,
                    apple_url TEXT NOT NULL DEFAULT '', website TEXT NOT NULL DEFAULT '', explicit INTEGER NOT NULL DEFAULT 0,
                    episode_count INTEGER NOT NULL DEFAULT 0, accent_color TEXT NOT NULL DEFAULT '',
                    subscribed INTEGER NOT NULL DEFAULT 0, subscribed_at INTEGER, last_refreshed INTEGER,
                    last_seen_at INTEGER, is_seed INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE episodes (id TEXT PRIMARY KEY, podcast_id TEXT NOT NULL, guid TEXT NOT NULL DEFAULT '',
                    itunes_track_id INTEGER, title TEXT NOT NULL DEFAULT '', summary TEXT NOT NULL DEFAULT '',
                    description TEXT NOT NULL DEFAULT '', audio_url TEXT NOT NULL DEFAULT '', mime_type TEXT NOT NULL DEFAULT '',
                    file_size INTEGER NOT NULL DEFAULT 0, duration INTEGER NOT NULL DEFAULT 0, published INTEGER NOT NULL DEFAULT 0,
                    artwork_url TEXT NOT NULL DEFAULT '', link TEXT NOT NULL DEFAULT '', chapters_url TEXT NOT NULL DEFAULT '',
                    transcript_url TEXT NOT NULL DEFAULT '', transcript_type TEXT NOT NULL DEFAULT '',
                    season INTEGER, number INTEGER, explicit INTEGER NOT NULL DEFAULT 0, position REAL NOT NULL DEFAULT 0,
                    played INTEGER NOT NULL DEFAULT 0, played_at INTEGER, last_played_at INTEGER,
                    saved INTEGER NOT NULL DEFAULT 0, saved_at INTEGER, download_state TEXT NOT NULL DEFAULT '',
                    download_path TEXT NOT NULL DEFAULT '', download_size INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE study_notes (id TEXT PRIMARY KEY, episode_id TEXT NOT NULL, start_time REAL NOT NULL DEFAULT 0,
                    end_time REAL NOT NULL DEFAULT 0, text TEXT NOT NULL, translation TEXT NOT NULL DEFAULT '',
                    explanation TEXT NOT NULL DEFAULT '', saved INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
                CREATE TABLE review_cards (id INTEGER PRIMARY KEY AUTOINCREMENT, note_id TEXT NOT NULL, front TEXT NOT NULL,
                    back TEXT NOT NULL, tip TEXT NOT NULL DEFAULT '', ai INTEGER NOT NULL DEFAULT 0, reps INTEGER NOT NULL DEFAULT 0,
                    due INTEGER NOT NULL DEFAULT 0, step INTEGER NOT NULL DEFAULT 0, days INTEGER NOT NULL DEFAULT 0,
                    ease INTEGER NOT NULL DEFAULT 250, UNIQUE(note_id, front));
                CREATE TABLE review_log (card_id INTEGER NOT NULL, rated_at INTEGER NOT NULL, rating INTEGER NOT NULL, was_new INTEGER NOT NULL);
                PRAGMA user_version = 5;
                """
            )
            conn.close()

            db = Database(path, seed=False)
            self.addCleanup(db.close)
            self.assertEqual(SCHEMA_VERSION, 6)
            self.assertEqual(db._one("PRAGMA user_version")[0], 6)
            sess = db.create_speaking_session("s1", "shadowing", targets=[SpeakingTarget("catch up")])
            db.add_speaking_turn("s1", "shadow", "catch up", target_text="catch up", accuracy=100.0, wpm=120)
            db.update_speaking_session("s1", turns_count=1, words_spoken=2, avg_accuracy=100.0, avg_wpm=120)
            listed = db.list_speaking_sessions()
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0].id, sess.id)
            self.assertEqual(len(db.list_speaking_turns("s1")), 1)
            db.delete_speaking_session("s1")
            self.assertEqual(db.list_speaking_sessions(), [])

    def test_save_speaking_expression_adds_card_without_polluting_subscriptions(self):
        db = Database(":memory:", seed=False)
        self.addCleanup(db.close)
        note = db.save_speaking_expression(
            "break the ice", "quebrar o gelo", "Ótima em reuniões", "A joke helped break the ice.")
        self.assertTrue(note.saved)
        self.assertEqual(db.list_subscriptions(), [])
        self.assertEqual(db.list_new_episodes(), [])
        self.assertEqual(db.list_latest_episodes(), [])
        deck = ReviewDeck(db)
        card = deck.next_card()
        self.assertIsNotNone(card)
        self.assertEqual(card.front, "break the ice")
        self.assertEqual(card.back, "quebrar o gelo")


class OpenRouterSpeakingTests(unittest.TestCase):
    def test_conversation_turn_and_summary_parse_and_sanitize(self):
        turn_payload = {
            "choices": [{"message": {"content": json.dumps({
                "reply": "That sounds great! How do you usually figure it out?",
                "reply_translation": "Parece ótimo! Como você costuma descobrir como resolver?",
                "better_way": "I went there yesterday.",
                "feedback_note": "Use 'went' no passado simples.",
                "save_term": "figure it out",
                "save_meaning": "descobrir como resolver",
                "used_targets": ["figure it out", "invented"],
                "hint": "I usually ask a friend or take it one step at a time.",
            })}}],
            "usage": {"cost": 0.0005},
        }
        with patch("src.api.openrouter.http.request",
                   return_value=(200, json.dumps(turn_payload).encode())):
            res, cost = openrouter.conversation_turn(
                "sk-test", history=[], user_message="I go there yesterday",
                targets=["figure it out"], level="B1", feedback_mode="immediate")
        self.assertIsNotNone(res)
        self.assertEqual(cost, 0.0005)
        self.assertEqual(res.used_targets, ["figure it out"])
        self.assertEqual(res.save_term, "figure it out")

        # Delayed mode suppresses immediate corrections
        with patch("src.api.openrouter.http.request",
                   return_value=(200, json.dumps(turn_payload).encode())):
            delayed, _ = openrouter.conversation_turn(
                "sk-test", history=[], user_message="I go there yesterday",
                targets=["figure it out"], level="B1", feedback_mode="delayed")
        self.assertEqual(delayed.better_way, "")
        self.assertEqual(delayed.save_term, "")

        summary_payload = {
            "choices": [{"message": {"content": json.dumps({
                "overview": "Ótima sessão de conversação!",
                "strengths": ["Boa fluidez"],
                "improvements": ["Verbos no passado"],
                "corrections": [{"said": "I go yesterday", "better": "I went yesterday", "why": "Passado simples"}],
                "suggested_cards": [{"term": "figure it out", "meaning": "resolver", "tip": "Muito comum"}],
            })}}],
            "usage": {"cost": 0.0008},
        }
        with patch("src.api.openrouter.http.request",
                   return_value=(200, json.dumps(summary_payload).encode())):
            summary, scost = openrouter.speaking_session_summary(
                "sk-test", mode="conversation", level="B1",
                turns=[{"role": "user", "text": "I go yesterday"}])
        self.assertEqual(scost, 0.0008)
        self.assertEqual(summary.overview, "Ótima sessão de conversação!")
        self.assertEqual(summary.corrections[0][1], "I went yesterday")
        self.assertEqual(summary.suggested_cards[0][0], "figure it out")


class VoiceRecorderTests(unittest.TestCase):
    def test_records_valid_wav_from_audiotestsrc(self):
        from src.core.recorder import VoiceRecorder

        with patch.dict(os.environ, {"PODFLOW_AUDIO_SRC": "audiotestsrc"}):
            recorder = VoiceRecorder(max_seconds=2.0)
            self.assertTrue(recorder.start())
            self.assertTrue(run_until(lambda: False, 0.35) or True)
            clip = recorder.stop()
        self.assertIsNotNone(clip)
        self.assertGreater(clip.duration, 0.05)
        self.assertTrue(clip.has_speech)
        with wave.open(io.BytesIO(clip.wav_bytes), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getframerate(), 16000)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertGreater(wav.getnframes(), 0)


@unittest.skipUnless(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"), "requires GTK")
class SpeakingUITests(unittest.TestCase):
    def setUp(self):
        from gi.repository import Adw
        from src.ui.speaking import SpeakingDialog

        Adw.init()
        self.db = Database(":memory:", seed=False)
        self.addCleanup(self.db.close)
        self.db.upsert_podcast(Podcast("p1", "English Pod"))
        self.db.upsert_episodes("p1", [Episode("e1", "p1", "Ep 1")])
        self.db.save_study_note(
            StudyNote("n1", "e1", "We'll figure it out as we go.",
                      translation="Vamos descobrir no caminho.", saved=True),
            cards=[("figure it out", "descobrir como resolver", "")],
        )
        self.ai = SimpleNamespace(configured=True, connect=Mock())
        self.transcription = Mock()
        self.playback = SimpleNamespace(is_playing=False, volume=1.0, pause=Mock(), set_speaking=Mock())
        self.app = SimpleNamespace(db=self.db, ai=self.ai, transcription=self.transcription,
                                   playback=self.playback)
        self.dialog = SpeakingDialog(self.app)
        self.addCleanup(self.dialog._closed)

    def test_conversation_turn_and_save_to_notebook(self):
        from gi.repository import Adw

        window = Adw.Window(default_width=880, default_height=700)
        self.addCleanup(window.destroy)
        window.present()
        self.dialog.start(window, mode="conversation",
                          targets=[SpeakingTarget("figure it out", "descobrir")],
                          level="B1", scenario="notebook", feedback_mode="immediate")
        self.assertTrue(run_until(lambda: self.transcription.speaking_turn.called, 2))
        call = self.transcription.speaking_turn.call_args
        call.kwargs["on_done"](openrouter.ConversationTurnResult(
            reply="Hi! How do you figure it out?",
            reply_translation="Oi! Como você descobre como resolver?",
            better_way="We'll figure it out together.",
            feedback_note="Use 'together' no final.",
            save_term="in the long run",
            save_meaning="no longo prazo",
            hint="Usually I break it into small steps.",
        ))
        self.assertEqual(len(self.db.list_speaking_turns(self.dialog.session_id)), 1)
        self.dialog._append_user_bubble("I try to figure it out every day.", duration=3.0)
        self.assertIn("figure it out", self.dialog.used_targets)
        self.assertGreater(self.dialog._total_words, 0)
        # Save expression helper adds card into SRS
        self.db.save_speaking_expression("in the long run", "no longo prazo", "Use 'together' no final.")
        fronts = {c.front for c in StudyLibrary(self.db).cards()}
        self.assertIn("in the long run", fronts)

    def test_shadowing_offline_and_fluency_tab_in_english_view(self):
        from gi.repository import Adw
        from src.ui.flashcards import FlashcardsDialog
        from src.ui.views.english_view import EnglishView

        self.ai.configured = False
        window = Adw.Window(default_width=900, default_height=760)
        self.addCleanup(window.destroy)
        flashcards = FlashcardsDialog(self.app)
        self.addCleanup(flashcards._closed)
        with patch("src.ui.views.base.get_app", return_value=self.app):
            view = EnglishView(flashcards, self.dialog)
            window.set_content(view)
            window.present()
            self.assertTrue(run_until(lambda: view.results.get_row_at_index(0) is not None, 2))
            view.tabs.set_active_name("speaking")
            self.assertTrue(view.speaking_panel.get_visible())
            self.assertFalse(view.browser.get_visible())
            self.assertFalse(view.options.get_visible())
            # Open offline shadowing directly
            self.dialog.start(window, mode="shadowing",
                              targets=[SpeakingTarget("figure it out", "descobrir", "We'll figure it out.")])
            self.assertTrue(run_until(lambda: self.dialog.get_mapped(), 2))
            self.assertTrue(self.dialog.progress.get_visible())
            self.dialog.close()
