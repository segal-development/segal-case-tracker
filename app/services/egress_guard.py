"""Egress guard: the worker must never scrape PJUD from a forbidden IP.

The office IP was blocked by PJUD once because the station scraped from the
office network. The guard asks public IP echo services where we exit to the
internet and refuses to scrape when that IP is in ``FORBIDDEN_EGRESS_IPS``.
Optionally an ALLOW-LIST (DB setting ``estacion_ips_permitidas``, fallback env
``ALLOWED_EGRESS_IPS``; IPs or CIDRs) restricts scraping to those networks; the
deny-list still wins. Both empty = guard off. It FAILS CLOSED: if the IP cannot be determined, scraping is not allowed.

AUTO-ALLOW (S9): a new egress IP outside the allow-list is appended to it by the guard itself
(audit in ``estacion_ips_auto``, one Telegram alert per IP) only when it is a public IPv4, not
inside the deny-list, and fewer than ``EGRESS_AUTO_MAX_POR_DIA`` IPs were auto-added in the last
24 h. Any failure while adding keeps the IP blocked (fail closed).

Lookups are blocking (httpx); call from async code through ``asyncio.to_thread``.
"""

import ipaddress
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Optional

import httpx

from app.config import settings
from app.services import app_settings
from app.services.telegram_notifier import send_telegram

logger = logging.getLogger(__name__)

#: Prefix of the error recorded when a lawyer is stopped by the guard.
EGRESS_REASON_PREFIX = "Red no permitida"

#: Seconds a lookup stays valid for ``egress_allowed_cached`` (detail loop).
CACHE_SECONDS = 5 * 60
#: Minimum seconds between two repeats of the same alert while blocked.
ALERT_REPEAT_SECONDS = 60 * 60

#: Monotonic clock for the cache and the alert throttle; monkeypatch in tests.
EGRESS_CLOCK: Callable[[], float] = time.monotonic
#: Wall clock (epoch seconds) for the auto-allow audit and its 24 h window; monkeypatch in tests.
EGRESS_WALL_CLOCK: Callable[[], float] = time.time

#: Window of the auto-allow daily limit.
AUTO_WINDOW_SECONDS = 24 * 60 * 60
#: Appended to the not-allowed alert when the daily auto-allow limit is the cause.
AUTO_LIMIT_REASON = "límite diario de IPs nuevas"
#: Appended to the not-allowed alert when the IP is outside every /16 already on the list.
AUTO_SAME_NET_REASON = "la IP no es de la misma red de las ya autorizadas"
#: Auto-allow only inside a /16 already on the allow-list (the 5G/phone carrier ranges).
AUTO_SAME_NET_PREFIX = 16

#: Serialises auto-adds inside this process (the scheduler calls the guard from threads).
_auto_lock = threading.Lock()

_IP_ECHO_URLS = ("https://api.ipify.org", "https://ifconfig.me/ip")

Fetcher = Callable[[float], Optional[str]]

_cache: Optional[tuple[float, tuple[bool, Optional[str], str]]] = None
#: (read_at, raw allow-list text); never older than CACHE_SECONDS.
_allow_cache: Optional[tuple[float, str]] = None
#: Last allow-list text read successfully from the DB (None = never in this process).
_last_db_raw: Optional[str] = None
_blocked = False
_last_alert_at: Optional[float] = None


def reset_state() -> None:
    """Forget the cache and the alert state (tests)."""
    global _cache, _allow_cache, _last_db_raw, _blocked, _last_alert_at
    _cache = None
    _last_db_raw = None
    _allow_cache = None
    _blocked = False
    _last_alert_at = None


def parse_forbidden_ips(raw: str) -> set[str]:
    """Comma-separated setting -> set of IPs; blanks ignored."""
    return {part.strip() for part in (raw or "").split(",") if part.strip()}


