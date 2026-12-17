"""Main CLI and monitoring loop for Star Cineplex ticket release alerts."""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

from config import Config
from notifier import NotificationManager
from scraper import MovieInfo, ScraperBlockedError, Showtime, StarCineplexScraper, filter_shows
from state import MonitorState

logger = logging.getLogger("cineplex_monitor")


def setup_logging(log_file: str, verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    root = logging.getLogger()
    root.setLevel(level)
    root.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")

    console = logging.StreamHandler(sys.stdout)
    console.setLevel(level)
    console.setFormatter(fmt)
    root.addHandler(console)

    if log_file:
        path = Path(log_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(path, maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8")
        file_handler.setLevel(level)
        file_handler.setFormatter(fmt)
        root.addHandler(file_handler)


def run_check_cycle(
    scraper: StarCineplexScraper,
    state: MonitorState,
    notifier: NotificationManager,
    config: Config,
    *,
    dry_run: bool = False,
) -> tuple[MovieInfo, list[Showtime], list[Showtime]]:
    """Run one scrape -> filter -> diff -> notify -> save cycle."""
    movie, all_shows = scraper.fetch_shows()
    matching = filter_shows(
        all_shows,
        min_available_seats=config.min_available_seats,
        target_dates=config.target_dates,
        min_date=config.min_date,
        target_venues=config.target_venues,
    )
    newly_released = state.detect_newly_released(matching, min_seats=config.min_available_seats)

    logger.info(
        "Checked %s: total_shows=%d, matching_available=%d, newly_released=%d",
        movie.title,
        len(all_shows),
        len(matching),
        len(newly_released),
    )

    if newly_released:
        results = notifier.notify_release(movie, newly_released, dry_run=dry_run)
        if not dry_run:
            # Mark notified if at least one channel succeeded, or if no channels are configured
            if not results or any(results.values()):
                state.mark_notified(newly_released)
            else:
                logger.error("All notification channels failed; will retry on next poll!")
    if not dry_run:
        state.save(config.state_file)

    return movie, matching, newly_released


def print_shows_summary(movie: MovieInfo, shows: list[Showtime]) -> None:
    print(f"\nMovie: {movie.title} (slug={movie.slug}, releaseDate={movie.release_date or 'N/A'})")
    if not shows:
        print("No currently Selling shows with available seats match your filters.")
        return
    print(f"Found {len(shows)} matching available show(s):")
    for s in shows[:25]:
        print(
            f"  - {s.date} {s.time} | {s.venue_name} ({s.hall_name}) | "
            f"{s.format or '2D'} | {s.available_seats}/{s.total_seats} seats"
        )
    if len(shows) > 25:
        print(f"  ... and {len(shows) - 25} more.")


def simulate_release(config: Config, notifier: NotificationManager, *, dry_run: bool) -> int:
    """Simulate a ticket release through the real formatting and notification pipeline."""
    movie = MovieInfo(id="sim-movie-id", slug=config.movie_slug, title=f"Simulated: {config.movie_slug}")
    sim_shows = [
        Showtime(
            id="sim-show-1",
            movie_id="sim-movie-id",
            date=config.target_dates[0] if config.target_dates else "2026-12-21",
            time="19:15",
            format="3D",
            language="en",
            status="Selling",
            total_seats=250,
            available_seats=248,
            venue_id="sim-venue-1",
            venue_name="Bashundhara City, Dhaka",
            hall_id="sim-hall-1",
            hall_name="Star Cineplex Hall 1",
        ),
        Showtime(
            id="sim-show-2",
            movie_id="sim-movie-id",
            date=config.target_dates[0] if config.target_dates else "2026-12-21",
            time="21:30",
            format="2D",
            language="en",
            status="Selling",
            total_seats=180,
            available_seats=180,
            venue_id="sim-venue-2",
            venue_name="SKS Tower, Mohakhali",
            hall_id="sim-hall-2",
            hall_name="VIP Hall",
        ),
    ]
    results = notifier.notify_release(movie, sim_shows, dry_run=dry_run)
    logger.info("Simulation dispatch results: %s", results)
    return 0 if (dry_run or not results or any(results.values())) else 1


def start_health_server(port: int, status_ref: dict) -> ThreadingHTTPServer:
    """Start a lightweight background HTTP server for cloud healthchecks & keep-alive."""

    class HealthHandler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = json.dumps(status_ref).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):  # noqa: A002
            # Silence noisy per-request HTTP access logs
            return

    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    logger.info("Healthcheck HTTP server listening on 0.0.0.0:%d (/health)", port)
    return server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Star Cineplex ticket release monitor (Email + SMS).")
    parser.add_argument("--env", default=".env", help="Path to .env file (default: .env)")
    parser.add_argument("--once", action="store_true", help="Run a single live check and exit")
    parser.add_argument("--dry-run", action="store_true", help="Do not send real emails/SMS or write state.json")
    parser.add_argument("--test-notify", action="store_true", help="Send a test Email & SMS and exit")
    parser.add_argument("--simulate-release", action="store_true", help="Run pipeline with simulated release data")
    parser.add_argument("--max-runtime", type=int, default=0, help="Stop cleanly after N seconds (0 = run forever)")
    parser.add_argument("--port", type=int, default=int(os.getenv("PORT", "0") or 0), help="Optional HTTP healthcheck port")
    parser.add_argument("-v", "--verbose", action="store_true", help="Enable debug logging")
    args = parser.parse_args(argv)

    config = Config.from_env(args.env)
    setup_logging(config.log_file, verbose=args.verbose)

    notifier = NotificationManager(config)

    if args.test_notify:
        results = notifier.send_test(dry_run=args.dry_run)
        print("Test notification results:", results)
        return 0 if (args.dry_run or any(results.values())) else 1

    if args.simulate_release:
        return simulate_release(config, notifier, dry_run=args.dry_run)

    scraper = StarCineplexScraper(config)
    state = MonitorState.load(config.state_file)

    if args.once:
        movie, matching, _ = run_check_cycle(scraper, state, notifier, config, dry_run=args.dry_run)
        print_shows_summary(movie, matching)
        return 0

    stop_requested = False

    def _handle_signal(signum, _frame):
        nonlocal stop_requested
        logger.info("Received signal %s; shutting down gracefully...", signum)
        stop_requested = True

    signal.signal(signal.SIGINT, _handle_signal)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_signal)

    logger.info(
        "Starting monitor for slug=%r (poll=%ds ±%.0f%%, dry_run=%s)",
        config.movie_slug,
        config.poll_interval_seconds,
        config.poll_jitter_ratio * 100,
        args.dry_run,
    )

    status_ref: dict = {
        "status": "starting",
        "movie_slug": config.movie_slug,
        "last_checked_at": state.last_checked_at,
        "notified_count": len(state.notified_shows),
        "consecutive_failures": 0,
    }
    health_server = start_health_server(args.port, status_ref) if args.port > 0 else None

    consecutive_failures = 0
    run_deadline = (time.monotonic() + args.max_runtime) if args.max_runtime > 0 else None
    while not stop_requested:
        if run_deadline is not None and time.monotonic() >= run_deadline:
            logger.info("Reached max-runtime (%ds); exiting cleanly.", args.max_runtime)
            break
        blocked_err: ScraperBlockedError | None = None
        try:
            run_check_cycle(scraper, state, notifier, config, dry_run=args.dry_run)
            consecutive_failures = 0
            status_ref["status"] = "ok"
        except ScraperBlockedError as exc:
            consecutive_failures += 1
            blocked_err = exc
            status_ref["status"] = "backoff"
            logger.warning("Anti-block triggered (%s). Backing off safely.", exc)
        except Exception as exc:
            consecutive_failures += 1
            status_ref["status"] = "error"
            logger.exception("Poll cycle failed (attempt #%d): %s", consecutive_failures, exc)

        status_ref["last_checked_at"] = state.last_checked_at
        status_ref["notified_count"] = len(state.notified_shows)
        status_ref["consecutive_failures"] = consecutive_failures

        sleep_for = scraper.next_sleep_seconds(consecutive_failures, blocked_err)
        if run_deadline is not None:
            remaining = run_deadline - time.monotonic()
            if remaining <= 1.0:
                logger.info("Reached max-runtime (%ds); exiting cleanly.", args.max_runtime)
                break
            sleep_for = min(sleep_for, remaining)
        logger.debug("Sleeping %.1fs before next poll...", sleep_for)

        # Sleep in 1s increments so Ctrl+C exits promptly
        deadline = time.monotonic() + sleep_for
        while not stop_requested and time.monotonic() < deadline:
            time.sleep(min(1.0, max(0.0, deadline - time.monotonic())))

    if health_server is not None:
        health_server.shutdown()
    logger.info("Monitor stopped.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
