"""ElevenLabs client tests, with the HTTP layer stubbed. Nothing here reaches
ElevenLabs.

Run with:  python -m unittest discover tests
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from scribeiq import config, elevenlabs
from scribeiq.elevenlabs import BudgetExceeded, Client, speaker_label, words_to_segments
from scribeiq.pipeline import PipelineError

RESET = 1798416000  # a fixed reset time; the date is computed in local time


class FakeResponse:
    def __init__(self, status=200, body=None, text=None):
        self.status_code = status
        self.body = body
        self.text = text

    def json(self):
        if self.body is None:
            raise ValueError("no JSON")
        return self.body


class FakeHttp:
    """Stands in for the requests module: replies in order, records calls."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def request(self, method, url, **kwargs):
        if "files" in kwargs:  # read the upload while the file is still open
            name, f = kwargs["files"]["file"]
            kwargs["uploaded"] = (name, f.read())
        self.calls.append((method, url, kwargs))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


NOW = RESET - 10 * 86400  # ten days before the reset


def usage_replies(used=3000, reset=RESET):
    """The two usage replies: the subscription (for the reset date), then the
    usage stats, whose STT series sums to `used`."""
    return [FakeResponse(body={"character_count": 0, "character_limit": 10000,
                               "next_character_count_reset_unix": reset}),
            FakeResponse(body={"time": [1, 2], "usage": {"STT": [used - 1000, 1000]}})]


def client(*replies, **kwargs):
    kwargs = {"credits_per_minute": 40, "reserve_minutes": 5, "clock": lambda: NOW, **kwargs}
    return Client("test-key", http=FakeHttp(*replies), **kwargs)


def word(text, start, end, speaker="speaker_0"):
    return {"text": text, "start": start, "end": end, "type": "word", "speaker_id": speaker}


def space(start=0.0):
    return {"text": " ", "start": start, "end": start, "type": "spacing"}


class SegmentTests(unittest.TestCase):
    def test_words_join_into_one_segment_per_speaker_turn(self):
        words = [word("Hi", 0.0, 0.3), space(), word("there.", 0.4, 0.8),
                 space(), word("Hello!", 1.0, 1.4, "speaker_1"),
                 space(), word("Hi", 1.5, 1.7)]
        self.assertEqual(words_to_segments(words, diarize=True), [
            {"start": 0.0, "end": 0.8, "text": "Hi there.", "speaker": "SPEAKER_00"},
            {"start": 1.0, "end": 1.4, "text": "Hello!", "speaker": "SPEAKER_01"},
            {"start": 1.5, "end": 1.7, "text": "Hi", "speaker": "SPEAKER_00"},
        ])

    def test_a_pause_starts_a_new_segment(self):
        words = [word("One.", 0.0, 0.5), space(), word("Two.", 0.5 + elevenlabs.PAUSE, 2.0)]
        segments = words_to_segments(words, diarize=True)
        self.assertEqual([s["text"] for s in segments], ["One.", "Two."])

    def test_a_short_gap_does_not(self):
        words = [word("One", 0.0, 0.5), space(), word("two", 0.5 + elevenlabs.PAUSE - 0.1, 2.0)]
        self.assertEqual([s["text"] for s in words_to_segments(words, diarize=True)],
                         ["One two"])

    def test_long_segment_breaks_at_a_sentence_end(self):
        words, t = [], 0.0
        for i in range(80):  # 0.5 s per word, every fifth one ends a sentence
            words += [word("end." if i % 5 == 4 else "word", t, t + 0.5), space()]
            t += 0.5
        segments = words_to_segments(words, diarize=True)
        self.assertGreater(len(segments), 1)
        for seg in segments[:-1]:
            self.assertTrue(seg["text"].endswith("end."))
            self.assertLessEqual(seg["end"] - seg["start"], elevenlabs.MAX_SEGMENT + 3)

    def test_without_diarize_there_are_no_speakers(self):
        words = [word("A", 0, 1, "speaker_0"), space(), word("B", 1, 2, "speaker_1")]
        self.assertEqual(words_to_segments(words, diarize=False),
                         [{"start": 0.0, "end": 2.0, "text": "A B"}])

    def test_audio_events_and_extra_spaces_are_dropped(self):
        words = [word("Ha", 0, 1), {"text": "(laughter)", "start": 1, "end": 2,
                                     "type": "audio_event"},
                 space(), space(), word("ok", 1.2, 1.5)]
        self.assertEqual(words_to_segments(words, diarize=True)[0]["text"], "Ha ok")

    def test_empty_words_give_an_empty_transcript(self):
        self.assertEqual(words_to_segments([], diarize=True), [])
        self.assertEqual(words_to_segments([space(), space()], diarize=True), [])

    def test_speaker_labels(self):
        self.assertEqual(speaker_label("speaker_0"), "SPEAKER_00")
        self.assertEqual(speaker_label("speaker_12"), "SPEAKER_12")
        self.assertEqual(speaker_label(None), "UNKNOWN")
        self.assertEqual(speaker_label("narrator"), "NARRATOR")