def parse_allowed_networks(raw: str) -> list:
    """Comma-separated IPs/CIDRs -> networks; blanks and invalid entries are skipped."""
    nets = []
    for part in parse_forbidden_ips(raw):
        net = parse_entry(part)
        if net is None:
            logger.warning("Egress guard: ignoring invalid allow-list entry")
            continue
        nets.append(net)
    return sorted(nets, key=lambda n: (n.version, int(n.network_address), n.prefixlen))


def parse_entry(entry: str, strict: bool = False):
    """One IP or CIDR (IPv4/IPv6) -> network, or None when invalid."""
    try:
        return ipaddress.ip_network((entry or "").strip(), strict=strict)
    except ValueError:
        return None


#: Seam for tests: opens the session used to read the DB allow-list.
def _session_factory():
    from app.core.database import SessionLocal

    return SessionLocal()


def _read_allow_raw(force: bool = False) -> str:
    """Raw allow-list: DB value if the row exists, else env.

    On a DB error the last value read successfully from the DB is reused (never the env
    fallback over it, or a DB-only list would read as empty = guard off); env is used only
    when the DB was never read in this process. Cached for at most CACHE_SECONDS; ``force``
    re-reads (fresh check).

    NOTE: a configured list whose entries are all invalid refuses everything (fail closed)
    on purpose: a typo must never silently open the guard.
    """
    global _allow_cache, _last_db_raw
    now = EGRESS_CLOCK()
    if not force and _allow_cache is not None and now - _allow_cache[0] < CACHE_SECONDS:
        return _allow_cache[1]
    raw = settings.ALLOWED_EGRESS_IPS or ""
    try:
        session = _session_factory()
        try:
            value = app_settings.get_text(session, app_settings.KEY_IPS_PERMITIDAS)
        finally:
            session.close()
        _last_db_raw = value  # None = no row yet (env applies)
        if value is not None:
            raw = value
    except Exception as exc:  # noqa: BLE001 — never crash the guard
        if _last_db_raw is not None:
            raw = _last_db_raw
        logger.warning(
            "Egress guard: allow-list DB read failed (%s); using %s value",
            type(exc).__name__,
            "last DB" if _last_db_raw is not None else "env",
        )
    _allow_cache = (now, raw)
    return raw


def _normalize(value: Optional[str]) -> Optional[str]:
    try:
        addr = ipaddress.ip_address((value or "").strip())
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped  # ::ffff:a.b.c.d is the IPv4 a.b.c.d
        return str(addr)
    except ValueError:
        return None


def _real_fetchers() -> list[Fetcher]:
    def make(url: str) -> Fetcher:
        def fetch(timeout: float) -> Optional[str]:
            response = httpx.get(url, timeout=timeout)
            response.raise_for_status()
            return response.text

        return fetch

    return [make(url) for url in _IP_ECHO_URLS]


def _default_fetchers() -> list[Fetcher]:
    return _real_fetchers()


def current_egress_ip(
    fetchers: Optional[list[Fetcher]] = None, timeout: float = 10
) -> Optional[str]:
    """First valid IPv4/IPv6 answered by the echo services, in order; else None."""
    for fetch in fetchers if fetchers is not None else _default_fetchers():
        try:
            ip = _normalize(fetch(timeout))
        except Exception as exc:  # noqa: BLE001 — any failure means "try the next one"
            logger.warning("Egress IP lookup failed: %s", type(exc).__name__)
            continue
        if ip:
            return ip
    return None


def _alert(text: str) -> None:
    try:
        send_telegram(text)
    except Exception:  # noqa: BLE001 — an alert must never break the worker
        logger.warning("Egress guard alert could not be sent")


