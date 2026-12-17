"""Senior-grade Star Cineplex (Kichole API) scraper with anti-block protections."""

from __future__ import annotations

import logging
import random
import time
from dataclasses import dataclass
from typing import Any, Optional

import requests

from config import Config

logger = logging.getLogger(__name__)

# Optional curl_cffi for Chrome JA3/JA4 TLS fingerprint impersonation
try:
    from curl_cffi import requests as curl_requests  # type: ignore

    HAS_CURL_CFFI = True
except ImportError:
    curl_requests = None
    HAS_CURL_CFFI = False


USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0",
]


class ScraperBlockedError(RuntimeError):
    """Raised when the upstream returns 403 / Cloudflare challenge or 429."""

    def __init__(self, message: str, retry_after: Optional[int] = None, is_cloudflare: bool = False):
        super().__init__(message)
        self.retry_after = retry_after
        self.is_cloudflare = is_cloudflare


@dataclass(frozen=True)
class MovieInfo:
    id: str
    slug: str
    title: str
    release_date: str = ""


@dataclass(frozen=True)
class Showtime:
    id: str
    movie_id: str
    date: str
    time: str
    format: str
    language: str
    status: str
    total_seats: int
    available_seats: int
    venue_id: str
    venue_name: str
    hall_id: str
    hall_name: str

    @property
    def booking_url(self) -> str:
        return f"https://starcineplex.com/shows/{self.id}/seats"


def _localized_name(value: Any, default: str = "Unknown") -> str:
    if isinstance(value, dict):
        return str(value.get("en") or value.get("bn") or default)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return default


def parse_retry_after(header_value: Optional[str]) -> Optional[int]:
    if not header_value:
        return None
    header_value = header_value.strip()
    if header_value.isdigit():
        return max(1, int(header_value))
    return None


def filter_shows(
    shows: list[Showtime],
    *,
    min_available_seats: int = 1,
    target_dates: Optional[list[str]] = None,
    min_date: str = "",
    target_venues: Optional[list[str]] = None,
) -> list[Showtime]:
    """Filter shows to only Selling shows with seats matching user criteria."""
    date_set = set(target_dates or [])
    venue_terms = [v.lower() for v in (target_venues or []) if v.strip()]

    matched: list[Showtime] = []
    for s in shows:
        if s.status.lower() != "selling":
            continue
        if s.available_seats < min_available_seats:
            continue
        if date_set and s.date not in date_set:
            continue
        if min_date and s.date < min_date:
            continue
        if venue_terms:
            venue_lc = s.venue_name.lower()
            if not any(term in venue_lc for term in venue_terms):
                continue
        matched.append(s)

    matched.sort(key=lambda x: (x.date, x.time, x.venue_name, x.hall_name))
    return matched


