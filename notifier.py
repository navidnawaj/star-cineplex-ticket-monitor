"""Email and SMS notification dispatchers for Star Cineplex ticket alerts."""

from __future__ import annotations

import html
import json
import logging
import smtplib
from email.message import EmailMessage
from typing import Protocol

import requests

from config import Config
from scraper import MovieInfo, Showtime

logger = logging.getLogger(__name__)


def format_email_content(movie: MovieInfo, shows: list[Showtime], movie_url: str) -> tuple[str, str, str]:
    """Return (subject, plain_text, html_body) formatted cleanly for Gmail Primary tab."""
    dates = sorted({s.date for s in shows})
    branches = sorted({s.venue_name for s in shows})
    dates_label = ", ".join(dates[:3]) + ("..." if len(dates) > 3 else "")
    subject = (
        f"{movie.title} — {dates_label} showtimes are open "
        f"({len(shows)} shows, {len(branches)} branch{'es' if len(branches) != 1 else ''})"
    )

    lines = [
        f"Heads up — {movie.title} showtimes just opened for {dates_label} ({len(shows)} shows across {len(branches)} branches).",
        "",
        f"Showtimes page: {movie_url}",
        "",
    ]
    for s in shows[:60]:
        lines.append(
            f"- {s.date} {s.time} | {s.venue_name} ({s.hall_name}) | "
            f"{s.format or '2D'} | {s.available_seats}/{s.total_seats} seats | {s.booking_url}"
        )
    if len(shows) > 60:
        lines.append(f"... and {len(shows) - 60} more showtimes on {movie_url}")

    plain_text = "\n".join(lines)

    # Minimal personal-style HTML (avoids styled CTA buttons/tables that trigger Gmail Promotions)
    list_items = []
    for s in shows[:60]:
        list_items.append(
            f"<li>{html.escape(s.date)} <strong>{html.escape(s.time)}</strong> — "
            f"{html.escape(s.venue_name)} ({html.escape(s.hall_name)}, {html.escape(s.format or '2D')}) — "
            f"{s.available_seats}/{s.total_seats} seats "
            f"(<a href='{html.escape(s.booking_url)}'>seats</a>)</li>"
        )

    html_body = (
        "<div style=\"font-family:sans-serif;font-size:14px;color:#111;line-height:1.5;\">"
        f"<p>Heads up — <strong>{html.escape(movie.title)}</strong> showtimes just opened for "
        f"<strong>{html.escape(dates_label)}</strong> ({len(shows)} shows across {len(branches)} branches).</p>"
        f"<p>Showtimes link: <a href=\"{html.escape(movie_url)}\">{html.escape(movie_url)}</a></p>"
        f"<ul>{''.join(list_items)}</ul>"
        "</div>"
    )

    return subject, plain_text, html_body


def format_sms_content(movie: MovieInfo, shows: list[Showtime], movie_url: str) -> str:
    """Return a concise SMS alert message."""
    dates = sorted({s.date for s in shows})
    venues = sorted({s.venue_name.split(",")[0] for s in shows})
    sample = shows[0]
    venue_summary = ", ".join(venues[:2]) + (f" +{len(venues)-2}" if len(venues) > 2 else "")
    date_summary = ", ".join(dates[:2]) + (f" +{len(dates)-2}" if len(dates) > 2 else "")
    return (
        f"STAR CINEPLEX ALERT: {movie.title} tickets LIVE! "
        f"{len(shows)} show(s) on {date_summary} at {venue_summary}. "
        f"First: {sample.date} {sample.time} ({sample.available_seats} seats). "
        f"Book: {movie_url}"
    )


class NotifierChannel(Protocol):
    name: str

    def send(self, subject: str, plain_text: str, html_body: str, sms_text: str) -> None:
        ...


