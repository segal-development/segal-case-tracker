"""Egress guard auto-allow of a new egress IP (S9). No real network, no real DB."""
import json

import pytest

from app.config import settings
from app.models.app_text_setting import AppTextSetting  # noqa: F401
from app.services import app_settings
from app.services import egress_guard as eg
from tests.conftest import TestingSessionLocal

FIVE_G = "186.9.145.83"
NEW = "186.9.147.117"
KEY_AUTO = "estacion_ips_auto"
DAY = 24 * 60 * 60
OFFICE = "186.10.251.189"
#: Today's 5G/phone list shape (one entry per /16 the station has used).
TODAY_LIST = "181.42.38.231,186.9.145.83,186.11.20.1,186.40.7.9,191.127.3.4"
SAME_NET_REASON = " Motivo: la IP no es de la misma red de las ya autorizadas."


def _auto_text(ip):
    return f"La estación cambió de IP ({ip}) y la autoricé sola. Si no la reconocés, avisá."


def _blocked_text(ip):
    return f"El worker se detuvo: la IP {ip} no está en la lista de redes permitidas."


class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture(autouse=True)
def _iso(monkeypatch, db):
    eg.reset_state()
    monkeypatch.setattr(settings, "FORBIDDEN_EGRESS_IPS", "")
    monkeypatch.setattr(settings, "ALLOWED_EGRESS_IPS", "")
    mono = Clock(1000.0)
    wall = Clock(1_765_000_000.0)
    monkeypatch.setattr(eg, "EGRESS_CLOCK", mono)
    monkeypatch.setattr(eg, "EGRESS_WALL_CLOCK", wall, raising=False)
    sent = []
    monkeypatch.setattr(eg, "send_telegram", lambda t: sent.append(t) or True)
    monkeypatch.setattr(eg, "_session_factory", TestingSessionLocal)
    monkeypatch.setattr(eg, "_default_fetchers", lambda: [_boom])
    _set(db, app_settings.KEY_IPS_PERMITIDAS, FIVE_G)
    yield wall, sent
    eg.reset_state()


def _boom(timeout):
    raise AssertionError("real network lookup attempted")


def _use(monkeypatch, value):
    monkeypatch.setattr(eg, "_default_fetchers", lambda: [lambda timeout: value])


def _set(db, key, value):
    app_settings.set_text(db, key, value)
    db.commit()


def _get(db, key):
    db.expire_all()
    return app_settings.get_text(db, key)


def _audit(db):
    raw = _get(db, KEY_AUTO)
    return json.loads(raw) if raw else []


