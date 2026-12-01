"""PJUD_HEADLESS lets the station run a visible browser (01/12: every headless
navigation to PJUD hung at DOMContentLoaded while a human browser loaded fine)."""
from app.config import settings
from app.workers import sync_scheduler as ss


def test_default_is_headless():
    assert settings.model_fields["PJUD_HEADLESS"].default is True


def test_scheduler_uses_the_setting(monkeypatch):
    monkeypatch.setattr(settings, "PJUD_HEADLESS", False)
    assert ss._pjud_headless() is False
    monkeypatch.setattr(settings, "PJUD_HEADLESS", True)
    assert ss._pjud_headless() is True


def test_no_hardcoded_headless_true_left():
    import inspect

    src = inspect.getsource(ss)
    assert "headless=True" not in src