class UsageTests(unittest.TestCase):
    def test_usage_subtracts_the_reserve(self):
        c = client(*usage_replies(used=3000))
        usage = c.usage()
        self.assertEqual(usage["remaining"], 7000)
        self.assertEqual(usage["reserve"], 200)
        self.assertEqual(usage["available"], 6800)
        self.assertEqual(usage["available_minutes"], 170.0)
        self.assertRegex(usage["resets"], r"^\d{4}-\d{2}-\d{2}$")
        (m1, url1, kw1), (m2, url2, kw2) = c.http.calls
        self.assertEqual((m1, url1), ("GET", elevenlabs.API + "/user/subscription"))
        self.assertEqual(kw1["headers"], {"xi-api-key": "test-key"})
        self.assertEqual((m2, url2), ("GET", elevenlabs.API + "/usage/character-stats"))
        self.assertEqual(kw2["params"], {"start_unix": int(elevenlabs.month_before(RESET) * 1000),
                                         "end_unix": NOW * 1000,
                                         "breakdown_type": "product_type"})

    def test_every_product_counts_against_the_shared_pool(self):
        c = client(usage_replies()[0],
                   FakeResponse(body={"usage": {"STT": [1000, 400], "TTS": [100, 0]}}))
        self.assertEqual(c.usage()["used"], 1500)

    def test_limit_comes_from_the_account(self):
        sub = FakeResponse(body={"character_count": 0, "character_limit": 100000,
                                 "next_character_count_reset_unix": RESET})
        usage = client(sub, FakeResponse(body={"usage": {"STT": [1000]}})).usage()
        self.assertEqual((usage["limit"], usage["remaining"]), (100000, 99000))

    def test_character_count_is_a_floor(self):
        # If the stats ever miss text-to-speech, the subscription's count still counts.
        sub = FakeResponse(body={"character_count": 2500, "character_limit": 10000,
                                 "next_character_count_reset_unix": RESET})
        usage = client(sub, FakeResponse(body={"usage": {"STT": [1000]}})).usage()
        self.assertEqual(usage["used"], 2500)

    def test_fractional_usage_rounds_up(self):
        c = client(usage_replies()[0], FakeResponse(body={"usage": {"STT": [10.2, 0.1]}}))
        self.assertEqual(c.usage()["used"], 11)

    def test_nothing_used_yet(self):
        c = client(usage_replies()[0], FakeResponse(body={"time": [], "usage": {}}))
        self.assertEqual(c.usage()["used"], 0)

    def test_without_a_reset_date_the_month_starts_on_the_first(self):
        c = client(FakeResponse(body={"character_limit": 10000}),
                   FakeResponse(body={"usage": {"STT": [0]}}))
        usage = c.usage()
        self.assertIsNone(usage["resets"])
        start = c.http.calls[1][2]["params"]["start_unix"]
        self.assertEqual(start, int(elevenlabs.month_start(NOW) * 1000))

    def test_month_arithmetic(self):
        from datetime import datetime, timezone
        def ts(*args):
            return datetime(*args, tzinfo=timezone.utc).timestamp()
        self.assertEqual(elevenlabs.month_before(ts(2026, 12, 29, 12)), ts(2026, 11, 29, 12))
        self.assertEqual(elevenlabs.month_before(ts(2027, 3, 31)), ts(2027, 2, 28))
        self.assertEqual(elevenlabs.month_before(ts(2027, 1, 15)), ts(2026, 12, 15))
        self.assertEqual(elevenlabs.month_start(ts(2026, 12, 3, 16, 5)), ts(2026, 12, 1))

    def test_nothing_available_never_goes_negative(self):
        usage = client(*usage_replies(used=9990)).usage()
        self.assertEqual(usage["available"], 0)
        self.assertEqual(client(*usage_replies(used=12000)).usage()["remaining"], 0)

    def test_unreadable_usage(self):
        with self.assertRaisesRegex(PipelineError, "usage numbers"):
            client(usage_replies()[0], FakeResponse(body={"time": []})).usage()
        with self.assertRaisesRegex(PipelineError, "usage numbers"):
            client(FakeResponse(body={}), usage_replies()[1]).usage()
        with self.assertRaisesRegex(PipelineError, "usage numbers"):
            client(usage_replies()[0], FakeResponse(body={"usage": {"STT": ["x"]}})).usage()


