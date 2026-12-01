"""Slow-network mode for the station (01/12: every PJUD resource took 4-45 s on the
5G link, so pages never reached DOMContentLoaded within 30-60 s)."""
import asyncio

from app.config import settings
from app.scrapper.pjud import base


class FakeContext:
    def __init__(self):
        self.timeout = None
        self.nav_timeout = None
        self.routes = []

    def set_default_timeout(self, ms):
        self.timeout = ms

    def set_default_navigation_timeout(self, ms):
        self.nav_timeout = ms

    async def route(self, pattern, handler):
        self.routes.append((pattern, handler))


class FakeRoute:
    def __init__(self, resource_type):
        self.request = type("R", (), {"resource_type": resource_type})()
        self.result = None

    async def abort(self):
        self.result = "abort"

    async def continue_(self):
        self.result = "continue"


def test_defaults_change_nothing():
    assert settings.model_fields["PJUD_TIMEOUT_MS"].default == 0
    assert settings.model_fields["PJUD_BLOCK_HEAVY_RESOURCES"].default is False
    ctx = FakeContext()
    asyncio.run(base.ajustar_contexto_red(ctx))
    assert ctx.timeout is None and ctx.nav_timeout is None and ctx.routes == []


def test_timeout_applies_to_waits_and_navigation(monkeypatch):
    monkeypatch.setattr(settings, "PJUD_TIMEOUT_MS", 120000)
    ctx = FakeContext()
    asyncio.run(base.ajustar_contexto_red(ctx))
    assert ctx.timeout == 120000 and ctx.nav_timeout == 120000


def test_heavy_resources_blocked_and_scripts_kept(monkeypatch):
    monkeypatch.setattr(settings, "PJUD_BLOCK_HEAVY_RESOURCES", True)
    ctx = FakeContext()
    asyncio.run(base.ajustar_contexto_red(ctx))
    assert len(ctx.routes) == 1
    handler = ctx.routes[0][1]
    for tipo, esperado in [("image", "abort"), ("font", "abort"), ("media", "abort"),
                           ("script", "continue"), ("document", "continue"),
                           ("xhr", "continue"), ("stylesheet", "continue")]:
        r = FakeRoute(tipo)
        asyncio.run(handler(r))
        assert r.result == esperado, tipo
