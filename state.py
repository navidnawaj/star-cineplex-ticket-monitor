"""Persistent state management for tracking notified showtimes."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from scraper import Showtime


@dataclass
class MonitorState:
    """Tracks which showtimes have been seen and notified."""

    # Map show_id -> {"available_seats": int, "notified_at": str, "date": str, "time": str}
    notified_shows: dict[str, dict] = field(default_factory=dict)
    # Map show_id -> last observed available_seats (for detecting 0 -> >0 restocks)
    last_seen_seats: dict[str, int] = field(default_factory=dict)
    last_checked_at: str = ""

    @classmethod
    def load(cls, path: str | Path) -> "MonitorState":
        file_path = Path(path)
        if not file_path.is_file():
            return cls()
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
            return cls(
                notified_shows=data.get("notified_shows", {}),
                last_seen_seats=data.get("last_seen_seats", {}),
                last_checked_at=data.get("last_checked_at", ""),
            )
        except (OSError, json.JSONDecodeError):
            return cls()

    def save(self, path: str | Path) -> None:
        file_path = Path(path)
        file_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "last_checked_at": self.last_checked_at,
            "notified_shows": self.notified_shows,
            "last_seen_seats": self.last_seen_seats,
        }
        tmp_path = file_path.with_suffix(file_path.suffix + ".tmp")
        tmp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp_path, file_path)

    def detect_newly_released(
        self,
        available_shows: Iterable[Showtime],
        min_seats: int = 1,
    ) -> list[Showtime]:
        """Return shows that newly became available and have not yet been alerted.

        A show triggers an alert if:
        1. It is currently Selling with available_seats >= min_seats, AND
        2. Either its show_id was never notified before, OR it had previously
           dropped below min_seats (sold out) and just restocked.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        self.last_checked_at = now_iso
        newly_released: list[Showtime] = []
        current_ids: set[str] = set()

        for show in available_shows:
            current_ids.add(show.id)
            prev_seats = self.last_seen_seats.get(show.id)

            if show.id not in self.notified_shows:
                newly_released.append(show)
            elif prev_seats is not None and prev_seats < min_seats and show.available_seats >= min_seats:
                # Previously sold out after an earlier notification, now restocked
                newly_released.append(show)

            self.last_seen_seats[show.id] = show.available_seats

        # Mark shows that disappeared or dropped to 0 as 0 in last_seen_seats
        for tracked_id in list(self.last_seen_seats.keys()):
            if tracked_id not in current_ids:
                self.last_seen_seats[tracked_id] = 0

        return newly_released

    def mark_notified(self, shows: Iterable[Showtime]) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        for show in shows:
            self.notified_shows[show.id] = {
                "date": show.date,
                "time": show.time,
                "venue": show.venue_name,
                "hall": show.hall_name,
                "format": show.format,
                "available_seats": show.available_seats,
                "notified_at": now_iso,
            }
            self.last_seen_seats[show.id] = show.available_seats