def _track(allowed: bool, ip: Optional[str], reason: str = "", detail: str = "") -> None:
    global _blocked, _last_alert_at
    now = EGRESS_CLOCK()
    if allowed:
        if _blocked:
            _blocked = False
            _last_alert_at = None
            if reason != "auto_allowed":  # the auto-allow alert already says where we are
                _alert(f"El worker volvió a una red permitida (IP {ip}).")
        return
    due = _last_alert_at is None or now - _last_alert_at >= ALERT_REPEAT_SECONDS
    _blocked = True
    if due:
        _last_alert_at = now
        if ip and reason == "not_allowed":
            text = f"El worker se detuvo: la IP {ip} no está en la lista de redes permitidas."
            if detail:
                text += f" Motivo: {detail}."
            _alert(text)
        elif ip:
            _alert(
                "El worker se detuvo: está saliendo a internet por una red no "
                f"permitida (IP {ip}). No consultará el PJUD hasta volver a una "
                "red permitida."
            )
        else:
            _alert(
                "No se pudo verificar la IP de salida; el worker espera antes de "
                "consultar el PJUD."
            )


def _in_allow_list(ip: str, raw: str) -> bool:
    addr = ipaddress.ip_address(ip)
    return any(addr in net for net in parse_allowed_networks(raw) if net.version == addr.version)


def _is_public_ipv4(ip: str) -> bool:
    addr = ipaddress.ip_address(ip)
    return (
        addr.version == 4
        and addr.is_global
        and not (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_reserved
            or addr.is_multicast
        )
    )


_MAPPED_V4 = ipaddress.ip_network("::ffff:0:0/96")


def _normalize_network(net):
    """IPv4-mapped IPv6 network (``::ffff:a.b.c.d/96+n``) -> IPv4 network ``a.b.c.d/n``."""
    if net.version == 6 and net.prefixlen >= 96 and net.subnet_of(_MAPPED_V4):
        return ipaddress.ip_network(
            f"{net.network_address.ipv4_mapped}/{net.prefixlen - 96}", strict=False
        )
    return net


def _in_deny_list(ip: str) -> bool:
    """True when ``ip`` equals or falls inside any deny-list entry, IP or CIDR, IPv4 or
    IPv4-mapped IPv6 form."""
    addr = ipaddress.ip_address(ip)
    for part in parse_forbidden_ips(settings.FORBIDDEN_EGRESS_IPS):
        net = parse_entry(part)
        if net is None:
            return True  # an unparsable deny entry blocks auto-allow (fail closed)
        net = _normalize_network(net)
        if net.version == addr.version and addr in net:
            return True
    return False


def _in_listed_network(ip: str, raw: str) -> bool:
    """True when ``ip`` is inside the /16 of a valid IPv4 entry already on the allow-list.

    A typo-only or empty list has no valid /16, so it never matches.
    """
    addr = ipaddress.ip_address(ip)
    for part in parse_forbidden_ips(raw):
        net = parse_entry(part)
        if net is None:
            continue
        net = _normalize_network(net)
        if net.version != 4:
            continue
        if net.prefixlen > AUTO_SAME_NET_PREFIX:
            net = net.supernet(new_prefix=AUTO_SAME_NET_PREFIX)
        if addr in net:
            return True
    return False


def _recent_auto_adds(audit: list, now: float) -> int:
    count = 0
    for entry in audit:
        at = datetime.fromisoformat(entry["at"]).timestamp()
        if now - at < AUTO_WINDOW_SECONDS:
            count += 1
    return count


