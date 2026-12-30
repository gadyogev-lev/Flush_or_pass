"""Server-side restroom filtering logic for S2 (User Story 20 - Task 53)."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TRUTHY_VALUES = {"1", "true", "yes", "on"}
TIME_RANGE_PATTERN = re.compile(
    r"(\d{1,2}):(\d{2})\s*[-–—]\s*(\d{1,2}):(\d{2})"
)
ALWAYS_OPEN_MARKERS = {"24/7", "24h", "24hours", "00:00-24:00", "00:00-23:59"}


def is_truthy_param(value: Any) -> bool:
    """Return True when a query parameter represents an enabled boolean filter."""
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in TRUTHY_VALUES


def parse_filter_params(args: Mapping[str, Any]) -> dict[str, bool]:
    """Extract normalized S2 filter flags from request query arguments."""
    return {
        "is_accessible": is_truthy_param(args.get("is_accessible")),
        "has_changing_table": is_truthy_param(args.get("has_changing_table")),
        "is_free": is_truthy_param(args.get("is_free")),
        "open_now": is_truthy_param(args.get("open_now")),
    }


def _last_weekday_of_month(year: int, month: int, weekday: int) -> int:
    """Return the day of month for the last occurrence of weekday (Mon=0..Sun=6)."""
    if month == 12:
        next_month = datetime(year + 1, 1, 1)
    else:
        next_month = datetime(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return (last_day - timedelta(days=offset)).day


def get_israel_now() -> datetime:
    """Return current local time in Asia/Jerusalem with a DST-aware fallback."""
    try:
        return datetime.now(ZoneInfo("Asia/Jerusalem"))
    except ZoneInfoNotFoundError:
        # Fallback when tzdata is absent in minimal container images:
        # Israel DST runs from the Friday before the last Sunday of March (02:00)
        # until the last Sunday of October (02:00).
        utc_now = datetime.now(timezone.utc)
        year = utc_now.year
        last_sunday_march = _last_weekday_of_month(year, 3, 6)
        dst_start_utc = datetime(year, 3, last_sunday_march, 0, 0, tzinfo=timezone.utc) - timedelta(days=2)
        last_sunday_october = _last_weekday_of_month(year, 10, 6)
        dst_end_utc = datetime(year, 10, last_sunday_october, 2, 0, tzinfo=timezone.utc) - timedelta(hours=3)
        offset_hours = 3 if dst_start_utc <= utc_now < dst_end_utc else 2
        return utc_now.astimezone(timezone(timedelta(hours=offset_hours)))


def _to_minutes(hour: int, minute: int) -> int | None:
    """Convert HH:MM into minutes since midnight (allowing 24:00 as 1440)."""
    if hour == 24 and minute == 0:
        return 24 * 60
    if 0 <= hour <= 23 and 0 <= minute <= 59:
        return hour * 60 + minute
    return None


def is_restroom_open_now(
    restroom: Mapping[str, Any],
    current_time: datetime | None = None,
) -> bool:
    """Evaluate whether a restroom is currently open based on 24/7 flag and hours.

    Supports:
    - Boolean `is_open_24_7` column
    - "24/7" text markers
    - Standard daytime ranges (e.g., "07:00-23:00")
    - Overnight ranges crossing midnight (e.g., "22:00-04:00")
    - Multiple ranges separated by comma or semicolon (e.g., "08:00-13:00, 16:00-21:00")
    """
    if bool(restroom.get("is_open_24_7")):
        return True

    raw_hours = str(restroom.get("opening_hours") or "").strip()
    if not raw_hours:
        return False

    normalized = re.sub(r"\s+", "", raw_hours).lower()
    if normalized in ALWAYS_OPEN_MARKERS or "24/7" in normalized:
        return True

    now = current_time or get_israel_now()
    now_minutes = now.hour * 60 + now.minute

    matches = TIME_RANGE_PATTERN.findall(raw_hours)
    if not matches:
        return False

    for start_h, start_m, end_h, end_m in matches:
        start_minutes = _to_minutes(int(start_h), int(start_m))
        end_minutes = _to_minutes(int(end_h), int(end_m))
        if start_minutes is None or end_minutes is None:
            continue

        # Equal start and end times (e.g., 00:00-00:00) denote 24-hour availability.
        if start_minutes == end_minutes:
            return True

        if start_minutes < end_minutes:
            # Standard same-day opening window.
            if start_minutes <= now_minutes < end_minutes:
                return True
        else:
            # Overnight window crossing midnight (e.g., 22:00-04:00).
            if now_minutes >= start_minutes or now_minutes < end_minutes:
                return True

    return False


def fetch_filtered_restrooms(
    supabase_client: Any,
    filters: Mapping[str, bool],
    current_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Query Supabase `restrooms` using strict AND logic across all active filters."""
    if not supabase_client:
        raise RuntimeError("Supabase client is not configured.")

    # Build a PostgREST query where chained .eq() clauses are combined with AND.
    query = supabase_client.table("restrooms").select("*")

    if filters.get("is_accessible"):
        query = query.eq("is_accessible", True)
    if filters.get("has_changing_table"):
        query = query.eq("has_changing_table", True)
    if filters.get("is_free"):
        query = query.eq("is_free", True)

    response = query.order("id").execute()
    rows: list[dict[str, Any]] = response.data or []

    now = current_time or get_israel_now()
    results: list[dict[str, Any]] = []

    for row in rows:
        open_status = is_restroom_open_now(row, now)
        # Apply "open_now" in strict AND conjunction with the Supabase query filters.
        if filters.get("open_now") and not open_status:
            continue

        enriched = dict(row)
        enriched["is_open_now"] = open_status
        results.append(enriched)

    return results