class StarCineplexScraper:
    """Anti-block API client for Star Cineplex (api.kichole.com)."""

    def __init__(self, config: Config, session: Optional[Any] = None) -> None:
        self.config = config
        self._user_agent = random.choice(USER_AGENTS)
        self._session = session if session is not None else self._build_session()

        self._movie: Optional[MovieInfo] = None
        self._venues: dict[str, str] = {}
        self._halls: dict[str, str] = {}
        self._metadata_fetched_at: float = 0.0

        # Conditional request cache for /inventory/api/shows
        self._shows_etag: Optional[str] = None
        self._shows_last_modified: Optional[str] = None
        self._cached_raw_shows: list[dict[str, Any]] = []

    def _build_session(self) -> Any:
        if HAS_CURL_CFFI:
            logger.debug("Using curl_cffi Session with Chrome TLS impersonation")
            s = curl_requests.Session(impersonate="chrome")
        else:
            logger.debug("Using requests.Session (install curl_cffi for TLS impersonation)")
            s = requests.Session()

        if self.config.proxy_url:
            s.proxies = {
                "http": self.config.proxy_url,
                "https": self.config.proxy_url,
            }
        return s

    def _headers(self, extra: Optional[dict[str, str]] = None) -> dict[str, str]:
        headers = {
            "User-Agent": self._user_agent,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "en-US,en;q=0.9",
            "Origin": self.config.site_origin,
            "Referer": f"{self.config.site_origin}/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
        }
        if extra:
            headers.update(extra)
        return headers

    def _get_json(self, url: str, extra_headers: Optional[dict[str, str]] = None) -> tuple[int, dict[str, str], Any]:
        resp = self._session.get(
            url,
            headers=self._headers(extra_headers),
            timeout=self.config.request_timeout_seconds,
        )
        status = resp.status_code
        headers = {k.lower(): v for k, v in resp.headers.items()}

        if status == 304:
            return 304, headers, None

        if status == 429:
            retry_after = parse_retry_after(headers.get("retry-after"))
            raise ScraperBlockedError(
                f"Rate limited (429) on {url}",
                retry_after=retry_after,
                is_cloudflare=False,
            )

        if status == 403:
            body_preview = (resp.text or "")[:300].lower()
            is_cf = "cloudflare" in body_preview or "cf-ray" in headers or "attention required" in body_preview
            # Rotate UA on next attempt
            self._user_agent = random.choice(USER_AGENTS)
            raise ScraperBlockedError(
                f"Forbidden (403) on {url} (cloudflare={is_cf})",
                retry_after=self.config.cloudflare_cooldown_seconds,
                is_cloudflare=is_cf,
            )

        resp.raise_for_status()
        return status, headers, resp.json()

    def refresh_metadata(self, force: bool = False) -> MovieInfo:
        """Fetch and cache movie info, venues, and halls."""
        now = time.monotonic()
        if (
            not force
            and self._movie is not None
            and (now - self._metadata_fetched_at) < self.config.metadata_refresh_seconds
        ):
            return self._movie

        movie_url = f"{self.config.api_base_url}/catalog/api/movies/{self.config.movie_slug}"
        _, _, movie_data = self._get_json(movie_url)
        self._movie = MovieInfo(
            id=movie_data["id"],
            slug=movie_data.get("slug", self.config.movie_slug),
            title=_localized_name(movie_data.get("title"), self.config.movie_slug),
            release_date=str(movie_data.get("releaseDate") or ""),
        )

        venues_url = f"{self.config.api_base_url}/catalog/api/venues"
        _, _, venues_data = self._get_json(venues_url)
        self._venues = {v["id"]: _localized_name(v.get("name"), v["id"]) for v in venues_data}

        halls_url = f"{self.config.api_base_url}/catalog/api/halls"
        _, _, halls_data = self._get_json(halls_url)
        self._halls = {h["id"]: _localized_name(h.get("name"), h["id"]) for h in halls_data}

        self._metadata_fetched_at = now
        logger.info(
            "Loaded metadata: movie=%r (id=%s), venues=%d, halls=%d",
            self._movie.title,
            self._movie.id,
            len(self._venues),
            len(self._halls),
        )
        return self._movie

    def fetch_shows(self) -> tuple[MovieInfo, list[Showtime]]:
        """Fetch all shows for the configured movie, using ETag/Last-Modified if available."""
        movie = self.refresh_metadata()

        extra: dict[str, str] = {}
        if self._shows_etag:
            extra["If-None-Match"] = self._shows_etag
        if self._shows_last_modified:
            extra["If-Modified-Since"] = self._shows_last_modified

        shows_url = f"{self.config.api_base_url}/inventory/api/shows?movieId={movie.id}"
        status, headers, payload = self._get_json(shows_url, extra_headers=extra or None)

        if status == 304:
            logger.debug("Shows endpoint returned 304 Not Modified (using cached %d shows)", len(self._cached_raw_shows))
            raw_shows = self._cached_raw_shows
        else:
            if "etag" in headers:
                self._shows_etag = headers["etag"]
            if "last-modified" in headers:
                self._shows_last_modified = headers["last-modified"]
            raw_shows = payload if isinstance(payload, list) else []
            self._cached_raw_shows = raw_shows

        shows: list[Showtime] = []
        unknown_meta = False
        for item in raw_shows:
            if item.get("movieId") != movie.id:
                continue
            venue_id = str(item.get("venueId") or "")
            hall_id = str(item.get("hallId") or "")
            if venue_id not in self._venues or hall_id not in self._halls:
                unknown_meta = True
            shows.append(
                Showtime(
                    id=str(item["id"]),
                    movie_id=movie.id,
                    date=str(item.get("date") or ""),
                    time=str(item.get("time") or ""),
                    format=str(item.get("format") or ""),
                    language=str(item.get("language") or ""),
                    status=str(item.get("status") or ""),
                    total_seats=int(item.get("totalSeats") or 0),
                    available_seats=int(item.get("availableSeats") or 0),
                    venue_id=venue_id,
                    venue_name=self._venues.get(venue_id, venue_id),
                    hall_id=hall_id,
                    hall_name=self._halls.get(hall_id, hall_id),
                )
            )

        if unknown_meta:
            logger.debug("Encountered unknown venue/hall ID; will refresh metadata on next cycle")
            self._metadata_fetched_at = 0.0

        return movie, shows

    def next_sleep_seconds(self, consecutive_failures: int = 0, blocked_error: Optional[ScraperBlockedError] = None) -> float:
        """Compute jittered sleep duration with exponential backoff on errors."""
        if blocked_error is not None:
            if blocked_error.retry_after:
                base = float(blocked_error.retry_after)
            elif blocked_error.is_cloudflare:
                base = float(self.config.cloudflare_cooldown_seconds)
            else:
                base = float(self.config.poll_interval_seconds) * (2 ** max(1, consecutive_failures))
            base = min(base, float(self.config.max_backoff_seconds))
            return base * random.uniform(1.0, 1.25)

        if consecutive_failures > 0:
            base = float(self.config.poll_interval_seconds) * (2 ** consecutive_failures)
            base = min(base, float(self.config.max_backoff_seconds))
            return base * random.uniform(0.9, 1.2)

        jitter = self.config.poll_jitter_ratio
        factor = random.uniform(1.0 - jitter, 1.0 + jitter)
        return max(5.0, self.config.poll_interval_seconds * factor)
