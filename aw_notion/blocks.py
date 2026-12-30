import hashlib
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo


@dataclass
class AWEvent:
    timestamp: datetime  # UTC-aware
    duration: float  # seconds
    app: str
    title: str
    url: str | None = None
    note: str | None = None


@dataclass
class AFKEvent:
    timestamp: datetime  # UTC-aware
    duration: float  # seconds
    status: str  # "afk" | "not-afk"


@dataclass
class FocusBlock:
    app: str
    title: str
    start_utc: datetime
    end_utc: datetime
    active_seconds: float
    url: str | None = None
    note: str | None = None

    def start_local(self, tz: ZoneInfo) -> datetime:
        return self.start_utc.astimezone(tz)

    def end_local(self, tz: ZoneInfo) -> datetime:
        return self.end_utc.astimezone(tz)

    def active_minutes(self) -> int:
        return round(self.active_seconds / 60)

    def signature(self) -> str:
        raw = f"{self.app}|{self.title}|{self.start_utc.isoformat()}"
        return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _merge_intervals(
    intervals: list[tuple[datetime, datetime]],
) -> list[tuple[datetime, datetime]]:
    """Union of possibly-overlapping intervals, sorted and disjoint."""
    merged: list[list[datetime]] = []
    for s, e in sorted(intervals):
        if merged and s <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e)
        else:
            merged.append([s, e])
    return [(s, e) for s, e in merged]


def _afk_overlap_seconds(
    start: datetime, end: datetime, afk_intervals: list[tuple[datetime, datetime]]
) -> float:
    """Seconds of [start, end) covered by any AFK interval. `afk_intervals`
    must be disjoint (see _merge_intervals), so per-interval overlaps sum."""
    total = 0.0
    for a_s, a_e in afk_intervals:
        lo = start if start > a_s else a_s
        hi = end if end < a_e else a_e
        if hi > lo:
            total += (hi - lo).total_seconds()
    return total


# A longer silence is not listening: the call window was left open.
_MAX_CALL_SILENCE = timedelta(hours=2)


def call_spans(
    window_events: list[AWEvent], patterns: list[str], *, gap_sec: int
) -> list[tuple[datetime, datetime]]:
    """When the user was on a call: from one sight of a call window (title or
    URL matches a pattern) to the last one that follows within `gap_sec`. In
    between, other windows may be in front."""
    if not patterns:
        return []
    call = re.compile("|".join(f"(?:{p})" for p in patterns), re.IGNORECASE)
    gap = timedelta(seconds=gap_sec)
    seen = _merge_intervals(
        [
            (e.timestamp, e.timestamp + timedelta(seconds=e.duration))
            for e in window_events
            if call.search(e.title) or (e.url and call.search(e.url))
        ]
    )
    joined = _merge_intervals([(s, e + gap) for s, e in seen])
    return [(s, e - gap) for s, e in joined]


def afk_without_calls(
    afk_events: list[AFKEvent], calls: list[tuple[datetime, datetime]]
) -> list[AFKEvent]:
    """AFK events with the calls cut out: no input during a call is listening,
    not absence."""
    if not calls:
        return afk_events
    out = [e for e in afk_events if e.status != "afk"]
    away = _merge_intervals(
        [
            (e.timestamp, e.timestamp + timedelta(seconds=e.duration))
            for e in afk_events
            if e.status == "afk"
        ]
    )
    for start, end in away:
        cursor = start
        if end - start <= _MAX_CALL_SILENCE:
            for c_start, c_end in calls:
                if c_end <= cursor or c_start >= end:
                    continue
                if c_start > cursor:
                    out.append(AFKEvent(cursor, (c_start - cursor).total_seconds(), "afk"))
                cursor = min(c_end, end)
        if end > cursor:
            out.append(AFKEvent(cursor, (end - cursor).total_seconds(), "afk"))
    return out


