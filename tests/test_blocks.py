from datetime import UTC, datetime, timedelta

from aw_notion.blocks import (
    AFKEvent,
    AWEvent,
    FocusBlock,
    afk_without_calls,
    call_spans,
    cluster_blocks,
    compute_focus_blocks,
)


def dt(offset_sec: float) -> datetime:
    """Helper: UTC datetime at base + offset_sec."""
    base = datetime(2026, 4, 11, 10, 0, 0, tzinfo=UTC)
    return base + timedelta(seconds=offset_sec)


def win(
    offset_sec: float,
    duration: float,
    app: str,
    title: str,
    url=None,
    note=None,
) -> AWEvent:
    return AWEvent(
        timestamp=dt(offset_sec),
        duration=duration,
        app=app,
        title=title,
        url=url,
        note=note,
    )


def afk(offset_sec: float, duration: float) -> AFKEvent:
    return AFKEvent(timestamp=dt(offset_sec), duration=duration, status="afk")


def test_single_event_above_minimum():
    events = [win(0, 200, "Code", "file.py")]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].app == "Code"
    assert blocks[0].title == "file.py"
    assert blocks[0].active_seconds == 200


def test_single_event_below_minimum_filtered():
    events = [win(0, 60, "Code", "file.py")]  # 60s < 120s min
    blocks = compute_focus_blocks(events, [])
    assert blocks == []


def test_same_app_title_gap_under_merge_threshold_merges():
    events = [
        win(0, 100, "Code", "file.py"),
        win(200, 100, "Code", "file.py"),  # gap = 100s < 180s → merge
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].active_seconds == 200