class ResendEmailNotifier:
    name = "resend_email"

    def __init__(self, config: Config, session: requests.Session | None = None) -> None:
        self.config = config
        self.session = session or requests.Session()

    def send(self, subject: str, plain_text: str, html_body: str, sms_text: str) -> None:
        if not self.config.resend_api_key:
            raise ValueError("RESEND_API_KEY is empty")
        if not self.config.resend_from:
            raise ValueError("RESEND_FROM is empty")
        if not self.config.email_to:
            raise ValueError("EMAIL_TO is empty")

        resp = self.session.post(
            "https://api.resend.com/emails",
            headers={
                "Authorization": f"Bearer {self.config.resend_api_key}",
                "Content-Type": "application/json",
            },
            json={
                "from": self.config.resend_from,
                "to": self.config.email_to,
                "subject": subject,
                "html": html_body,
                "text": plain_text,
            },
            timeout=15,
        )
        resp.raise_for_status()
        logger.info("Resend email alert sent to %s (id=%s)", self.config.email_to, resp.json().get("id"))


class EmailNotifier:
    name = "email"

    def __init__(self, config: Config) -> None:
        self.config = config

    def send(self, subject: str, plain_text: str, html_body: str, sms_text: str) -> None:
        if not self.config.email_to:
            raise ValueError("EMAIL_TO is empty")
        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = self.config.email_from or self.config.smtp_username
        msg["To"] = ", ".join(self.config.email_to)
        msg.set_content(plain_text)
        msg.add_alternative(html_body, subtype="html")

        if self.config.smtp_use_ssl:
            with smtplib.SMTP_SSL(self.config.smtp_host, self.config.smtp_port, timeout=20) as server:
                if self.config.smtp_username:
                    server.login(self.config.smtp_username, self.config.smtp_password)
                server.send_message(msg)
        else:
            with smtplib.SMTP(self.config.smtp_host, self.config.smtp_port, timeout=20) as server:
                server.ehlo()
                server.starttls()
                server.ehlo()
                if self.config.smtp_username:
                    server.login(self.config.smtp_username, self.config.smtp_password)
                server.send_message(msg)

        logger.info("Email alert sent to %s", self.config.email_to)


class TwilioSmsNotifier:
    name = "twilio_sms"

    def __init__(self, config: Config, session: requests.Session | None = None) -> None:
        self.config = config
        self.session = session or requests.Session()

    def send(self, subject: str, plain_text: str, html_body: str, sms_text: str) -> None:
        if not self.config.twilio_to_numbers:
            raise ValueError("TWILIO_TO_NUMBERS is empty")
        endpoint = (
            f"https://api.twilio.com/2010-04-01/Accounts/"
            f"{self.config.twilio_account_sid}/Messages.json"
        )
        for to_number in self.config.twilio_to_numbers:
            resp = self.session.post(
                endpoint,
                auth=(self.config.twilio_account_sid, self.config.twilio_auth_token),
                data={
                    "From": self.config.twilio_from_number,
                    "To": to_number,
                    "Body": sms_text,
                },
                timeout=15,
            )
            resp.raise_for_status()
            logger.info("Twilio SMS sent to %s", to_number)


