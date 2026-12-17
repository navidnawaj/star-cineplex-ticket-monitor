"""Comprehensive unit and integration tests for Star Cineplex ticket monitor."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from config import Config, extract_movie_slug
from monitor import run_check_cycle, start_health_server
from notifier import NotificationManager, ResendEmailNotifier, TextbeltSmsNotifier, format_email_content, format_sms_content
from scraper import MovieInfo, ScraperBlockedError, Showtime, StarCineplexScraper, filter_shows
from state import MonitorState


def make_show(
    show_id: str = "show-1",
    date: str = "2026-12-21",
    time_str: str = "19:30",
    status: str = "Selling",
    available_seats: int = 50,
    total_seats: int = 200,
    venue_name: str = "Bashundhara City, Dhaka",
    hall_name: str = "Hall 1",
    fmt: str = "3D",
) -> Showtime:
    return Showtime(
        id=show_id,
        movie_id="movie-1",
        date=date,
        time=time_str,
        format=fmt,
        language="en",
        status=status,
        total_seats=total_seats,
        available_seats=available_seats,
        venue_id="venue-1",
        venue_name=venue_name,
        hall_id="hall-1",
        hall_name=hall_name,
    )


class FakeResponse:
    def __init__(self, status_code: int, json_data=None, headers=None, text: str = ""):
        self.status_code = status_code
        self._json = json_data
        self.headers = headers or {}
        self.text = text

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class TestConfigAndSlug(unittest.TestCase):
    def test_extract_slug_from_full_url_with_fragment(self):
        url = "https://starcineplex.com/movies/avengers-doomsday#showtimes"
        self.assertEqual(extract_movie_slug(url), "avengers-doomsday")

    def test_extract_slug_from_plain_slug_and_query(self):
        self.assertEqual(extract_movie_slug("avengers-doomsday?ref=home"), "avengers-doomsday")

    def test_invalid_slug_raises(self):
        with self.assertRaises(ValueError):
            extract_movie_slug("bad slug with spaces!")


class TestFiltering(unittest.TestCase):
    def test_filter_shows_applies_status_seats_dates_and_venues(self):
        shows = [
            make_show("s1", date="2026-12-20", status="Cancelled", available_seats=100),
            make_show("s2", date="2026-12-21", status="Selling", available_seats=0),
            make_show("s3", date="2026-12-21", status="Selling", available_seats=10, venue_name="Bashundhara City, Dhaka"),
            make_show("s4", date="2026-12-21", status="Selling", available_seats=10, venue_name="Bali Arcade, Chattogram"),
            make_show("s5", date="2026-12-22", status="Selling", available_seats=25, venue_name="Bashundhara City, Dhaka"),
        ]
        matched = filter_shows(
            shows,
            min_available_seats=1,
            target_dates=["2026-12-21"],
            target_venues=["bashundhara"],
        )
        self.assertEqual([s.id for s in matched], ["s3"])

    def test_filter_min_date(self):
        shows = [
            make_show("s1", date="2026-12-18", available_seats=5),
            make_show("s2", date="2026-12-21", available_seats=5),
        ]
        matched = filter_shows(shows, min_date="2026-12-21")
        self.assertEqual([s.id for s in matched], ["s2"])


class TestStatePersistence(unittest.TestCase):
    def test_detects_new_and_restocked_without_duplicates(self):
        state = MonitorState()
        s1 = make_show("s1", available_seats=10)

        # First detection -> s1 is newly released
        new1 = state.detect_newly_released([s1], min_seats=1)
        self.assertEqual([s.id for s in new1], ["s1"])
        state.mark_notified(new1)

        # Second poll with same show -> no duplicate alert
        new2 = state.detect_newly_released([s1], min_seats=1)
        self.assertEqual(new2, [])

        # Show sells out (0 seats / disappears from filtered list)
        new3 = state.detect_newly_released([], min_seats=1)
        self.assertEqual(new3, [])

        # Show restocks -> triggers alert again
        s1_restocked = make_show("s1", available_seats=3)
        new4 = state.detect_newly_released([s1_restocked], min_seats=1)
        self.assertEqual([s.id for s in new4], ["s1"])

    def test_save_and_load_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = MonitorState()
            state.mark_notified([make_show("s1", available_seats=42)])
            state.save(path)

            loaded = MonitorState.load(path)
            self.assertIn("s1", loaded.notified_shows)
            self.assertEqual(loaded.notified_shows["s1"]["available_seats"], 42)


class TestScraperAntiBlock(unittest.TestCase):
    def _make_scraper(self, responses: list[FakeResponse]):
        cfg = Config(poll_interval_seconds=30, cloudflare_cooldown_seconds=300, max_backoff_seconds=900)
        session = MagicMock()
        session.get.side_effect = responses
        return StarCineplexScraper(cfg, session=session), session

    def test_304_not_modified_uses_cached_shows(self):
        movie_payload = {"id": "m1", "slug": "avengers-doomsday", "title": {"en": "Avengers: Doomsday"}}
        venues_payload = [{"id": "v1", "name": {"en": "Bashundhara City"}}]
        halls_payload = [{"id": "h1", "name": {"en": "Hall 1"}}]
        shows_payload = [
            {
                "id": "sh1",
                "movieId": "m1",
                "venueId": "v1",
                "hallId": "h1",
                "date": "2026-12-21",
                "time": "19:30",
                "format": "3D",
                "language": "en",
                "status": "Selling",
                "totalSeats": 200,
                "availableSeats": 120,
            }
        ]
        scraper, session = self._make_scraper([
            FakeResponse(200, movie_payload),
            FakeResponse(200, venues_payload),
            FakeResponse(200, halls_payload),
            FakeResponse(200, shows_payload, headers={"ETag": '"abc123"'}),
            FakeResponse(304, None, headers={}),
        ])

        movie, shows1 = scraper.fetch_shows()
        self.assertEqual(movie.title, "Avengers: Doomsday")
        self.assertEqual(len(shows1), 1)
        self.assertEqual(shows1[0].venue_name, "Bashundhara City")

        # Second call gets 304 and sends If-None-Match
        _, shows2 = scraper.fetch_shows()
        self.assertEqual(len(shows2), 1)
        last_headers = session.get.call_args_list[-1].kwargs["headers"]
        self.assertEqual(last_headers.get("If-None-Match"), '"abc123"')

    def test_429_respects_retry_after_and_403_triggers_cloudflare_cooldown(self):
        movie_payload = {"id": "m1", "slug": "avengers-doomsday", "title": {"en": "Avengers: Doomsday"}}
        venues_payload = [{"id": "v1", "name": {"en": "Bashundhara City"}}]
        halls_payload = [{"id": "h1", "name": {"en": "Hall 1"}}]

        scraper, _ = self._make_scraper([
            FakeResponse(200, movie_payload),
            FakeResponse(200, venues_payload),
            FakeResponse(200, halls_payload),
            FakeResponse(429, None, headers={"Retry-After": "45"}),
            FakeResponse(403, None, headers={"CF-RAY": "12345"}, text="Cloudflare Attention Required"),
        ])

        with self.assertRaises(ScraperBlockedError) as ctx429:
            scraper.fetch_shows()
        self.assertEqual(ctx429.exception.retry_after, 45)
        sleep_429 = scraper.next_sleep_seconds(1, ctx429.exception)
        self.assertGreaterEqual(sleep_429, 45.0)

        with self.assertRaises(ScraperBlockedError) as ctx403:
            scraper.fetch_shows()
        self.assertTrue(ctx403.exception.is_cloudflare)
        sleep_403 = scraper.next_sleep_seconds(2, ctx403.exception)
        self.assertGreaterEqual(sleep_403, 300.0)


class TestNotificationsAndPipeline(unittest.TestCase):
    def test_formatting_and_failure_isolation(self):
        cfg = Config(email_enabled=False, twilio_enabled=False, http_sms_enabled=False)
        ch_ok = MagicMock()
        ch_ok.name = "email"
        ch_fail = MagicMock()
        ch_fail.name = "twilio_sms"
        ch_fail.send.side_effect = RuntimeError("Twilio timeout")

        mgr = NotificationManager(cfg, channels=[ch_fail, ch_ok])
        movie = MovieInfo(id="m1", slug="avengers-doomsday", title="Avengers: Doomsday")
        shows = [make_show("s1", available_seats=50)]

        subj, txt, html_body = format_email_content(movie, shows, cfg.movie_url)
        sms = format_sms_content(movie, shows, cfg.movie_url)
        self.assertIn("Avengers: Doomsday", subj)
        self.assertIn("Bashundhara City", txt)
        self.assertIn("Bashundhara City", html_body)
        self.assertIn("50 seats", sms)

        results = mgr.notify_release(movie, shows, dry_run=False)
        self.assertEqual(results, {"twilio_sms": False, "email": True})
        ch_ok.send.assert_called_once()

    def test_resend_email_notifier_posts_expected_payload(self):
        cfg = Config(
            resend_enabled=True,
            resend_api_key="re_test_123",
            resend_from="alerts@mail.navidnawaj.com",
            email_to=["navid.nawaj2015@gmail.com"],
        )
        session = MagicMock()
        session.post.return_value = FakeResponse(200, {"id": "email_123"})
        ch = ResendEmailNotifier(cfg, session=session)
        ch.send("Test Subject", "Plain", "<p>HTML</p>", "SMS")
        session.post.assert_called_once()
        call_kwargs = session.post.call_args.kwargs
        self.assertEqual(call_kwargs["json"]["from"], "alerts@mail.navidnawaj.com")
        self.assertEqual(call_kwargs["json"]["to"], ["navid.nawaj2015@gmail.com"])
        self.assertEqual(call_kwargs["headers"]["Authorization"], "Bearer re_test_123")

    def test_textbelt_sms_notifier_checks_success_flag(self):
        cfg = Config(textbelt_enabled=True, textbelt_phone="+8801700000000", textbelt_key="textbelt")
        session = MagicMock()
        session.post.side_effect = [
            FakeResponse(200, {"success": True, "textId": "tb_1"}),
            FakeResponse(200, {"success": False, "error": "Only one test text message is allowed per day"}),
        ]
        ch = TextbeltSmsNotifier(cfg, session=session)
        ch.send("Subj", "Plain", "<p>HTML</p>", "SMS alert")
        self.assertEqual(session.post.call_args_list[0].kwargs["json"]["phone"], "+8801700000000")

        with self.assertRaises(RuntimeError):
            ch.send("Subj", "Plain", "<p>HTML</p>", "SMS alert")

    def test_end_to_end_cycle_triggers_once_on_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Config(state_file=str(Path(tmp) / "state.json"))
            movie = MovieInfo(id="m1", slug="avengers-doomsday", title="Avengers: Doomsday")
            scraper = MagicMock()
            scraper.fetch_shows.side_effect = [
                (movie, [make_show("s1", available_seats=0)]),
                (movie, [make_show("s1", available_seats=0), make_show("s2", date="2026-12-21", available_seats=80)]),
                (movie, [make_show("s1", available_seats=0), make_show("s2", date="2026-12-21", available_seats=75)]),
            ]

            channel = MagicMock()
            channel.name = "email"
            notifier = NotificationManager(cfg, channels=[channel])
            state = MonitorState.load(cfg.state_file)

            # Cycle 1: all sold out -> no alert
            _, m1, r1 = run_check_cycle(scraper, state, notifier, cfg)
            self.assertEqual(len(m1), 0)
            self.assertEqual(len(r1), 0)
            channel.send.assert_not_called()

            # Cycle 2: s2 released -> 1 alert
            _, m2, r2 = run_check_cycle(scraper, state, notifier, cfg)
            self.assertEqual(len(m2), 1)
            self.assertEqual(len(r2), 1)
            channel.send.assert_called_once()

            # Cycle 3: s2 still open -> no duplicate alert
            _, m3, r3 = run_check_cycle(scraper, state, notifier, cfg)
            self.assertEqual(len(m3), 1)
            self.assertEqual(len(r3), 0)
            channel.send.assert_called_once()

    def test_health_server_returns_json_status(self):
        import urllib.request

        status = {"status": "ok", "notified_count": 2}
        server = start_health_server(0, status)
        try:
            port = server.server_address[1]
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(data["status"], "ok")
                self.assertEqual(data["notified_count"], 2)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