def test_same_app_title_gap_over_merge_threshold_splits():
    events = [
        win(0, 150, "Code", "file.py"),
        win(400, 150, "Code", "file.py"),  # gap = 250s > 180s → split
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 2


def test_different_app_creates_new_block():
    events = [
        win(0, 200, "Code", "file.py"),
        win(200, 200, "Chrome", "GitHub"),
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 2
    assert blocks[0].app == "Code"
    assert blocks[1].app == "Chrome"


def test_afk_event_filters_window_events():
    events = [
        win(0, 200, "Code", "file.py"),
        win(300, 200, "Code", "file.py"),  # during AFK
    ]
    afk_events = [afk(250, 400)]  # AFK from t=250 to t=650
    blocks = compute_focus_blocks(events, afk_events)
    assert len(blocks) == 1
    assert blocks[0].active_seconds == 200


def test_intra_event_afk_clipped_from_active_seconds():
    """H1 regression: one long window event spanning an AFK hole must count only
    its non-AFK time. 60-min focused window with a 50-min AFK hole → 10 min
    active (was: full 60 min, because only the start timestamp was AFK-checked)."""
    events = [win(0, 3600, "Claude", "Claude")]  # 60-min heartbeat-merged event
    afk_events = [afk(300, 3000)]  # AFK [t=300 .. t=3300] = 50 min idle inside it
    blocks = compute_focus_blocks(events, afk_events)
    assert len(blocks) == 1
    assert blocks[0].active_seconds == 600  # 3600 - 3000
    assert blocks[0].active_minutes() == 10
    # start_utc unchanged → signature/dedup stable
    assert blocks[0].start_utc == dt(0)


def test_event_starting_in_afk_keeps_only_active_tail():
    """An event that starts during AFK but has an active tail contributes only
    the tail (old code dropped it entirely on the start-timestamp check)."""
    events = [win(0, 600, "Code", "x")]  # [0, 600]
    afk_events = [afk(0, 400)]  # AFK covers [0, 400]
    blocks = compute_focus_blocks(events, afk_events)
    assert len(blocks) == 1
    assert blocks[0].active_seconds == 200  # 600 - 400


def test_partial_afk_overlap_subtracted_on_merge():
    """AFK clipping applies to merged events too: the idle slice is subtracted
    from the merged block's active total, not the wall span."""
    events = [
        win(0, 200, "Code", "file.py"),  # [0, 200] fully active
        win(300, 300, "Code", "file.py"),  # [300, 600], gap 100 < 180 → merge
    ]
    afk_events = [afk(400, 150)]  # AFK [400, 550] overlaps the 2nd event by 150s
    blocks = compute_focus_blocks(events, afk_events)
    assert len(blocks) == 1
    # 200 (first) + (300 - 150 afk) = 350
    assert blocks[0].active_seconds == 350
    assert blocks[0].end_utc == dt(600)  # wall end unchanged


def test_afk_hard_boundary_separates_blocks():
    events = [
        win(0, 150, "Code", "file.py"),
        win(800, 150, "Code", "file.py"),  # gap = 650s > 600s threshold
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 2


def test_url_preserved_in_block():
    events = [win(0, 200, "Chrome", "GitHub", url="https://github.com/x/y")]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].url == "https://github.com/x/y"


def test_url_backfilled_from_later_merged_event():
    """
    If the first event in a merged run has no URL but a subsequent merged
    event does, the block must keep that URL. Regression guard: when
    web-watcher arrived late into a sequence of same-(app,title) window
    events, earlier aw-notion versions dropped the URL.
    """
    events = [
        win(0, 100, "Comet", "GitHub - Comet", url=None),
        win(150, 100, "Comet", "GitHub - Comet", url="https://github.com/x/y"),
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].url == "https://github.com/x/y"


def test_empty_events_returns_empty():
    assert compute_focus_blocks([], []) == []


def test_block_signature_is_stable():
    events = [win(0, 200, "Code", "file.py")]
    b1 = compute_focus_blocks(events, [])[0]
    b2 = compute_focus_blocks(events, [])[0]
    assert b1.signature() == b2.signature()


def test_block_active_minutes_rounds():
    events = [win(0, 190, "Code", "file.py")]  # 190s = 3.16 min → rounds to 3
    blocks = compute_focus_blocks(events, [])
    assert blocks[0].active_minutes() == 3


def test_note_preserved_in_block():
    events = [win(0, 200, "Claude", "Claude", note="Conversation about cats")]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].note == "Conversation about cats"


def test_note_backfilled_from_later_merged_event():
    events = [
        win(0, 100, "Claude", "Claude", note=None),
        win(150, 100, "Claude", "Claude", note="Conversation about cats"),
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].note == "Conversation about cats"


def test_note_not_in_signature():
    """Signature must be stable regardless of note — idempotency key is
    (app, title, start_utc) only."""
    e1 = [win(0, 200, "Claude", "Claude", note="First context")]
    e2 = [win(0, 200, "Claude", "Claude", note="Second context")]
    assert (
        compute_focus_blocks(e1, [])[0].signature() == compute_focus_blocks(e2, [])[0].signature()
    )


def test_multiple_afk_intervals_within_one_event_all_subtracted():
    """A single long window event spanning several AFK holes loses ALL of them
    (per-interval overlaps sum), not just the first."""
    events = [win(0, 600, "Code", "x")]  # 10-min focused window
    afk_events = [afk(60, 120), afk(300, 120)]  # two 2-min AFK holes inside it
    blocks = compute_focus_blocks(events, afk_events)
    assert len(blocks) == 1
    assert blocks[0].active_seconds == 360  # 600 - 120 - 120
    assert blocks[0].active_minutes() == 6


def test_duplicate_overlapping_afk_events_are_counted_once():
    """aw-server stores the same AFK span many times over (live bucket: ~1300
    overlapping afk events a day, e.g. dozens starting at 15:21:31.211 with
    equal duration). Summing each copy's overlap zeroed the active time of any
    window event touching an AFK span; the union must be subtracted once."""
    base = datetime(2026, 9, 29, 15, 0, tzinfo=UTC)
    window = [AWEvent(timestamp=base, duration=1800.0, app="Code", title="a.py")]
    afk = [
        AFKEvent(timestamp=base + timedelta(minutes=20), duration=600.0, status="afk")
        for _ in range(50)
    ] + [AFKEvent(timestamp=base + timedelta(minutes=25), duration=300.0, status="afk")]
    blocks = compute_focus_blocks(window, afk)
    assert [round(b.active_seconds) for b in blocks] == [1200]


def test_shorter_copy_of_an_event_does_not_pull_the_end_back():
    # aw-server can return two copies of one window event, long then short.
    events = [
        win(0, 774, "Claude", "chat"),
        win(0, 6, "Claude", "chat"),
    ]
    blocks = compute_focus_blocks(events, [])
    assert len(blocks) == 1
    assert blocks[0].end_utc == dt(774)


# --- cluster_blocks: glue pieces of one activity split by short interruptions ---


def blk(offset_sec, active, title, app="Claude", url=None, note=None, wall=None):
    return FocusBlock(
        app=app,
        title=title,
        start_utc=dt(offset_sec),
        end_utc=dt(offset_sec + (wall if wall is not None else active)),
        active_seconds=active,
        url=url,
        note=note,
    )


def test_cluster_glues_same_title_across_interruption():
    """Claude 3 min → Telegram → Claude 3 min is one 6-min activity; each piece
    alone would fall under the minimum and be dropped."""
    blocks = [blk(0, 180, "Claude"), blk(240, 180, "Claude")]
    [c] = cluster_blocks(blocks, gap_sec=1800)
    assert c.start_utc == dt(0)
    assert c.end_utc == dt(420)
    assert c.active_seconds == 360
    assert c.title == "Claude"


def test_cluster_splits_when_gap_exceeds_limit():
    blocks = [blk(0, 180, "Claude"), blk(180 + 1801, 180, "Claude")]
    assert len(cluster_blocks(blocks, gap_sec=1800)) == 2


def test_cluster_gap_is_measured_from_latest_end():
    blocks = [blk(0, 180, "a"), blk(180 + 1800, 180, "a")]
    assert len(cluster_blocks(blocks, gap_sec=1800)) == 1


def test_cluster_keys_web_pages_by_url_not_title():
    """Same key as the notion2git Pipedream merge: a page's window title changes
    (unread counters, "playing audio"), its URL doesn't."""
    blocks = [
        blk(0, 120, "(1) Video – Comet", app="Comet", url="https://y.t/v1"),
        blk(200, 120, "(2) Video – Comet", app="Comet", url="https://y.t/v1"),
    ]
    [c] = cluster_blocks(blocks, gap_sec=1800)
    assert c.title == "(1) Video – Comet"
    assert c.url == "https://y.t/v1"
    assert c.active_seconds == 240


def test_cluster_does_not_glue_different_urls_or_notes():
    blocks = [
        blk(0, 120, "t", app="Comet", url="https://a"),
        blk(200, 120, "t", app="Comet", url="https://b"),
        blk(400, 120, "Claude", note="chat 1"),
        blk(600, 120, "Claude", note="chat 2"),
    ]
    assert len(cluster_blocks(blocks, gap_sec=1800)) == 4


def test_cluster_placeholder_url_falls_back_to_title_key():
    """chrome://newtab etc. alias unrelated activities — key on title instead."""
    blocks = [
        blk(0, 120, "A", app="Comet", url="chrome://newtab/"),
        blk(200, 120, "B", app="Comet", url="chrome://newtab/"),
    ]
    assert len(cluster_blocks(blocks, gap_sec=1800)) == 2


def test_cluster_interleaved_activities_sorted_by_start():
    blocks = [blk(0, 120, "a"), blk(150, 120, "b"), blk(300, 120, "a")]
    out = cluster_blocks(blocks, gap_sec=1800)
    assert [(c.title, c.start_utc, c.active_seconds) for c in out] == [
        ("a", dt(0), 240),
        ("b", dt(150), 120),
    ]


def test_cluster_gap_zero_keeps_blocks_as_is():
    blocks = [blk(0, 180, "Claude"), blk(240, 180, "Claude")]
    assert cluster_blocks(blocks, gap_sec=0) == blocks


CALL = [r"^Call in progress", r"meet\.example\.com/\w+"]


def _minutes_with_calls(events, afk_events):
    spans = call_spans(events, CALL, gap_sec=1800)
    blocks = compute_focus_blocks(events, afk_without_calls(afk_events, spans), min_duration_sec=0)
    return {(b.app, b.title): b.active_minutes() for b in blocks}


def test_silence_on_a_call_window_counts():
    events = [win(0, 1200, "Browser", "Call in progress"), win(1200, 600, "Code", "a.py")]
    assert _minutes_with_calls(events, [afk(60, 1000)]) == {
        ("Browser", "Call in progress"): 20,
        ("Code", "a.py"): 10,
    }


def test_call_is_recognised_by_url_too():
    events = [win(0, 1200, "Browser", "Weekly", url="https://meet.example.com/abc")]
    assert _minutes_with_calls(events, [afk(0, 1200)]) == {("Browser", "Weekly"): 20}


def test_silence_in_another_window_counts_while_the_call_goes_on():
    """The user switches away from the call and only listens; the call window
    seen again within the gap proves the call was still on."""
    events = [
        win(0, 300, "Browser", "Call in progress"),
        win(300, 900, "Notes", "agenda"),
        win(1200, 60, "Browser", "CALL IN PROGRESS"),
    ]
    assert _minutes_with_calls(events, [afk(300, 900)])[("Notes", "agenda")] == 15


def test_silence_after_the_last_sight_of_the_call_is_still_away():
    events = [win(0, 300, "Browser", "Call in progress"), win(300, 900, "Notes", "agenda")]
    assert ("Notes", "agenda") not in _minutes_with_calls(events, [afk(300, 900)])


def test_two_calls_further_apart_than_the_gap_are_not_joined():
    events = [
        win(0, 300, "Browser", "Call in progress"),
        win(300, 1860, "Notes", "agenda"),
        win(2160, 300, "Browser", "Call in progress"),
    ]
    assert ("Notes", "agenda") not in _minutes_with_calls(events, [afk(300, 1860)])


def test_afk_around_a_call_is_only_cut_where_the_call_was():
    events = [
        win(0, 600, "Code", "a.py"),
        win(600, 600, "Browser", "Call in progress"),
        win(1200, 600, "Code", "b.py"),
    ]
    assert _minutes_with_calls(events, [afk(0, 1800)]) == {("Browser", "Call in progress"): 10}


def test_call_tab_left_open_for_hours_is_away():
    """Overlapping copies of one AFK span must not hide its real length."""
    events = [win(0, 8 * 3600, "Browser", "Call in progress")]
    copies = [afk(s, 3600) for s in range(0, 8 * 3600, 1800)]
    assert _minutes_with_calls(events, copies) == {}


def test_no_patterns_no_calls():
    assert call_spans([win(0, 1200, "Browser", "Call in progress")], [], gap_sec=1800) == []
