from __future__ import annotations


import pytest

from app.services.horoscope import fortune_rules


def _signal(key: str, current: str, x_bp: int, flow: str = "advance", priority: int = 1):
    return fortune_rules.Signal(
        key=key,
        current=current,
        birth="sun",
        aspect="trine" if x_bp > 0 else "square",
        aspect_priority=1,
        pair_priority=priority,
        flow=flow,
        q_bp=10_000 if x_bp > 0 else -10_000,
        k_bp=abs(x_bp),
        x_bp=x_bp,
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(-1.0, 0), (0.0, 0), (0.00005, 1), (0.5, 5000), (0.99995, 10_000), (2.0, 10_000)],
)
def test_strength_quantization_is_half_up_basis_points(raw, expected):
    assert fortune_rules.quantize_unit(raw) == expected


def test_score_is_symmetric_uses_zero_padding_and_reaches_extremes():
    assert fortune_rules.score_from_signed_sum(0) == 50
    assert fortune_rules.score_from_signed_sum(10_000) == 67
    assert fortune_rules.score_from_signed_sum(-10_000) == 33
    assert fortune_rules.score_from_signed_sum(30_000) == 100
    assert fortune_rules.score_from_signed_sum(-30_000) == 0
    for value in range(30_001):
        assert fortune_rules.score_from_signed_sum(value) + fortune_rules.score_from_signed_sum(-value) == 100


def test_all_decile_boundaries_are_fixed():
    scores = (0, 9, 10, 19, 20, 39, 40, 59, 60, 79, 80, 89, 90, 100)
    assert [fortune_rules.decile_for(score) for score in scores] == [
        "d00", "d00", "d10", "d10", "d20", "d30", "d40",
        "d50", "d60", "d70", "d80", "d80", "d90", "d90",
    ]


def test_select_top_three_deduplicates_current_and_ignores_fourth_signal():
    signals = [
        _signal("sun.strong", "sun", 9000, priority=1),
        _signal("sun.duplicate", "sun", 8000, priority=2),
        _signal("moon", "moon", 7000, priority=3),
        _signal("mars", "mars", 6000, priority=4),
        _signal("venus.fourth", "venus", -5000, priority=5),
    ]
    selected = fortune_rules.select_top_three(list(reversed(signals)))
    assert [signal.key for signal in selected] == ["sun.strong", "moon", "mars"]
    assert fortune_rules.score_signals(signals).signed_sum_bp == 22_000
