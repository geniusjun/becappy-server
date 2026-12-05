"""트레이닝 원고가 없거나 깨졌을 때의 빈 목록 폴백."""

from __future__ import annotations

from app.services.content import training_catalog
from app.services.content.training_catalog import TrainingCatalog


def test_current_is_empty_without_a_catalog_and_when_it_is_broken(monkeypatch, caplog):
    def missing(cls, path=None):
        raise FileNotFoundError

    def broken(cls, path=None):
        raise ValueError("bad")

    training_catalog.current.cache_clear()
    try:
        monkeypatch.setattr(TrainingCatalog, "load", classmethod(missing))
        assert training_catalog.current() is training_catalog.EMPTY
        training_catalog.current.cache_clear()
        monkeypatch.setattr(TrainingCatalog, "load", classmethod(broken))
        assert training_catalog.current() is training_catalog.EMPTY
        assert "training catalog unavailable: ValueError" in caplog.text
    finally:
        training_catalog.current.cache_clear()