def compute_focus_blocks(
    window_events: list[AWEvent],
    afk_events: list[AFKEvent],
    *,
    afk_threshold_sec: int = 600,
    merge_gap_sec: int = 180,
    min_duration_sec: int = 120,
) -> list[FocusBlock]:
    """Group window events into focus blocks, skipping AFK periods.

    A window event's contribution to active time is its duration MINUS any AFK
    overlap. The window watcher keeps a window "focused" while the user is away
    (it has no notion of AFK), so a single heartbeat-merged event can span long
    idle gaps; counting its raw duration inflated Duration. We clip each event
    to its non-AFK portion and drop events with no active time left. `start_utc`
    stays at the event timestamp so `signature()`/dedup are unaffected
    (invariant #9) — only the active-seconds total changes."""
    # aw-server stores the same AFK span many times over (overlapping copies,
    # ~1300 a day live), so union them or each copy is subtracted again.
    afk_intervals = _merge_intervals(
        [
            (e.timestamp, e.timestamp + timedelta(seconds=e.duration))
            for e in afk_events
            if e.status == "afk"
        ]
    )

    def active_sec(e: AWEvent) -> float:
        e_end = e.timestamp + timedelta(seconds=e.duration)
        return max(0.0, e.duration - _afk_overlap_seconds(e.timestamp, e_end, afk_intervals))

    active = sorted(
        ((e, active_sec(e)) for e in window_events),
        key=lambda pair: pair[0].timestamp,
    )
    active = [(e, a) for (e, a) in active if a > 0]

    if not active:
        return []

    blocks: list[FocusBlock] = []

    def new_block(e: AWEvent, ev_active: float) -> FocusBlock:
        return FocusBlock(
            app=e.app,
            title=e.title,
            start_utc=e.timestamp,
            end_utc=e.timestamp + timedelta(seconds=e.duration),
            active_seconds=ev_active,
            url=e.url,
            note=e.note,
        )

    def flush(b: FocusBlock) -> None:
        # Blocks shorter than min_duration (active time, not wall) drop on close.
        if b.active_seconds >= min_duration_sec:
            blocks.append(b)

    first, first_active = active[0]
    cur = new_block(first, first_active)

    for event, ev_active in active[1:]:
        gap_sec = (event.timestamp - cur.end_utc).total_seconds()
        same = event.app == cur.app and event.title == cur.title

        if gap_sec > afk_threshold_sec:  # (a) hard AFK boundary → close + start
            flush(cur)
            cur = new_block(event, ev_active)
        elif same and gap_sec <= merge_gap_sec:  # (b) same activity → extend
            # max: aw-server may return a shorter copy of the same event second
            cur.end_utc = max(cur.end_utc, event.timestamp + timedelta(seconds=event.duration))
            cur.active_seconds += ev_active
            if cur.url is None and event.url is not None:
                cur.url = event.url
            if cur.note is None and event.note is not None:
                cur.note = event.note
        else:  # (c) different activity → close + start
            flush(cur)
            cur = new_block(event, ev_active)

    flush(cur)
    return blocks


# URLs that alias unrelated activities (new tab, blank page) — keyed by title.
_PLACEHOLDER_URLS = ("", "/")
_PLACEHOLDER_URL_PREFIXES = ("chrome://", "about:", "edge://", "brave://", "comet://")


def _activity_key(b: FocusBlock) -> tuple[str, str, str, str]:
    """Same identity as the notion2git Pipedream merge (`_timelog_group_key`):
    a web page by URL (its window title changes — counters, "playing audio"),
    anything else by (title, app); note always, so different chats stay apart."""
    url = (b.url or "").strip()
    note = b.note or ""
    if url not in _PLACEHOLDER_URLS and not url.startswith(_PLACEHOLDER_URL_PREFIXES):
        return ("", note, "", url)
    return (b.title, note, b.app, "")


def cluster_blocks(blocks: list[FocusBlock], *, gap_sec: int) -> list[FocusBlock]:
    """Glue blocks of one activity split by short interruptions (a Telegram
    reply, a glance at another tab) into one, so the minimum-duration cut sees
    the whole activity instead of dropping every piece. Pieces join while the
    next starts within `gap_sec` of the latest end so far. The result spans
    first start → latest end and sums active time; title/app/url come from the
    first piece. `gap_sec <= 0` returns the blocks unchanged."""
    if gap_sec <= 0:
        return blocks
    gap = timedelta(seconds=gap_sec)
    open_by_key: dict[tuple[str, str, str, str], FocusBlock] = {}
    out: list[FocusBlock] = []
    for b in sorted(blocks, key=lambda b: b.start_utc):
        key = _activity_key(b)
        cur = open_by_key.get(key)
        if cur is not None and b.start_utc - cur.end_utc <= gap:
            cur.end_utc = max(cur.end_utc, b.end_utc)
            cur.active_seconds += b.active_seconds
            continue
        cur = replace(b)
        open_by_key[key] = cur
        out.append(cur)
    return out
