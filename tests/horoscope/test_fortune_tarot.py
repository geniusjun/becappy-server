"""Independent card selection, whole-paragraph provenance and rollback contracts."""
from __future__ import annotations

from datetime import date

import pytest

from app.services.horoscope import fortune_copy_selection as selection

UID = "00000000-0000-0000-0000-000000000001"
DAY = date(2026, 9, 10)


@pytest.mark.parametrize("mutation", ("duplicate", "orientation", "day", "extra", "card"))
def test_invalid_card_draws_fail_closed(mutation):
    state = selection.draw_cards(user_id=UID, today=DAY)
    if mutation == "duplicate":
        state["cards"]["love"] = state["cards"]["overall"]
    elif mutation == "orientation":
        state["cards"]["love"]["orientation"] = "random"
    elif mutation == "day":
        state["day"] = "20260910"
    elif mutation == "extra":
        state["score"] = 80
    else:
        state["cards"]["love"]["card_id"] = "invented"
    with pytest.raises(selection.FortuneSelectionError):
        selection.validate_card_selection(state)


def test_card_draw_accepts_birth_date_and_mode_but_no_score_or_locale():
    import inspect
    parameters = inspect.signature(selection.draw_cards).parameters
    assert set(parameters) == {"user_id", "today", "birth_date", "first_visit"}
    assert all(p.kind is inspect.Parameter.KEYWORD_ONLY for p in parameters.values())
    assert parameters["user_id"].default is None  # UUID is optional legacy compatibility only.
    assert parameters["first_visit"].default is False


def test_response_accepts_old_snapshots_and_new_paragraphs_without_schema_change():
    from app.schemas.fortune import FortuneCategoryResult, FortuneOverallResult
    common = {"score": 90, "headline": "A good day.", "do": "Finish one task", "pause": "Rushing"}
    assert FortuneOverallResult(**common, flow=["One.", "Two.", "Three."]).flow == ["One.", "Two.", "Three."]
    assert FortuneOverallResult(**common, flow=["One paragraph.", "Another paragraph."]).flow == ["One paragraph.", "Another paragraph."]
    for count in (1, 2, 3):
        assert len(FortuneCategoryResult(score=90, text=["A paragraph."] * count).text) == count
