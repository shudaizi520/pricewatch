from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from bs4 import BeautifulSoup
from httpx import URL

from pricewatch.app import create_app
from pricewatch.db.models import Setting
from pricewatch.fetching.browser import BrowserFetcher, NetworkFailure
from pricewatch.fetching.http import AcquisitionError
from pricewatch.services.network import (
    NETWORK_KEY,
    OP100,
    OP200,
    DellNetwork,
    Reachability,
    default_plan,
)

URL_US = URL("https://www.dell.com/en-us/shop/spd/model/sku")


def csrf(page):
    return BeautifulSoup(page.text, "html.parser").select_one('[name="csrf_token"]')["value"]


@pytest.fixture
async def form(client):
    token = csrf(await client.get("/initialize"))
    await client.post(
        "/initialize",
        data={
            "username": "owner",
            "password": "VeryStrongSecret123!",
            "confirm_password": "VeryStrongSecret123!",
            "csrf_token": token,
        },
    )
    page = await client.get("/settings")
    assert "#network" in page.text and OP100 in page.text and OP200 in page.text
    return dict(
        primary_host=OP200,
        primary_port="1070",
        backup_host=OP100,
        backup_port="1081",
        automatic="on",
        csrf_token=csrf(page),
    )


@pytest.mark.anyio
async def test_changes_apply_immediately_and_survive_restart(client, settings, form, monkeypatch):
    state = client._transport.app.state
    with state.session_factory.begin() as session:
        session.add(Setting(key="product_check_time:1", value_text="10:10"))
    original = state.check_service.pipeline
    calls = []

    async def check(endpoint):
        calls.append(endpoint.address)
        return Reachability(endpoint.host == OP100, "test", 60)

    monkeypatch.setattr("pricewatch.web.routes_settings.probe", check)
    tested = await client.post("/settings/network/test", data=form)
    assert not tested.json()["primary"]["ok"] and tested.json()["backup"]["ok"]
    assert calls == [(OP200, 1070), (OP100, 1081)]
    assert state.check_service.pipeline is original
    with state.session_factory() as session:
        assert session.get(Setting, NETWORK_KEY) is None
    saved = await client.post("/settings/network", data=form)
    assert saved.headers["location"].endswith("#network")
    assert state.check_service.pipeline.browser.upstream_socks == (OP200, 1070)
    assert state.check_service.pipeline is state.network.pipeline
    assert state.network.pipeline.browser.secondary.address == (OP100, 1081)
    restarted = create_app(settings)
    try:
        assert restarted.state.network.plan == state.network.plan
        with restarted.state.session_factory() as session:
            assert session.get(Setting, "product_check_time:1").value_text == "10:10"
    finally:
        restarted.state.engine.dispose()
    form.pop("automatic")
    form.update(primary_host="192.168.88.1", primary_port="8888")
    assert (await client.post("/settings/network", data=form)).status_code == 303
    assert state.network.pipeline.browser.secondary is None
    assert state.network.plan.primary.address == ("192.168.88.1", 8888)


@pytest.mark.anyio
async def test_invalid_network_form_never_probes_or_overwrites(client, form, monkeypatch):
    state = client._transport.app.state
    original = state.network
    monkeypatch.setattr("pricewatch.web.routes_settings.probe", Mock(side_effect=AssertionError))
    for url in ("/settings/network", "/settings/network/test"):
        for bad in [
            {"primary_host": "127.0.0.1"},
            {"primary_host": "::1"},
            {"primary_host": "http://host"},
            {"primary_port": "0"},
            {"backup_port": "65536"},
            {"primary_host": "169.254.169.254"},
            {"backup_host": OP200, "backup_port": "1070"},
        ]:
            assert (await client.post(url, data=form | bad)).status_code == 422
        assert (await client.post(url, data=form | {"csrf_token": "bad"})).status_code == 403
    assert state.network is original
    await client.post("/logout", data={"csrf_token": form["csrf_token"]})
    for url in ("/settings/network", "/settings/network/test"):
        assert (await client.post(url, data=form)).headers["location"] == "/login"


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["catalog", "custom", "default"])
async def test_failover_retries_whole_page_then_prefers_primary(settings, monkeypatch, kind):
    network = DellNetwork(settings, default_plan(settings))
    calls = []
    page = object()
    adapter = SimpleNamespace(extract=Mock(return_value="validated"))

    async def fetch(self, url, browser_factory, dell_selection, dell_catalog):
        calls.append((self.upstream_socks, url, dell_selection, dell_catalog))
        if len(calls) == 1:
            raise NetworkFailure("SOCKS unavailable")
        return page

    monkeypatch.setattr(BrowserFetcher, "fetch", fetch)
    for attempt in range(2):
        if kind == "catalog":
            assert await network.pipeline.dell_catalog(URL_US) is page
        else:
            recipe = {"Memory": "64GB"} if kind == "custom" else None
            assert await network.pipeline.acquire(URL_US, adapter, recipe) == (page, "validated")
        assert network.last.failed_over == (attempt == 0)
        assert (OP200 if attempt == 0 else OP100) in network.last.route
    assert [entry[0] for entry in calls] == [(OP100, 1070), (OP200, 1070), (OP100, 1070)]
    assert calls[0][1:] == calls[1][1:]


@pytest.mark.anyio
async def test_bounded_failover_and_no_retries_on_site_errors(settings, monkeypatch):
    calls = []

    async def fail(self, *_args, **_kwargs):
        calls.append(self.upstream_socks)
        raise error

    monkeypatch.setattr(BrowserFetcher, "fetch", fail)
    plan = default_plan(settings)
    for failure, auto, count in [
        (NetworkFailure("timeout"), True, 2),
        (NetworkFailure("timeout"), False, 1),
        (AcquisitionError("restricted", 403), True, 1),
        (AcquisitionError("busy", 429), True, 1),
        (AcquisitionError("configuration mismatch"), True, 1),
    ]:
        error = failure
        calls.clear()
        network = DellNetwork(settings, plan.model_copy(update={"automatic": auto}))
        with pytest.raises(AcquisitionError):
            await network.pipeline.browser.fetch(URL_US)
        assert len(calls) == count and None not in calls
    calls.clear()
    with pytest.raises(AcquisitionError):
        await network.pipeline.browser.fetch(URL("https://shop.example.org/product"))
    assert calls == [(OP100, 1070)]  # BrowserFetcher itself ignores upstream outside Dell.


def test_environment_and_direct_fallback_preserved(settings):
    legacy = settings.model_copy(
        update={
            "dell_socks_proxy_host": OP100,
            "dell_socks_proxy_port": 1070,
            "dell_direct_fallback": True,
        }
    )
    app = create_app(legacy)
    try:
        network = app.state.network
        assert network.plan.primary.host == OP100 and network.plan.backup.host == OP200
        assert network.enabled and network.plan.automatic
        assert network.pipeline.allow_dell_direct_fallback
    finally:
        app.state.engine.dispose()
