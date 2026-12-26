"""
Zero-dependency stdlib trigger & 5-field cron evaluator with IANA timezone support.

Supports:
  - `once`: ISO-8601 timestamp (naive interpreted in `timezone_name`) or positive float epoch
  - `interval`: integer seconds (`60` .. `31_536_000`)
  - `cron`: standard 5-field `minute hour dom month dow` (`*`, `*/n`, `a-b`, `a-b/n`, lists;
    DOW `0` and `7` both mean Sunday; DST-safe via `zoneinfo.ZoneInfo`)
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 31_536_000  # 365 days

TriggerKind = Literal["once", "interval", "cron"]


@dataclass(frozen=True)
class ParsedCron:
    expression: str
    minutes: frozenset[int]
    hours: frozenset[int]
    doms: frozenset[int]
    months: frozenset[int]
    dows: frozenset[int]  # 0=Sunday .. 6=Saturday
    dom_wildcard: bool
    dow_wildcard: bool


def validate_timezone(tz_name: str) -> tzinfo:
    """Validate an IANA timezone name and return its timezone object."""
    clean = (tz_name or "").strip()
    if not clean:
        raise ValueError("Timezone name cannot be empty.")
    try:
        return ZoneInfo(clean)
    except (ZoneInfoNotFoundError, KeyError, ValueError) as exc:
        if clean.upper() in ("UTC", "ETC/UTC", "GMT"):
            return UTC
        raise ValueError(f"Invalid IANA timezone: {clean!r}") from exc


def _parse_cron_field(
    raw: str,
    *,
    name: str,
    min_val: int,
    max_val: int,
    is_dow: bool = False,
) -> tuple[frozenset[int], bool]:
    token = raw.strip()
    if not token:
        raise ValueError(f"Cron field '{name}' cannot be empty.")
    is_wildcard = token == "*" or token.startswith("*/")
    values: set[int] = set()

    for part in token.split(","):
        p = part.strip()
        if not p:
            raise ValueError(f"Empty list entry in cron field '{name}': {raw!r}")
        step = 1
        if "/" in p:
            base, step_s = p.split("/", 1)
            if "/" in step_s or not step_s.isdigit():
                raise ValueError(f"Invalid step in cron field '{name}': {p!r}")
            step = int(step_s)
            if step <= 0:
                raise ValueError(f"Step must be >= 1 in cron field '{name}': {p!r}")
            p = base.strip()

        if p == "*":
            lo, hi = min_val, max_val
        elif "-" in p:
            lo_s, hi_s = p.split("-", 1)
            if "-" in hi_s or not lo_s.isdigit() or not hi_s.isdigit():
                raise ValueError(f"Invalid range in cron field '{name}': {p!r}")
            lo, hi = int(lo_s), int(hi_s)
            if lo < min_val or hi > max_val or lo > hi:
                raise ValueError(
                    f"Range {lo}-{hi} out of bounds ({min_val}-{max_val}) in cron field '{name}'"
                )
        else:
            if not p.isdigit():
                raise ValueError(f"Invalid value in cron field '{name}': {p!r}")
            val = int(p)
            if val < min_val or val > max_val:
                raise ValueError(
                    f"Value {val} out of bounds ({min_val}-{max_val}) in cron field '{name}'"
                )
            lo = val
            hi = max_val if "/" in part else val

        for v in range(lo, hi + 1, step):
            values.add(0 if (is_dow and v == 7) else v)

    if not values:
        raise ValueError(f"No valid values parsed for cron field '{name}': {raw!r}")
    return frozenset(values), is_wildcard


def parse_cron_expression(expr: str) -> ParsedCron:
    """Strictly parse a 5-field cron expression (`minute hour dom month dow`)."""
    clean = " ".join((expr or "").strip().split())
    parts = clean.split(" ") if clean else []
    if len(parts) != 5:
        raise ValueError(
            f"Cron expression must have exactly 5 fields (minute hour dom month dow), got {len(parts)}: {expr!r}"
        )
    minutes, _ = _parse_cron_field(parts[0], name="minute", min_val=0, max_val=59)
    hours, _ = _parse_cron_field(parts[1], name="hour", min_val=0, max_val=23)
    doms, dom_wc = _parse_cron_field(parts[2], name="dom", min_val=1, max_val=31)
    months, _ = _parse_cron_field(parts[3], name="month", min_val=1, max_val=12)
    dows, dow_wc = _parse_cron_field(parts[4], name="dow", min_val=0, max_val=7, is_dow=True)
    return ParsedCron(
        expression=clean,
        minutes=minutes,
        hours=hours,
        doms=doms,
        months=months,
        dows=dows,
        dom_wildcard=dom_wc,
        dow_wildcard=dow_wc,
    )


def _cron_day_matches(cron: ParsedCron, dt: datetime) -> bool:
    # Python weekday(): Monday=0 .. Sunday=6 -> cron DOW: Sunday=0 .. Saturday=6
    cron_dow = (dt.weekday() + 1) % 7
    dom_ok = dt.day in cron.doms
    dow_ok = cron_dow in cron.dows
    if cron.dom_wildcard and cron.dow_wildcard:
        return True
    if cron.dom_wildcard:
        return dow_ok
    if cron.dow_wildcard:
        return dom_ok
    # Standard Vixie cron semantics: OR when both dom and dow are restricted
    return dom_ok or dow_ok


def compute_next_run_at(
    trigger_kind: TriggerKind,
    trigger_spec: str,
    *,
    timezone_name: str = "UTC",
    after_ts: float | None = None,
) -> float | None:
    """
    Validate trigger inputs and compute the next UTC epoch timestamp strictly after `after_ts`
    (or `None` for a `once` trigger that is already at/past `after_ts`).
    """
    tz = validate_timezone(timezone_name)
    base_ts = float(time.time() if after_ts is None else after_ts)
    spec = (trigger_spec or "").strip()

    if trigger_kind == "once":
        if not spec:
            raise ValueError("`once` trigger requires an ISO-8601 timestamp or positive epoch seconds.")
        target_ts: float | None = None
        try:
            num = float(spec)
            if not math.isfinite(num):
                raise ValueError(f"`once` epoch timestamp must be finite: {spec!r}")
            if num > 0:
                target_ts = num
            else:
                raise ValueError("`once` epoch timestamp must be positive.")
        except ValueError as exc:
            if "must be positive" in str(exc) or "must be finite" in str(exc):
                raise
            # Parse ISO-8601 string
            iso_norm = spec[:-1] + "+00:00" if spec.endswith("Z") else spec
            try:
                parsed_dt = datetime.fromisoformat(iso_norm)
            except ValueError as iso_exc:
                raise ValueError(f"Invalid `once` timestamp: {spec!r}") from iso_exc
            if parsed_dt.tzinfo is None:
                parsed_dt = parsed_dt.replace(tzinfo=tz)
            target_ts = parsed_dt.timestamp()
        return target_ts if target_ts > base_ts else None

    if trigger_kind == "interval":
        if not spec or not spec.lstrip("+").isdigit():
            raise ValueError(f"Invalid `interval` seconds (must be integer): {spec!r}")
        seconds = int(spec)
        if seconds < MIN_INTERVAL_S or seconds > MAX_INTERVAL_S:
            raise ValueError(
                f"`interval` seconds must be between {MIN_INTERVAL_S} and {MAX_INTERVAL_S}, got {seconds}."
            )
        return base_ts + float(seconds)

    if trigger_kind == "cron":
        cron = parse_cron_expression(spec)
        # Start strictly at the next whole minute after base_ts in local timezone
        base_local = datetime.fromtimestamp(base_ts, tz=tz)
        cand = base_local.replace(second=0, microsecond=0) + timedelta(minutes=1)
        limit = cand + timedelta(days=366 * 4)

        while cand < limit:
            if cand.month not in cron.months:
                next_year = cand.year + (1 if cand.month == 12 else 0)
                next_month = 1 if cand.month == 12 else cand.month + 1
                cand = datetime(next_year, next_month, 1, 0, 0, tzinfo=tz)
                continue
            if not _cron_day_matches(cron, cand):
                nxt_day = (cand + timedelta(days=1)).date()
                cand = datetime(nxt_day.year, nxt_day.month, nxt_day.day, 0, 0, tzinfo=tz)
                continue
            if cand.hour not in cron.hours:
                cand = (cand + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
                continue
            if cand.minute not in cron.minutes:
                cand = cand + timedelta(minutes=1)
                continue
            # DST spring-forward check: verify wall-clock time actually exists in `tz`
            ts = cand.timestamp()
            roundtrip = datetime.fromtimestamp(ts, tz=tz)
            if (
                roundtrip.hour == cand.hour
                and roundtrip.minute == cand.minute
                and roundtrip.day == cand.day
                and ts > base_ts
            ):
                return ts
            cand = cand + timedelta(minutes=1)

        raise ValueError(f"Cron expression did not produce a valid fire time within 4 years: {spec!r}")

    raise ValueError(f"Unsupported trigger_kind: {trigger_kind!r}")
