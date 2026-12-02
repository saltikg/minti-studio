from app.video_shorts.services.clip_ranges import (
    clip_timing,
    effective_hook_ranges,
    resolve_clip_ranges,
)


def test_clip_timing_sums_kept_ranges_and_uses_outer_kept_words():
    timing = clip_timing(
        start=10,
        end=100,
        keep_ranges=[
            {"start": 12.25, "end": 20.5},
            {"start": 72.0, "end": 81.75},
        ],
    )

    assert timing is not None
    assert timing.start == 12.25
    assert timing.end == 81.75
    assert timing.duration == 18.0


def test_clip_timing_falls_back_to_contiguous_span():
    timing = clip_timing(start=15.5, end=29.75)

    assert timing is not None
    assert timing.start == 15.5
    assert timing.end == 29.75
    assert timing.duration == 14.25


def test_clip_timing_counts_hook_twice_but_uses_normal_part_bounds():
    timing = clip_timing(
        keep_ranges=[
            {"start": 20.0, "end": 25.0, "role": "hook", "transition": "flash"},
            {"start": 2.0, "end": 12.0},
            {"start": 20.0, "end": 30.0},
        ],
    )

    assert timing is not None
    assert timing.start == 2.0
    assert timing.end == 30.0
    assert timing.duration == 25.0


def test_resolver_preserves_hook_first_and_overlap():
    resolution = resolve_clip_ranges(
        start=2.0,
        end=30.0,
        keep_ranges=[
            {"start": 20.0, "end": 25.0, "role": "hook", "transition": "flash"},
            {"start": 2.0, "end": 12.0},
            {"start": 20.0, "end": 30.0},
        ],
        media_duration_seconds=60.0,
    )

    assert resolution.ok
    assert resolution.start == 2.0
    assert resolution.end == 30.0
    assert resolution.ranges[0]["role"] == "hook"
    assert resolution.ranges[0]["start"] == resolution.ranges[2]["start"]


def test_mid_clip_hook_replay_on_keeps_full_body_and_counts_hook_twice():
    ranges = [
        {"start": 4.0, "end": 6.0, "start_word_index": 4, "end_word_index": 5,
         "role": "hook", "hook_replay": True},
        {"start": 0.0, "end": 10.0, "start_word_index": 0, "end_word_index": 9},
    ]

    assert effective_hook_ranges(ranges) == ranges
    timing = clip_timing(keep_ranges=ranges)
    assert timing is not None
    assert timing.duration == 12.0


def test_mid_clip_hook_replay_off_skips_hook_words_in_body():
    ranges = [
        {"start": 4.0, "end": 6.0, "start_word_index": 4, "end_word_index": 5,
         "role": "hook", "hook_replay": False},
        {"start": 0.0, "end": 10.0, "start_word_index": 0, "end_word_index": 9},
    ]

    effective = effective_hook_ranges(ranges)
    assert [(part["start_word_index"], part["end_word_index"]) for part in effective] == [
        (4, 5), (0, 3), (6, 9),
    ]
    timing = clip_timing(keep_ranges=ranges)
    assert timing is not None
    assert timing.duration == 10.0


def test_first_sentence_hook_replay_off_has_no_back_to_back_duplicate():
    ranges = [
        {"start": 0.0, "end": 2.0, "start_word_index": 0, "end_word_index": 1,
         "role": "hook", "hook_replay": False},
        {"start": 0.0, "end": 10.0, "start_word_index": 0, "end_word_index": 9},
    ]

    effective = effective_hook_ranges(ranges)
    assert [(part["start_word_index"], part["end_word_index"]) for part in effective] == [
        (0, 1), (2, 9),
    ]
    timing = clip_timing(keep_ranges=ranges)
    assert timing is not None
    assert timing.duration == 10.0