class BudgetTests(unittest.TestCase):
    def test_estimate_rounds_up(self):
        c = client(credits_per_minute=40)
        self.assertEqual(c.estimate_credits(60), 40)
        self.assertEqual(c.estimate_credits(61), 41)
        self.assertEqual(c.estimate_credits(0), 0)

    def test_exactly_enough_fits(self):
        # 6,800 available = 170 minutes at 40 a minute.
        client(*usage_replies()).check_budget(170 * 60)

    def test_one_credit_short_is_refused(self):
        with self.assertRaises(BudgetExceeded) as ctx:
            client(*usage_replies()).check_budget(170 * 60 + 1)
        message = str(ctx.exception)
        self.assertIn("needs about 6,801 ElevenLabs credits", message)
        self.assertIn("only 6,800 are left this month (resets ", message)
        self.assertIn("keeping a 5-minute reserve", message)
        self.assertIn("Use Local instead", message)

    def test_the_reserve_is_what_makes_it_not_fit(self):
        no_reserve = client(*usage_replies(), reserve_minutes=0)
        no_reserve.check_budget(175 * 60)  # 7,000 credits: all that's left
        with self.assertRaises(BudgetExceeded) as ctx:
            client(*usage_replies()).check_budget(175 * 60)
        self.assertIsInstance(ctx.exception, PipelineError)

    def test_check_file_measures_the_length(self):
        c = client(*usage_replies())
        with mock.patch.object(elevenlabs, "audio_duration", return_value=90.0) as length:
            self.assertEqual(c.check_file(Path("ep.mp3")), 90.0)
        length.assert_called_once_with(Path("ep.mp3"))


class TranscribeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.audio = Path(tmp.name) / "episode.mp3"
        self.audio.write_bytes(b"mp3 bytes")

    def reply(self, words):
        return FakeResponse(body={"text": "...", "words": words})

    def test_uploads_the_original_file_with_the_settings(self):
        c = client(self.reply([word("Hi.", 0, 1)]), model="scribe_v3")
        with mock.patch.object(config, "LANGUAGE", "en"):
            segments = c.transcribe(self.audio, diarize=True, num_speakers=3)
        self.assertEqual(segments, [{"start": 0.0, "end": 1.0, "text": "Hi.",
                                     "speaker": "SPEAKER_00"}])
        method, url, kwargs = c.http.calls[0]
        self.assertEqual((method, url), ("POST", elevenlabs.API + "/speech-to-text"))
        self.assertEqual(kwargs["data"], {"model_id": "scribe_v3", "tag_audio_events": "false",
                                          "diarize": "true", "num_speakers": "3",
                                          "language_code": "en"})
        self.assertEqual(kwargs["uploaded"], ("episode.mp3", b"mp3 bytes"))

    def test_auto_language_and_no_speakers(self):
        c = client(self.reply([word("Hi.", 0, 1)]))
        with mock.patch.object(config, "LANGUAGE", "auto"):
            segments = c.transcribe(self.audio, diarize=False, num_speakers=3)
        data = c.http.calls[0][2]["data"]
        self.assertNotIn("language_code", data)
        self.assertNotIn("num_speakers", data)
        self.assertEqual(data["diarize"], "false")
        self.assertNotIn("speaker", segments[0])

    def test_speaker_count_is_kept_within_elevenlabs_limits(self):
        c = client(self.reply([]))
        c.transcribe(self.audio, num_speakers=50)
        self.assertEqual(c.http.calls[0][2]["data"]["num_speakers"], "32")

    def test_reply_without_words_is_an_error(self):
        with self.assertRaisesRegex(PipelineError, "couldn't read"):
            client(FakeResponse(body={"text": "hi"})).transcribe(self.audio)


class ErrorTests(unittest.TestCase):
    def assert_message(self, reply, *expected):
        with self.assertRaises(PipelineError) as ctx:
            client(reply).usage()
        for text in expected:
            self.assertIn(text, str(ctx.exception))
        self.assertNotIsInstance(ctx.exception, BudgetExceeded)

    def test_wrong_key(self):
        self.assert_message(FakeResponse(401, {"detail": {"status": "invalid_api_key",
                                                          "message": "Invalid API key"}}),
                            "refused the API key", "ELEVENLABS_API_KEY")

    def test_key_without_permission(self):
        self.assert_message(
            FakeResponse(401, {"detail": {"status": "missing_permissions",
                                          "message": "missing user_read"}}),
            "missing a permission", "User (read)", "missing user_read")

    def test_rate_limited(self):
        self.assert_message(FakeResponse(429, {"detail": {"status": "too_many_concurrent",
                                                          "message": "Slow down"}}),
                            "Wait a little", "Slow down")

    def test_other_http_errors_include_elevenlabs_reason(self):
        self.assert_message(FakeResponse(422, {"detail": [{"msg": "file too large"}]}),
                            "HTTP 422", "file too large")
        self.assert_message(FakeResponse(500, text="<html>"), "HTTP 500")

    def test_network_down(self):
        self.assert_message(requests.ConnectionError("no route"), "Couldn't reach ElevenLabs")
        self.assert_message(requests.Timeout("slow"), "Couldn't reach ElevenLabs (Timeout)")

    def test_reply_that_isnt_json(self):
        self.assert_message(FakeResponse(200, None), "couldn't read")


class DefaultClientTests(unittest.TestCase):
    def test_no_key_means_no_client(self):
        with mock.patch.object(config, "ELEVENLABS_API_KEY", ""):
            self.assertIsNone(elevenlabs.default_client())

    def test_client_from_settings(self):
        with mock.patch.multiple(config, ELEVENLABS_API_KEY="k", ELEVENLABS_MODEL="scribe_v2",
                                 ELEVENLABS_CREDITS_PER_MINUTE=30,
                                 ELEVENLABS_RESERVE_MINUTES=10):
            c = elevenlabs.default_client()
        self.assertEqual((c.api_key, c.model, c.credits_per_minute, c.reserve_minutes),
                         ("k", "scribe_v2", 30, 10))

    def test_short_date(self):
        self.assertEqual(elevenlabs.short_date("2026-12-28"), "Dec 28")
        self.assertEqual(elevenlabs.short_date("2027-01-05"), "Jan 5")


if __name__ == "__main__":
    unittest.main()
