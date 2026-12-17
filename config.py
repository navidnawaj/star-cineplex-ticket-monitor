"""Configuration loader for Star Cineplex ticket monitor."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse


def load_dotenv(env_path: str | Path = ".env") -> None:
    """Load key=value pairs from a .env file into os.environ if not already set."""
    path = Path(env_path)
    if not path.is_file():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


def extract_movie_slug(movie_url_or_slug: str) -> str:
    """Extract movie slug from a Star Cineplex URL or return the slug directly."""
    raw = movie_url_or_slug.strip()
    if not raw:
        raise ValueError("MOVIE_URL / MOVIE_SLUG cannot be empty")
    if "://" in raw:
        parsed = urlparse(raw)
        parts = [p for p in parsed.path.split("/") if p]
        if "movies" in parts:
            idx = parts.index("movies")
            if idx + 1 < len(parts):
                return parts[idx + 1]
        if parts:
            return parts[-1]
        raise ValueError(f"Could not extract movie slug from URL: {raw}")
    # Strip leading/trailing slashes or fragments if user passed e.g. 'avengers-doomsday#showtimes'
    slug = raw.split("#", 1)[0].split("?", 1)[0].strip("/")
    if not re.match(r"^[a-z0-9][a-z0-9-]*$", slug):
        raise ValueError(f"Invalid movie slug: {slug!r}")
    return slug


def _parse_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_bool(value: str, default: bool = False) -> bool:
    if not value:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Config:
    # Target movie
    movie_url: str = "https://starcineplex.com/movies/avengers-doomsday#showtimes"
    movie_slug: str = "avengers-doomsday"
    api_base_url: str = "https://api.kichole.com"
    site_origin: str = "https://starcineplex.com"

    # Filtering
    target_dates: list[str] = field(default_factory=list)
    min_date: str = ""
    target_venues: list[str] = field(default_factory=list)
    min_available_seats: int = 1

    # Polling & Anti-Block
    poll_interval_seconds: int = 30
    poll_jitter_ratio: float = 0.25
    request_timeout_seconds: int = 15
    metadata_refresh_seconds: int = 3600
    max_backoff_seconds: int = 900
    cloudflare_cooldown_seconds: int = 300
    proxy_url: str = ""

    # State & Logging
    state_file: str = "state.json"
    log_file: str = "logs/monitor.log"

    # Email (Resend API)
    resend_enabled: bool = False
    resend_api_key: str = ""
    resend_from: str = ""

    # Email (SMTP)
    email_enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    smtp_use_ssl: bool = False
    smtp_username: str = ""
    smtp_password: str = ""
    email_from: str = ""
    email_to: list[str] = field(default_factory=list)

    # SMS (Twilio)
    twilio_enabled: bool = False
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    twilio_to_numbers: list[str] = field(default_factory=list)

    # SMS (Textbelt - 1 free SMS/day with key='textbelt')
    textbelt_enabled: bool = False
    textbelt_phone: str = ""
    textbelt_key: str = "textbelt"

    # SMS (Generic HTTP / BD Gateway e.g. BulkSMSBD, SSLWireless, custom webhook)
    http_sms_enabled: bool = False
    http_sms_url: str = ""
    http_sms_method: str = "POST"
    http_sms_headers_json: str = "{}"
    http_sms_payload_template: str = ""

    @classmethod
    def from_env(cls, env_path: str | Path = ".env") -> "Config":
        load_dotenv(env_path)
        movie_url = os.getenv(
            "MOVIE_URL",
            "https://starcineplex.com/movies/avengers-doomsday#showtimes",
        ).strip()
        movie_slug_raw = os.getenv("MOVIE_SLUG", "").strip() or movie_url
        movie_slug = extract_movie_slug(movie_slug_raw)

        smtp_user = os.getenv("SMTP_USERNAME", "").strip()
        email_to = _parse_csv(os.getenv("EMAIL_TO", ""))
        resend_key = os.getenv("RESEND_API_KEY", "").strip()
        resend_from = os.getenv("RESEND_FROM", "").strip()
        resend_enabled = _parse_bool(
            os.getenv("RESEND_ENABLED", ""),
            default=bool(resend_key and resend_from and email_to),
        )
        email_enabled = _parse_bool(
            os.getenv("EMAIL_ENABLED", ""),
            default=bool(smtp_user and os.getenv("SMTP_PASSWORD", "").strip() and email_to),
        )

        twilio_sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
        twilio_token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
        twilio_to = _parse_csv(os.getenv("TWILIO_TO_NUMBERS", ""))
        twilio_enabled = _parse_bool(
            os.getenv("TWILIO_ENABLED", ""),
            default=bool(twilio_sid and twilio_token and twilio_to),
        )

        textbelt_phone = os.getenv("TEXTBELT_PHONE", "").strip()
        textbelt_key = os.getenv("TEXTBELT_KEY", "textbelt").strip() or "textbelt"
        textbelt_enabled = _parse_bool(
            os.getenv("TEXTBELT_ENABLED", ""),
            default=bool(textbelt_phone),
        )

        http_sms_url = os.getenv("HTTP_SMS_URL", "").strip()
        http_sms_enabled = _parse_bool(
            os.getenv("HTTP_SMS_ENABLED", ""),
            default=bool(http_sms_url),
        )

        return cls(
            movie_url=movie_url,
            movie_slug=movie_slug,
            api_base_url=os.getenv("API_BASE_URL", "https://api.kichole.com").rstrip("/"),
            site_origin=os.getenv("SITE_ORIGIN", "https://starcineplex.com").rstrip("/"),
            target_dates=_parse_csv(os.getenv("TARGET_DATES", "")),
            min_date=os.getenv("MIN_DATE", "").strip(),
            target_venues=_parse_csv(os.getenv("TARGET_VENUES", "")),
            min_available_seats=max(1, int(os.getenv("MIN_AVAILABLE_SEATS", "1"))),
            poll_interval_seconds=max(10, int(os.getenv("POLL_INTERVAL_SECONDS", "30"))),
            poll_jitter_ratio=min(0.5, max(0.0, float(os.getenv("POLL_JITTER_RATIO", "0.25")))),
            request_timeout_seconds=max(5, int(os.getenv("REQUEST_TIMEOUT_SECONDS", "15"))),
            metadata_refresh_seconds=max(60, int(os.getenv("METADATA_REFRESH_SECONDS", "3600"))),
            max_backoff_seconds=max(60, int(os.getenv("MAX_BACKOFF_SECONDS", "900"))),
            cloudflare_cooldown_seconds=max(60, int(os.getenv("CLOUDFLARE_COOLDOWN_SECONDS", "300"))),
            proxy_url=os.getenv("PROXY_URL", "").strip(),
            state_file=os.getenv("STATE_FILE", "state.json").strip(),
            log_file=os.getenv("LOG_FILE", "logs/monitor.log").strip(),
            resend_enabled=resend_enabled,
            resend_api_key=resend_key,
            resend_from=resend_from,
            email_enabled=email_enabled,
            smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
            smtp_port=int(os.getenv("SMTP_PORT", "587")),
            smtp_use_ssl=_parse_bool(os.getenv("SMTP_USE_SSL", "false")),
            smtp_username=smtp_user,
            smtp_password=os.getenv("SMTP_PASSWORD", "").strip(),
            email_from=os.getenv("EMAIL_FROM", smtp_user).strip(),
            email_to=email_to,
            twilio_enabled=twilio_enabled,
            twilio_account_sid=twilio_sid,
            twilio_auth_token=twilio_token,
            twilio_from_number=os.getenv("TWILIO_FROM_NUMBER", "").strip(),
            twilio_to_numbers=twilio_to,
            textbelt_enabled=textbelt_enabled,
            textbelt_phone=textbelt_phone,
            textbelt_key=textbelt_key,
            http_sms_enabled=http_sms_enabled,
            http_sms_url=http_sms_url,
            http_sms_method=os.getenv("HTTP_SMS_METHOD", "POST").strip().upper(),
            http_sms_headers_json=os.getenv("HTTP_SMS_HEADERS_JSON", "{}").strip(),
            http_sms_payload_template=os.getenv("HTTP_SMS_PAYLOAD_TEMPLATE", "").strip(),
        )