def _try_auto_allow(ip: str) -> tuple[Optional[str], str]:
    """Append ``ip`` to the DB allow-list if S9 lets it. Never raises.

    Returns ``(reason, detail)``: reason ``"auto_allowed"`` (added now, alert sent),
    ``"allowed"`` (another job already added it: no write, no alert) or None (stays blocked;
    ``detail`` is the alert suffix, e.g. the daily limit).
    """
    global _allow_cache, _last_db_raw
    try:
        if _in_deny_list(ip) or not _is_public_ipv4(ip):
            return None, ""
        limit = settings.EGRESS_AUTO_MAX_POR_DIA
        if limit <= 0:
            return None, ""
        with _auto_lock:
            session = _session_factory()
            try:
                # Re-read under the lock (and the row lock): idempotent check-then-append.
                db_raw = app_settings.get_text(
                    session, app_settings.KEY_IPS_PERMITIDAS, for_update=True
                )
                current = db_raw if db_raw is not None else (settings.ALLOWED_EGRESS_IPS or "")
                if _in_allow_list(ip, current):
                    session.rollback()
                    _allow_cache, _last_db_raw = (EGRESS_CLOCK(), current), db_raw
                    return "allowed", ""
                if not _in_listed_network(ip, current):
                    session.rollback()
                    return None, AUTO_SAME_NET_REASON
                audit_raw = app_settings.get_text(
                    session, app_settings.KEY_IPS_AUTO, for_update=True
                )
                # Absent row = no auto-adds yet; any other value must parse (an empty string
                # raises and fails closed instead of resetting the daily limit).
                audit = [] if audit_raw is None else json.loads(audit_raw)
                if not isinstance(audit, list):
                    raise ValueError("auto-allow audit is not a list")
                now = EGRESS_WALL_CLOCK()
                if _recent_auto_adds(audit, now) >= limit:
                    session.rollback()
                    return None, AUTO_LIMIT_REASON
                entries = [p.strip() for p in current.split(",") if p.strip()]
                new_raw = ",".join([*entries, ip])
                audit.append(
                    {
                        "ip": ip,
                        "at": datetime.fromtimestamp(now, timezone.utc).isoformat(),
                        "via": "auto",
                    }
                )
                app_settings.set_text(session, app_settings.KEY_IPS_PERMITIDAS, new_raw)
                app_settings.set_text(session, app_settings.KEY_IPS_AUTO, json.dumps(audit))
                session.commit()
            except Exception:
                try:
                    session.rollback()
                except Exception:  # noqa: BLE001 — the original error is what matters
                    pass
                raise
            finally:
                session.close()
            _allow_cache, _last_db_raw = (EGRESS_CLOCK(), new_raw), new_raw
    except Exception as exc:  # noqa: BLE001 — fail closed, never raise into the scheduler
        logger.warning("Egress guard: auto-allow failed (%s); staying blocked", type(exc).__name__)
        return None, ""
    logger.warning("Egress guard: egress IP %s auto-added to the allow-list", ip)
    _alert(f"La estación cambió de IP ({ip}) y la autoricé sola. Si no la reconocés, avisá.")
    return "auto_allowed", ""


def egress_allowed() -> tuple[bool, Optional[str], str]:
    """Fresh check -> (allowed, ip, reason). Guard off => (True, None, "off")."""
    global _cache
    forbidden = {_normalize(x) or x for x in parse_forbidden_ips(settings.FORBIDDEN_EGRESS_IPS)}
    allow_raw = _read_allow_raw(force=True)
    allow_configured = bool(parse_forbidden_ips(allow_raw))
    if not forbidden and not allow_configured:
        return True, None, "off"
    ip = current_egress_ip()
    detail = ""
    if ip is None:
        result = (False, None, "unknown")
        logger.warning("Egress guard: egress IP unknown; failing closed")
    elif ip in forbidden:
        result = (False, ip, "forbidden")
        logger.warning("Egress guard: egress IP %s is forbidden", ip)
    elif allow_configured and not _in_allow_list(ip, allow_raw):
        auto, detail = _try_auto_allow(ip)
        if auto is not None:
            result = (True, ip, auto)
        else:
            result = (False, ip, "not_allowed")
            logger.warning("Egress guard: egress IP %s is not in the allow-list", ip)
    else:
        result = (True, ip, "allowed")
        logger.info("Egress guard: egress IP %s allowed", ip)
    _cache = (EGRESS_CLOCK(), result)
    _track(result[0], ip, result[2], detail)
    return result


def egress_allowed_cached() -> tuple[bool, Optional[str], str]:
    """Like ``egress_allowed`` but reuses a result younger than 5 minutes."""
    if not parse_forbidden_ips(settings.FORBIDDEN_EGRESS_IPS) and not parse_forbidden_ips(
        _read_allow_raw()
    ):
        return True, None, "off"
    if _cache is not None and EGRESS_CLOCK() - _cache[0] < CACHE_SECONDS:
        return _cache[1]
    return egress_allowed()