class TestAutoAllow:
    def test_new_public_ip_is_added_audited_and_alerted(self, monkeypatch, db, _iso):
        _, sent = _iso
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (True, NEW, "auto_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == f"{FIVE_G},{NEW}"
        audit = _audit(db)
        assert [(a["ip"], a["via"]) for a in audit] == [(NEW, "auto")]
        assert audit[0]["at"]
        assert sent == [_auto_text(NEW)]

    def test_env_only_list_is_kept_when_seeding_the_db_row(self, monkeypatch, db):
        db.query(AppTextSetting).delete()
        db.commit()
        monkeypatch.setattr(settings, "ALLOWED_EGRESS_IPS", FIVE_G)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (True, NEW, "auto_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == f"{FIVE_G},{NEW}"

    def test_auto_add_after_a_block_sends_only_the_auto_alert(self, monkeypatch, _iso):
        _, sent = _iso
        _use(monkeypatch, None)
        eg.egress_allowed()
        _use(monkeypatch, NEW)
        assert eg.egress_allowed()[2] == "auto_allowed"
        assert sent[1:] == [_auto_text(NEW)]


class TestDenyListWins:
    @pytest.mark.parametrize("deny", ["186.9.147.117", "186.9.147.0/24", "::ffff:186.9.147.117"])
    def test_deny_listed_ip_or_network_is_never_added(self, monkeypatch, db, _iso, deny):
        _, sent = _iso
        monkeypatch.setattr(settings, "FORBIDDEN_EGRESS_IPS", deny)
        _use(monkeypatch, NEW)
        allowed, ip, _ = eg.egress_allowed()
        assert (allowed, ip) == (False, NEW)
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G
        assert _audit(db) == []
        assert not any("autoricé" in s for s in sent)


class TestMappedDenyCidr:
    @pytest.mark.parametrize(
        "deny",
        ["::ffff:186.9.147.0/120", "::FFFF:186.9.147.0/120", "::ffff:ba09:9300/120",
         "::ffff:186.9.0.0/112", "::ffff:0:0/96"],
    )
    def test_mapped_cidr_deny_entry_wins(self, monkeypatch, db, _iso, deny):
        _, sent = _iso
        monkeypatch.setattr(settings, "FORBIDDEN_EGRESS_IPS", deny)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G
        assert _audit(db) == []
        assert sent == [_blocked_text(NEW)]


class TestSameNetworkOnly:
    @pytest.mark.parametrize(
        "listed", [FIVE_G, "186.9.145.80/28", "186.9.145.0/24", "::ffff:186.9.145.83"]
    )
    def test_ip_in_a_listed_16_is_auto_allowed(self, monkeypatch, db, _iso, listed):
        _set(db, app_settings.KEY_IPS_PERMITIDAS, listed)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (True, NEW, "auto_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == f"{listed},{NEW}"

    def test_office_ip_is_blocked_with_reason(self, monkeypatch, db, _iso):
        _, sent = _iso
        _set(db, app_settings.KEY_IPS_PERMITIDAS, TODAY_LIST)
        _use(monkeypatch, OFFICE)
        assert eg.egress_allowed() == (False, OFFICE, "not_allowed")
        assert sent == [_blocked_text(OFFICE) + SAME_NET_REASON]
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == TODAY_LIST
        assert _audit(db) == []

    def test_typo_only_list_never_auto_allows(self, monkeypatch, db, _iso):
        _, sent = _iso
        _set(db, app_settings.KEY_IPS_PERMITIDAS, "typo, 186.9.x")
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert sent == [_blocked_text(NEW) + SAME_NET_REASON]
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == "typo, 186.9.x"
        assert _audit(db) == []

    def test_empty_list_never_auto_allows(self, monkeypatch, db, _iso):
        """An empty list turns the allow-list off, so auto-allow is reached only through a stale
        view (an admin emptied it between the read and the write): it must not write the IP."""
        _, sent = _iso
        monkeypatch.setattr(eg, "_read_allow_raw", lambda force=False: FIVE_G)
        _set(db, app_settings.KEY_IPS_PERMITIDAS, "")
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert sent == [_blocked_text(NEW) + SAME_NET_REASON]
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == ""
        assert _audit(db) == []


class TestOnlyPublicIpv4:
    @pytest.mark.parametrize("ip", ["224.0.0.1", "239.255.255.250"])
    def test_multicast_is_never_added(self, monkeypatch, db, _iso, ip):
        _, sent = _iso
        listed = f"{FIVE_G},224.0.0.5,239.255.1.1"  # same /16 listed: only multicast rejects
        _set(db, app_settings.KEY_IPS_PERMITIDAS, listed)
        _use(monkeypatch, ip)
        assert eg.egress_allowed() == (False, ip, "not_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == listed
        assert _audit(db) == []
        assert sent == [_blocked_text(ip)]

    @pytest.mark.parametrize(
        "ip",
        ["10.0.0.5", "192.168.1.2", "172.16.0.9", "127.0.0.1", "169.254.1.1", "240.0.0.1",
         "100.64.0.1", "2800:150::1"],
    )
    def test_non_public_ipv4_is_never_added(self, monkeypatch, db, _iso, ip):
        _, sent = _iso
        _use(monkeypatch, ip)
        assert eg.egress_allowed() == (False, ip, "not_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G
        assert _audit(db) == []
        assert sent == [_blocked_text(ip)]


class TestDailyLimit:
    def test_default_is_three(self):
        from app.config import Settings

        assert Settings.model_fields["EGRESS_AUTO_MAX_POR_DIA"].default == 3

    def test_fourth_within_24h_is_blocked_with_reason(self, monkeypatch, db, _iso):
        wall, sent = _iso
        for ip in ("186.9.147.1", "186.9.147.2", "186.9.147.3"):
            _use(monkeypatch, ip)
            assert eg.egress_allowed()[2] == "auto_allowed"
            wall.t += 60
        _use(monkeypatch, "186.9.147.4")
        assert eg.egress_allowed() == (False, "186.9.147.4", "not_allowed")
        assert sent[-1] == (
            _blocked_text("186.9.147.4") + " Motivo: límite diario de IPs nuevas."
        )
        assert "186.9.147.4" not in (_get(db, app_settings.KEY_IPS_PERMITIDAS) or "")
        assert len(_audit(db)) == 3

    def test_entries_older_than_24h_do_not_count(self, monkeypatch, db, _iso):
        wall, _ = _iso
        for ip in ("186.9.147.1", "186.9.147.2", "186.9.147.3"):
            _use(monkeypatch, ip)
            eg.egress_allowed()
        wall.t += DAY + 1
        _use(monkeypatch, "186.9.147.4")
        assert eg.egress_allowed() == (True, "186.9.147.4", "auto_allowed")

    def test_entry_exactly_24h_old_no_longer_counts(self, monkeypatch, db, _iso):
        wall, _ = _iso
        for ip in ("186.9.147.1", "186.9.147.2", "186.9.147.3"):
            _use(monkeypatch, ip)
            assert eg.egress_allowed()[2] == "auto_allowed"
        wall.t += DAY - 1
        _use(monkeypatch, "186.9.147.4")
        assert eg.egress_allowed() == (False, "186.9.147.4", "not_allowed")
        wall.t += 1
        assert eg.egress_allowed() == (True, "186.9.147.4", "auto_allowed")

    def test_limit_zero_turns_auto_allow_off(self, monkeypatch, db, _iso):
        _, sent = _iso
        monkeypatch.setattr(settings, "EGRESS_AUTO_MAX_POR_DIA", 0)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G


class TestIdempotent:
    def test_called_twice_adds_once_and_alerts_once(self, monkeypatch, db, _iso):
        _, sent = _iso
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (True, NEW, "auto_allowed")
        assert eg.egress_allowed() == (True, NEW, "allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == f"{FIVE_G},{NEW}"
        assert len(_audit(db)) == 1
        assert sent == [_auto_text(NEW)]

    def test_two_jobs_with_a_stale_view_add_once(self, monkeypatch, db, _iso):
        """Both jobs read the list before either writes: the second re-reads and skips."""
        _, sent = _iso
        monkeypatch.setattr(eg, "_read_allow_raw", lambda force=False: FIVE_G)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed()[0] is True
        assert eg.egress_allowed()[0] is True
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == f"{FIVE_G},{NEW}"
        assert len(_audit(db)) == 1
        assert sent == [_auto_text(NEW)]


class TestFailClosed:
    def test_db_write_error_stays_blocked_and_never_raises(self, monkeypatch, db, _iso):
        _, sent = _iso

        def broken(*a, **k):
            raise RuntimeError("db down")

        monkeypatch.setattr(app_settings, "set_text", broken)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert sent == [_blocked_text(NEW)]
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G

    def test_db_unreachable_stays_blocked(self, monkeypatch, _iso):
        _, sent = _iso
        monkeypatch.setattr(settings, "ALLOWED_EGRESS_IPS", FIVE_G)

        def broken():
            raise RuntimeError("db down")

        monkeypatch.setattr(eg, "_session_factory", broken)
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert sent == [_blocked_text(NEW)]

    def test_empty_audit_fails_closed(self, monkeypatch, db, _iso):
        """An empty audit must not read as 'no auto-adds yet' (that would reset the limit)."""
        _, sent = _iso
        _set(db, KEY_AUTO, "")
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G
        assert _get(db, KEY_AUTO) == ""
        assert sent == [_blocked_text(NEW)]

    def test_corrupt_audit_fails_closed(self, monkeypatch, db, _iso):
        _set(db, KEY_AUTO, "{not json")
        _use(monkeypatch, NEW)
        assert eg.egress_allowed() == (False, NEW, "not_allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G


class TestManualListUnchanged:
    def test_listed_ip_is_allowed_without_writes_or_alerts(self, monkeypatch, db, _iso):
        _, sent = _iso
        _use(monkeypatch, FIVE_G)
        assert eg.egress_allowed() == (True, FIVE_G, "allowed")
        assert _get(db, app_settings.KEY_IPS_PERMITIDAS) == FIVE_G
        assert _get(db, KEY_AUTO) is None
        assert sent == []

    def test_exact_deny_entry_still_forbidden(self, monkeypatch, db):
        monkeypatch.setattr(settings, "FORBIDDEN_EGRESS_IPS", FIVE_G)
        _use(monkeypatch, FIVE_G)
        assert eg.egress_allowed() == (False, FIVE_G, "forbidden")
