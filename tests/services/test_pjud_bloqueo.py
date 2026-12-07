"""S1: PJUD rejection-page detector, global pause goal and the single Telegram alert."""

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from app.config import settings
from app.models.goal import Goal
from app.services import pjud_bloqueo as pb

NOW = 1_800_000_000.0  # epoch seconds
HOUR = 3600

REJECTION_HTML = (
    "<html><head><title>Request Rejected</title></head><body>La URL solicitada ha sido "
    "rechazada. Por favor consulte con su administrador.<br>Su numero de soporte es: 123456"
    "</body></html>"
)


@pytest.fixture
def alerts(monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(pb, "send_telegram", lambda text: sent.append(text) or True)
    return sent


def _hasta(db):
    row = db.query(Goal).filter_by(key="pjud_bloqueo_hasta").first()
    return None if row is None else row.value


def test_detects_the_f5_rejection_page():
    assert pb.es_pagina_rechazo(REJECTION_HTML)


def test_detects_both_phrases_with_accents_and_case():
    assert pb.es_pagina_rechazo("LA URL SOLICITADA HA SIDO RECHAZADA. Su Número de soporte es: 99")


def test_one_phrase_alone_is_not_a_rejection():
    # Verifier: a resolution or a help footer may contain one of the phrases.
    assert pb.es_pagina_rechazo("La URL solicitada ha sido rechazada") is False
    assert pb.es_pagina_rechazo("<p>Su número de soporte es: 99</p>") is False


def test_causa_page_quoting_the_phrases_is_not_a_rejection():
    # A real PJUD page is large; the F5 page is a few hundred bytes.
    causa = (
        "<html><body><table>" + "<tr><td>Resolución del tribunal</td></tr>" * 200
        + "<tr><td>La URL solicitada ha sido rechazada por el tribunal. "
        "Su numero de soporte es 123</td></tr></table></body></html>"
    )
    assert pb.es_pagina_rechazo(causa) is False


@pytest.mark.parametrize("value", ["", None, 42, "<html>Mis causas</html>", "Oficina Judicial Virtual"])
def test_normal_pages_are_not_a_rejection(value):
    assert pb.es_pagina_rechazo(value) is False


def test_default_pause_is_six_hours():
    assert settings.model_fields["PJUD_BLOQUEO_PAUSA_HORAS"].default == 6


def test_register_sets_the_pause_and_alerts_once_with_the_exact_text(db, alerts):
    assert pb.registrar_bloqueo(db, ahora=NOW, ip="186.11.48.255") is True
    assert _hasta(db) == int(NOW + 6 * HOUR)
    hh_mm = datetime.fromtimestamp(NOW + 6 * HOUR, ZoneInfo("America/Santiago")).strftime("%H:%M")
    assert alerts == [f"El PJUD rechazó la conexión de la estación (IP 186.11.48.255). Pausa hasta las {hh_mm}."]


def test_alert_without_a_known_ip_omits_it(db, alerts):
    pb.registrar_bloqueo(db, ahora=NOW, ip=None)
    assert len(alerts) == 1 and "IP" not in alerts[0]
    assert alerts[0].startswith("El PJUD rechazó la conexión de la estación. Pausa hasta las ")


def test_pause_hours_follow_the_setting(db, alerts, monkeypatch):
    monkeypatch.setattr(settings, "PJUD_BLOQUEO_PAUSA_HORAS", 2)
    pb.registrar_bloqueo(db, ahora=NOW)
    assert _hasta(db) == int(NOW + 2 * HOUR)


def test_pause_is_active_until_it_ends_then_resumes(db, alerts):
    assert pb.en_pausa(db, ahora=NOW) is False
    pb.registrar_bloqueo(db, ahora=NOW)
    assert pb.en_pausa(db, ahora=NOW + 6 * HOUR - 1) is True
    assert pb.en_pausa(db, ahora=NOW + 6 * HOUR) is False


def test_second_rejection_inside_the_same_block_changes_nothing(db, alerts):
    pb.registrar_bloqueo(db, ahora=NOW)
    assert pb.registrar_bloqueo(db, ahora=NOW + HOUR, ip="1.2.3.4") is False
    assert _hasta(db) == int(NOW + 6 * HOUR)
    assert len(alerts) == 1


def test_rejection_after_resuming_restarts_the_pause_with_a_new_alert(db, alerts):
    pb.registrar_bloqueo(db, ahora=NOW)
    later = NOW + 7 * HOUR
    assert pb.registrar_bloqueo(db, ahora=later) is True
    assert _hasta(db) == int(later + 6 * HOUR)
    assert len(alerts) == 2


def test_pending_marker_is_consumed_once():
    pb.consumir_rechazo()  # clear anything left by another test
    assert pb.consumir_rechazo() is False
    pb.marcar_rechazo()
    assert pb.consumir_rechazo() is True
    assert pb.consumir_rechazo() is False