class TextbeltSmsNotifier:
    """Textbelt SMS API (1 free SMS/day with key='textbelt')."""

    name = "textbelt_sms"

    def __init__(self, config: Config, session: requests.Session | None = None) -> None:
        self.config = config
        self.session = session or requests.Session()

    def send(self, subject: str, plain_text: str, html_body: str, sms_text: str) -> None:
        if not self.config.textbelt_phone:
            raise ValueError("TEXTBELT_PHONE is empty")
        resp = self.session.post(
            "https://textbelt.com/text",
            json={
                "phone": self.config.textbelt_phone,
                "message": sms_text,
                "key": self.config.textbelt_key or "textbelt",
            },
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("success"):
            raise RuntimeError(f"Textbelt SMS rejected: {data.get('error') or data}")
        logger.info("Textbelt SMS sent to %s (textId=%s)", self.config.textbelt_phone, data.get("textId"))


class HttpSmsNotifier:
    """Generic HTTP SMS gateway (works with BulkSMSBD, SSLWireless, Textbelt, webhooks)."""

    name = "http_sms"

    def __init__(self, config: Config, session: requests.Session | None = None) -> None:
        self.config = config
        self.session = session or requests.Session()

    def send(self, subject: str, plain_text: str, html_body: str, sms_text: str) -> None:
        headers = json.loads(self.config.http_sms_headers_json or "{}")
        url = self.config.http_sms_url.replace("{message}", requests.utils.quote(sms_text))

        if self.config.http_sms_method == "GET":
            resp = self.session.get(url, headers=headers, timeout=15)
        else:
            raw_tpl = self.config.http_sms_payload_template
            if raw_tpl:
                body_str = raw_tpl.replace("{message}", json.dumps(sms_text)[1:-1])
                if body_str.lstrip().startswith("{"):
                    headers.setdefault("Content-Type", "application/json")
                    resp = self.session.post(url, headers=headers, data=body_str.encode("utf-8"), timeout=15)
                else:
                    resp = self.session.post(url, headers=headers, data=body_str, timeout=15)
            else:
                resp = self.session.post(url, headers=headers, json={"message": sms_text, "subject": subject}, timeout=15)

        resp.raise_for_status()
        logger.info("HTTP SMS gateway dispatched successfully (status=%d)", resp.status_code)


class NotificationManager:
    """Coordinates Email and SMS delivery with per-channel error isolation."""

    def __init__(self, config: Config, channels: list[NotifierChannel] | None = None) -> None:
        self.config = config
        if channels is not None:
            self.channels = channels
        else:
            self.channels = []
            if config.resend_enabled:
                self.channels.append(ResendEmailNotifier(config))
            if config.email_enabled:
                self.channels.append(EmailNotifier(config))
            if config.twilio_enabled:
                self.channels.append(TwilioSmsNotifier(config))
            if config.textbelt_enabled:
                self.channels.append(TextbeltSmsNotifier(config))
            if config.http_sms_enabled:
                self.channels.append(HttpSmsNotifier(config))

    def notify_release(
        self,
        movie: MovieInfo,
        shows: list[Showtime],
        *,
        dry_run: bool = False,
    ) -> dict[str, bool]:
        subject, plain_text, html_body = format_email_content(movie, shows, self.config.movie_url)
        sms_text = format_sms_content(movie, shows, self.config.movie_url)
        return self._dispatch(subject, plain_text, html_body, sms_text, dry_run=dry_run)

    def send_test(self, *, dry_run: bool = False) -> dict[str, bool]:
        dummy_show = Showtime(
            id="00000000-0000-0000-0000-000000000000",
            movie_id="test-movie",
            date="2026-12-21",
            time="19:30",
            format="3D",
            language="en",
            status="Selling",
            total_seats=200,
            available_seats=120,
            venue_id="test-venue",
            venue_name="Bashundhara City, Dhaka",
            hall_id="test-hall",
            hall_name="Hall 1",
        )
        dummy_movie = MovieInfo(id="test-movie", slug=self.config.movie_slug, title="TEST ALERT: Star Cineplex Monitor")
        subject, plain_text, html_body = format_email_content(dummy_movie, [dummy_show], self.config.movie_url)
        sms_text = format_sms_content(dummy_movie, [dummy_show], self.config.movie_url)
        return self._dispatch(subject, plain_text, html_body, sms_text, dry_run=dry_run)

    def _dispatch(
        self,
        subject: str,
        plain_text: str,
        html_body: str,
        sms_text: str,
        *,
        dry_run: bool,
    ) -> dict[str, bool]:
        results: dict[str, bool] = {}
        if dry_run:
            logger.info("[DRY-RUN] Would send notifications:\n  Subject: %s\n  SMS: %s", subject, sms_text)
            for ch in self.channels:
                results[ch.name] = True
            return results

        if not self.channels:
            logger.warning("No notification channels are enabled! Configure Email or SMS in .env")
            return results

        for ch in self.channels:
            try:
                ch.send(subject, plain_text, html_body, sms_text)
                results[ch.name] = True
            except Exception as exc:
                logger.exception("Notification channel %s failed: %s", ch.name, exc)
                results[ch.name] = False

        return results
