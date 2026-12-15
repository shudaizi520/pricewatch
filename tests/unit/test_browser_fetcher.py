import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from httpx import URL
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from pricewatch.adapters.base import ExtractionError
from pricewatch.fetching.browser import (
    AcquisitionPipeline,
    BrowserFetcher,
    navigate_product_page,
    navigate_with_retry,
    prepare_dell_configurator,
)
from pricewatch.fetching.http import AcquisitionError
from pricewatch.fetching.types import AcquiredPage, ConfiguredOffer


class FakeRequest:
    url = "http://169.254.169.254/latest/meta-data"

    def __init__(self):
        self.aborted = False


class FakeRoute:
    def __init__(self):
        self.request = FakeRequest()

    async def abort(self):
        self.request.aborted = True

    async def continue_(self):
        raise AssertionError("private request was allowed")


@pytest.mark.anyio
async def test_navigation_retries_once_when_network_changes():
    class Page:
        def __init__(self):
            self.attempts = 0

        async def wait_for_timeout(self, _milliseconds):
            return None

        async def goto(self, *_args, **_kwargs):
            self.attempts += 1
            if self.attempts == 1:
                raise PlaywrightError("Page.goto: net::ERR_NETWORK_CHANGED")
            return "loaded"

    page = Page()
    assert await navigate_with_retry(page, "https://www.dell.com/example") == "loaded"
    assert page.attempts == 2


@pytest.mark.anyio
async def test_navigation_does_not_retry_a_blocked_page():
    class Page:
        attempts = 0

        async def goto(self, *_args, **_kwargs):
            self.attempts += 1
            raise PlaywrightError("Page.goto: net::ERR_BLOCKED_BY_CLIENT")

    page = Page()
    with pytest.raises(PlaywrightError, match="ERR_BLOCKED_BY_CLIENT"):
        await navigate_with_retry(page, "https://www.dell.com/example")
    assert page.attempts == 1


@pytest.mark.anyio
@pytest.mark.parametrize("url", [
    "https://shop.example/en-us/shop/item",
    "https://www.dell.com/en-uk/shop/item",
    "https://www.dell.com/en-us",
    "http://www.dell.com/en-us/shop/item",
    "https://www.dell.com:8443/en-us/shop/item",
    "https://user:secret@www.dell.com/en-us/shop/item",
])
async def test_session_recovery_is_limited_to_public_https_us_dell_product_entry(url):
    calls = []
    denied = SimpleNamespace(status=403)

    class Page:
        async def goto(self, target, **_kwargs):
            calls.append(target)
            return denied

    assert await navigate_product_page(Page(), url) is denied
    assert calls == [url]


@pytest.mark.anyio
async def test_browser_blocks_private_subresource():
    fetcher = BrowserFetcher(resolver=lambda _: ["93.184.216.34"])
    route = FakeRoute()
    await fetcher.handle_route(route, "shop.example")
    assert route.request.aborted is True


@pytest.mark.anyio
async def test_browser_failure_is_categorized():
    fetcher = BrowserFetcher(resolver=lambda _: ["93.184.216.34"])
    with pytest.raises(AcquisitionError):
        await fetcher.fetch(URL("https://shop.example/item"), browser_factory=lambda: None)


@pytest.mark.anyio
@pytest.mark.parametrize("error,expected", [
    (PlaywrightError("net::ERR_CONNECTION_RESET https://private.example/?token=secret"),
     "浏览器网络错误: net::ERR_CONNECTION_RESET"),
    (PlaywrightTimeoutError("Timeout while accessing private-url-and-cookie"), "浏览器操作超时"),
    (RuntimeError("private-secret-cookie"), "Browser acquisition failed (RuntimeError)"),
])
async def test_browser_failure_reports_safe_cause_without_urls_or_cookies(
    monkeypatch, error, expected,
):
    class FailedPlaywright:
        async def __aenter__(self):
            raise error

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FailedPlaywright)
    fetcher = BrowserFetcher(resolver=lambda _: ["93.184.216.34"])
    with pytest.raises(AcquisitionError) as caught:
        await fetcher.fetch(URL("https://shop.example/item"))
    assert str(caught.value) == expected
    assert "private" not in str(caught.value)
    assert "secret" not in str(caught.value)


@pytest.mark.anyio
async def test_browser_reports_actual_blocking_status(monkeypatch):
    class FakePage:
        url = "https://shop.example/item?token=private-query"

        async def route(self, *_):
            pass

        async def goto(self, *_args, **_kwargs):
            return type(
                "Response",
                (),
                {
                    "status": 403,
                    "url": self.url,
                    "headers": {"server": "edge.example", "set-cookie": "private-cookie"},
                },
            )()

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return FakePage()

        async def close(self):
            pass

    class FakePlaywright:
        chromium = None

        async def launch(self, **_kwargs):
            assert _kwargs["headless"] is False
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in _kwargs["args"]
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    fetcher = BrowserFetcher(resolver=lambda _: ["93.184.216.34"])
    with pytest.raises(AcquisitionError, match="HTTP 403") as caught:
        await fetcher.fetch(URL(FakePage.url))
    assert "shop.example" in str(caught.value)
    assert "edge.example" in str(caught.value)
    assert "private-query" not in str(caught.value)
    assert "private-cookie" not in str(caught.value)


@pytest.mark.anyio
@pytest.mark.parametrize("initial,home,final,home_url,expected_status,expected_calls", [
    (403, 200, 200, "https://www.dell.com/en-us", 200, ["product", "home", "product"]),
    (403, 200, 403, "https://www.dell.com/en-us", 403, ["product", "home", "product"]),
    (403, 403, 200, "https://www.dell.com/en-us", 403, ["product", "home"]),
    (403, None, 200, "https://www.dell.com/en-us", 403, ["product", "home"]),
    (403, "network-change", 200, "https://www.dell.com/en-us", 403, ["product", "home"]),
    (403, 200, "network-change", "https://www.dell.com/en-us", None,
     ["product", "home", "product"]),
    (403, 200, 200, "https://other.example/en-us", 403, ["product", "home"]),
    (200, 200, 200, "https://www.dell.com/en-us", 200, ["product"]),
    (429, 200, 200, "https://www.dell.com/en-us", 429, ["product"]),
    (500, 200, 200, "https://www.dell.com/en-us", 500, ["product"]),
])
async def test_dell_403_initializes_normal_session_once_without_accepting_homepage(
    monkeypatch, initial, home, final, home_url, expected_status, expected_calls,
):
    target = "https://www.dell.com/en-us/shop/laptop-computers/spd/alienware16area51aa16250"
    calls = []

    class Page:
        url = target

        async def goto(self, url, **_kwargs):
            is_home = url == "https://www.dell.com/en-us"
            calls.append("home" if is_home else "product")
            self.url = home_url if is_home else target
            if is_home and home is None:
                raise PlaywrightError("private-url-and-cookie")
            if (is_home and home == "network-change") or (
                not is_home and len(calls) > 1 and final == "network-change"
            ):
                raise PlaywrightError("net::ERR_NETWORK_CHANGED")
            status = home if is_home else (initial if len(calls) == 1 else final)
            return SimpleNamespace(status=status, url=self.url, headers={"server": "AkamaiGHost"})

        async def wait_for_load_state(self, state, timeout):
            assert state == "load" and timeout <= 10000

        async def wait_for_timeout(self, _milliseconds):
            pass

        async def wait_for_function(self, *_args, **_kwargs):
            pass

        async def content(self):
            assert self.url == target
            return "<html><body>Dell Price $6,749.99</body></html>"

    class Browser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return Page()

        async def close(self):
            pass

    class PlaywrightContext:
        async def __aenter__(self):
            async def launch(**_kwargs):
                return Browser()
            return SimpleNamespace(chromium=SimpleNamespace(launch=launch))

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", PlaywrightContext)
    fetcher = BrowserFetcher(resolver=lambda _: ["93.184.216.34"])
    if expected_status == 200:
        acquired = await fetcher.fetch(URL(target))
        assert acquired.status == 200
        assert acquired.final_url == target
        assert b"$6,749.99" in acquired.body
    else:
        with pytest.raises(AcquisitionError) as caught:
            await fetcher.fetch(URL(target))
        assert caught.value.status_code == expected_status
        assert "private-url-and-cookie" not in str(caught.value)
    assert calls == expected_calls


@pytest.mark.anyio
@pytest.mark.parametrize(
    "dell_url",
    [
        "https://www.dell.com/en-us/shop/laptop-computers/spd/alienware18area51aa18250/aa18250_reg_01",
        "https://www.dell.com/en-us/shop/cty/spd/alienware18area51aa18250",
    ],
)
async def test_dell_browser_does_not_trigger_interception_403(monkeypatch, dell_url):
    class FakePage:
        url = dell_url
        routed = False

        async def route(self, *_args):
            self.routed = True

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 403 if self.routed else 200})()

        async def wait_for_function(self, *_args, **_kwargs):
            pass

        async def content(self):
            return "<html><body>Dell Price $3,999.99</body></html>"

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return FakePage()

        async def close(self):
            pass

    class FakePlaywright:
        chromium = None

        async def launch(self, **kwargs):
            assert any(
                arg.startswith("--proxy-server=socks5://127.0.0.1:") for arg in kwargs["args"]
            )
            assert "--proxy-bypass-list=<-loopback>" in kwargs["args"]
            assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in kwargs["args"]
            assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in kwargs["args"]
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    page = await BrowserFetcher(resolver=lambda _: ["93.184.216.34"]).fetch(URL(dell_url))
    assert page.status == 200


@pytest.mark.anyio
async def test_dell_browser_disables_heavy_background_content_without_route_interception(
    monkeypatch,
):
    url = "https://www.dell.com/en-us/shop/desktops/spd/alienware-aurora/example"

    class FakeProxy:
        port = 43123

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class FakePage:
        routed = False

        def __init__(self, page_url):
            self.url = page_url

        async def route(self, *_args):
            self.routed = True

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, *_args, **_kwargs):
            return None

        async def content(self):
            return "<html><body>Dell Price $3,999.99</body></html>"

    page = FakePage(url)

    class FakeBrowser:
        async def new_context(self, **kwargs):
            assert kwargs["service_workers"] == "block"
            return self

        async def new_page(self):
            return page

        async def close(self):
            return None

    class FakePlaywright:
        chromium = None

        async def launch(self, **kwargs):
            assert "--blink-settings=imagesEnabled=false" in kwargs["args"]
            assert "--disable-background-networking" in kwargs["args"]
            assert "--disable-component-update" in kwargs["args"]
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr("pricewatch.fetching.browser.SafeSocksProxy", lambda *_a, **_k: FakeProxy())
    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)

    acquired = await BrowserFetcher(resolver=lambda _: ["93.184.216.34"]).fetch(URL(url))

    assert acquired.status == 200
    assert page.routed is False


@pytest.mark.anyio
async def test_dell_browser_waits_for_configuration_runtime_before_applying_recipe(monkeypatch):
    url = "https://www.dell.com/en-us/shop/desktops/spd/alienwarearea51aat2265"

    class FakeProxy:
        port = 43123

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class FakePage:
        def __init__(self):
            self.url = url
            self.waited_scripts = []
            self.listeners = {}

        def on(self, name, callback):
            self.listeners[name] = callback

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, script, **_kwargs):
            self.waited_scripts.append(script)

        async def content(self):
            return "<html><body>Dell Price $7,199.99</body></html>"

    page = FakePage()

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return page

        async def close(self):
            return None

    class FakePlaywright:
        chromium = None

        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            return None

    async def apply_after_runtime(target_page, recipe):
        assert target_page.waited_scripts[-1].count("detailed-option") == 1
        assert recipe == {"Graphics Card": "RTX 5090"}
        return ConfiguredOffer(recipe, 719999)

    monkeypatch.setattr("pricewatch.fetching.browser.SafeSocksProxy", lambda *_a, **_k: FakeProxy())
    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    monkeypatch.setattr("pricewatch.fetching.browser.apply_selection", apply_after_runtime)

    result = await BrowserFetcher(resolver=lambda _: ["93.184.216.34"]).fetch(
        URL(url), dell_selection={"Graphics Card": "RTX 5090"}
    )

    assert len(page.waited_scripts) == 2
    assert result.configured_offer == ConfiguredOffer({"Graphics Card": "RTX 5090"}, 719999)


class _FakeDellProxy:
    port = 43123

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return None


async def _fetch_dell_scenario(monkeypatch, page, *, selection=None, catalog=False):
    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return page

        async def close(self):
            return None

    class FakePlaywright:
        chromium = None

        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            return None

    async def apply_saved_recipe(_page, recipe):
        return ConfiguredOffer(recipe, 889299)

    monkeypatch.setattr(
        "pricewatch.fetching.browser.SafeSocksProxy", lambda *_a, **_k: _FakeDellProxy()
    )
    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    monkeypatch.setattr("pricewatch.fetching.browser.apply_selection", apply_saved_recipe)
    return await BrowserFetcher(resolver=lambda _: ["93.184.216.34"]).fetch(
        URL(page.url), dell_selection=selection, dell_catalog=catalog
    )


@pytest.mark.anyio
async def test_configured_dell_does_not_wait_for_one_pagewide_family_price(monkeypatch):
    class FamilyPage:
        url = "https://www.dell.com/en-us/shop/desktops/spd/alienwarearea51aat2265"

        def __init__(self):
            self.waited_scripts = []
            self.listeners = {}

        def on(self, name, callback):
            self.listeners[name] = callback

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, script, **_kwargs):
            self.waited_scripts.append(script)
            if "priceCurrency" in script:
                raise PlaywrightTimeoutError("family page exposes several offer prices")

        async def content(self):
            return "<html><body>Dell Price $8,892.99</body></html>"

    page = FamilyPage()
    recipe = {"Graphics Card": "RTX 5090"}
    result = await _fetch_dell_scenario(monkeypatch, page, selection=recipe)

    assert result.configured_offer == ConfiguredOffer(recipe, 889299)
    assert all("priceCurrency" not in script for script in page.waited_scripts)


@pytest.mark.anyio
async def test_configured_dell_reveals_lazy_build_your_own_section(monkeypatch):
    url = "https://www.dell.com/en-us/shop/desktops/spd/alienwarearea51aat2265"

    class BuildYourOwn:
        def __init__(self, page):
            self.page = page

        @property
        def last(self):
            return self

        async def count(self):
            return 1

        async def scroll_into_view_if_needed(self):
            self.page.revealed = True

    class FakePage:
        def __init__(self):
            self.url = url
            self.listeners = {}
            self.revealed = False

        def on(self, name, callback):
            self.listeners[name] = callback

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, script, **_kwargs):
            if "option-grid-item" in script and not self.revealed:
                raise PlaywrightTimeoutError("customizer is still below the fold")

        def get_by_text(self, text, exact=False):
            assert text == "Build your own"
            assert exact is True
            return BuildYourOwn(self)

        async def content(self):
            return "<html><body>Dell Price $8,892.99</body></html>"

    page = FakePage()
    result = await _fetch_dell_scenario(
        monkeypatch, page, selection={"Graphics Card": "RTX 5090"}
    )

    assert page.revealed is True
    assert result.configured_offer.price_minor == 889299


@pytest.mark.anyio
async def test_build_your_own_button_must_be_clicked_before_options_are_read():
    class BuildButton:
        @property
        def last(self):
            return self

        async def count(self):
            return 1

        async def scroll_into_view_if_needed(self):
            page.scrolled = True

        async def click(self):
            page.opened = True

    class FamilyPage:
        scrolled = False
        opened = False

        async def wait_for_function(self, _script, **_kwargs):
            if not self.opened:
                raise PlaywrightTimeoutError("options require an explicit click")

        def get_by_text(self, text, exact=False):
            assert text == "Build your own" and exact
            return BuildButton()

    page = FamilyPage()
    await prepare_dell_configurator(page)
    assert page.opened


@pytest.mark.anyio
async def test_missing_dell_customizer_reports_the_failed_page_stage():
    class MissingEntry:
        async def count(self):
            return 0

    class FamilyOnlyPage:
        async def wait_for_function(self, _script, **_kwargs):
            raise PlaywrightTimeoutError("customizer never loaded")

        def get_by_text(self, text, exact=False):
            assert text in (
                "Build your own", "Customize your PC", "Customize now", "Configure your own"
            )
            assert exact is True
            return MissingEntry()

    with pytest.raises(AcquisitionError, match="未找到可用的自定义配置器入口"):
        await prepare_dell_configurator(FamilyOnlyPage())


@pytest.mark.anyio
@pytest.mark.parametrize("final_url,redirected", [
    ("https://www.dell.com/en-us/shop/cty/spd/alienwarearea51aat2265", True),
    ("https://www.dell.com/en-us/shop/desktop-computers/spd/alienwarearea51aat2265", True),
    ("https://www.dell.com/en-us/shop/cty/spd/alienware18area51aa18250", False),
    ("https://other.example/en-us/shop/cty/spd/alienwarearea51aat2265", False),
    ("https://www.dell.com/en-ca/shop/cty/spd/alienwarearea51aat2265", False),
])
async def test_redirected_sku_without_customizer_reports_missing_original_quote(
    monkeypatch, final_url, redirected,
):
    class MissingEntry:
        async def count(self):
            return 0

    class PresetOnlyPage:
        url = (
            "https://www.dell.com/en-us/shop/desktop-computers/spd/"
            "alienwarearea51aat2265/aat2265_reg_01?token=private-query"
        )

        def on(self, *_args):
            pass

        async def goto(self, *_args, **_kwargs):
            self.url = final_url
            return SimpleNamespace(status=200, url=final_url)

        async def wait_for_function(self, *_args, **_kwargs):
            raise PlaywrightTimeoutError("private-query")

        def get_by_text(self, text, exact=False):
            assert text in (
                "Build your own", "Customize your PC", "Customize now", "Configure your own"
            ) and exact
            return MissingEntry()

        async def content(self):
            return "<html><body>Select a configuration. Dell Price $7,999.99</body></html>"

    with pytest.raises(AcquisitionError) as caught:
        await _fetch_dell_scenario(
            monkeypatch, PresetOnlyPage(), selection={"Graphics Card": "RTX 5090"},
        )
    message = str(caught.value)
    if redirected:
        assert "原定制 SKU 入口已跳转到配置列表" in message
        assert "无法核验原配置报价" in message
    else:
        assert "未找到可用的自定义配置器入口" in message
    assert "$7,999.99" not in message
    assert "private-query" not in message
    assert "https://" not in message


@pytest.mark.anyio
async def test_unusable_dell_customizer_entry_reports_the_failed_page_stage():
    class BrokenEntry:
        @property
        def last(self):
            return self

        async def count(self):
            return 1

        async def scroll_into_view_if_needed(self):
            raise PlaywrightError("detached while Dell replaced the family cards")

    class ReplacedFamilyPage:
        async def wait_for_function(self, _script, **_kwargs):
            raise PlaywrightTimeoutError("customizer never loaded")

        def get_by_text(self, _text, exact=False):
            assert exact is True
            return BrokenEntry()

    with pytest.raises(AcquisitionError, match="自定义配置器入口无法激活"):
        await prepare_dell_configurator(ReplacedFamilyPage())


@pytest.mark.anyio
async def test_dell_catalog_fetch_uses_customizer_instead_of_family_price(monkeypatch):
    class FakePage:
        url = "https://www.dell.com/en-us/shop/desktops/spd/alienwarearea51aat2265"

        def __init__(self):
            self.waited_scripts = []

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, script, **_kwargs):
            self.waited_scripts.append(script)
            if "priceCurrency" in script:
                raise PlaywrightTimeoutError("family page exposes several offer prices")

        async def content(self):
            return "<html><body>Build your own</body></html>"

    page = FakePage()
    result = await _fetch_dell_scenario(monkeypatch, page, catalog=True)

    assert result.status == 200
    assert all("priceCurrency" not in script for script in page.waited_scripts)


@pytest.mark.anyio
async def test_us_dell_browser_uses_configured_upstream_socks(monkeypatch):
    url = "https://www.dell.com/en-us/shop/desktops/spd/alienware-aurora/example"
    requests = []

    async def upstream(reader, writer):
        try:
            assert await reader.readexactly(3) == b"\x05\x01\x00"
            writer.write(b"\x05\x00")
            await writer.drain()
            requests.append(await reader.readexactly(10))
            writer.write(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
            await writer.drain()
            await reader.read()
        finally:
            writer.close()

    upstream_server = await asyncio.start_server(upstream, "127.0.0.1", 0)
    upstream_port = upstream_server.sockets[0].getsockname()[1]

    class FakePage:
        def __init__(self, page_url):
            self.url = page_url

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, *_args, **_kwargs):
            return None

        async def content(self):
            return "<html><body>Dell Price $3,999.99</body></html>"

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return FakePage(url)

        async def close(self):
            pass

    class FakePlaywright:
        chromium = None

        async def launch(self, **kwargs):
            address = next(
                arg for arg in kwargs["args"] if arg.startswith("--proxy-server=socks5://")
            )
            local_port = int(address.rsplit(":", 1)[1])
            reader, writer = await asyncio.open_connection("127.0.0.1", local_port)
            try:
                writer.write(b"\x05\x01\x00")
                await writer.drain()
                assert await reader.readexactly(2) == b"\x05\x00"
                writer.write(b"\x05\x01\x00\x03\x0cwww.dell.com\x01\xbb")
                await writer.drain()
                assert (await reader.readexactly(10))[:2] == b"\x05\x00"
            finally:
                writer.close()
                await writer.wait_closed()
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    try:
        page = await BrowserFetcher(
            resolver=lambda _: ["93.184.216.34"],
            upstream_socks=("127.0.0.1", upstream_port),
        ).fetch(URL(url))
    finally:
        upstream_server.close()
        await upstream_server.wait_closed()

    assert page.status == 200
    assert requests == [b"\x05\x01\x00\x01\x5d\xb8\xd8\x22\x01\xbb"]


@pytest.mark.anyio
async def test_failed_dell_option_reports_configure_http_status_without_leaking_url(monkeypatch):
    url = "https://www.dell.com/en-us/shop/laptop-computers/spd/alienware18area51aa18250"

    class FakePage:
        def __init__(self):
            self.url = url
            self.listeners = {}

        def on(self, name, callback):
            self.listeners[name] = callback

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, *_args, **_kwargs):
            return None

        async def content(self):
            return "<html><body>Dell Price $3,999.99</body></html>"

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return FakePage()

        async def close(self):
            return None

    class FakePlaywright:
        chromium = None

        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            return None

    async def failed_selection(page, _recipe):
        page.listeners["response"](
            type(
                "Response",
                (),
                {
                    "status": 403,
                    "url": "https://www.dell.com/shopapi/unifiedpd/configure/en-us/sku?token=private-value",
                },
            )()
        )
        raise ValueError("戴尔没有完成配置切换: Graphics Card / RTX 5090")

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    monkeypatch.setattr("pricewatch.fetching.browser.apply_selection", failed_selection)
    with pytest.raises(AcquisitionError) as caught:
        await BrowserFetcher(resolver=lambda _: ["93.184.216.34"]).fetch(
            URL(url), dell_selection={"Graphics Card": "RTX 5090"}
        )
    assert "配置接口 HTTP 403" in str(caught.value)
    assert "private-value" not in str(caught.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "dell_url",
    [
        "https://www.dell.com/en-us/shop/laptop-computers/spd/"
        "alienware18area51aa18250/aa18250_reg_01",
        "https://www.dell.com/en-us/shop/cty/spd/alienware18area51aa18250",
        "https://www.dell.com/en-us/shop/desktops/spd/alienware-aurora/example",
    ],
)
async def test_dell_page_does_not_capture_unselected_configuration(monkeypatch, dell_url):

    class FakePage:
        url = dell_url

        async def route(self, *_):
            pass

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, *_args, **_kwargs):
            raise PlaywrightTimeoutError("selection never loaded")

        async def content(self):
            raise AssertionError("Incomplete Dell HTML must not be captured")

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return FakePage()

        async def close(self):
            pass

    class FakePlaywright:
        chromium = None

        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    fetcher = BrowserFetcher(resolver=lambda _: ["93.184.216.34"])
    with pytest.raises(AcquisitionError, match="配置或价格尚未完整加载"):
        await fetcher.fetch(URL(dell_url))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "ungated_url",
    [
        "https://www.dell.com/en-us/shop/laptops/spd/dell-xps-13/example",
        "https://www.dell.com/zh-cn/shop/dell-laptops/spd/alienware18area51aa18250/aa18250_cn_01",
    ],
)
async def test_other_dell_pages_do_not_require_alienware_configuration(monkeypatch, ungated_url):
    class FakePage:
        url = ungated_url

        async def route(self, *_):
            pass

        async def goto(self, *_args, **_kwargs):
            return type("Response", (), {"status": 200})()

        async def wait_for_function(self, *_args, **_kwargs):
            raise AssertionError("Alienware readiness rule must not apply to other Dell pages")

        async def content(self):
            return "<html><h1>Alienware Aurora Desktop</h1></html>"

    class FakeBrowser:
        async def new_context(self, **_kwargs):
            return self

        async def new_page(self):
            return FakePage()

        async def close(self):
            pass

    class FakePlaywright:
        chromium = None

        async def launch(self, **_kwargs):
            return FakeBrowser()

    class FakePlaywrightContext:
        async def __aenter__(self):
            result = FakePlaywright()
            result.chromium = result
            return result

        async def __aexit__(self, *_args):
            pass

    monkeypatch.setattr("pricewatch.fetching.browser.async_playwright", FakePlaywrightContext)
    page = await BrowserFetcher(resolver=lambda _: ["93.184.216.34"]).fetch(URL(ungated_url))
    assert b"Alienware Aurora Desktop" in page.body


@pytest.mark.anyio
async def test_pipeline_keeps_both_denials_instead_of_hiding_http_403():
    class FailingFetcher:
        def __init__(self, message, status_code):
            self.message = message
            self.status_code = status_code

        async def fetch(self, _url):
            raise AcquisitionError(self.message, status_code=self.status_code)

    pipeline = AcquisitionPipeline(
        FailingFetcher("HTTP 403 from product page", 403),
        FailingFetcher("Browser returned HTTP 403", 403),
    )
    with pytest.raises(AcquisitionError) as captured:
        await pipeline.acquire(URL("https://shop.example/item"), object())
    assert "HTTP 403" in str(captured.value)
    assert "普通请求和浏览器" in str(captured.value)


@pytest.mark.anyio
async def test_pipeline_keeps_http_403_when_browser_challenge_cannot_be_parsed():
    class DeniedHttp:
        async def fetch(self, _url):
            raise AcquisitionError("商品页面返回 HTTP 403", status_code=403)

    class ChallengeBrowser:
        async def fetch(self, url):
            return AcquiredPage(
                str(url),
                str(url),
                200,
                b"<html>Verify you are human</html>",
                {},
                "browser",
                datetime.now(UTC),
            )

    class ProductAdapter:
        def extract(self, _page):
            raise ExtractionError("页面没有商品价格; 可能是验证页")

    pipeline = AcquisitionPipeline(DeniedHttp(), ChallengeBrowser())
    with pytest.raises(AcquisitionError) as captured:
        await pipeline.acquire(URL("https://shop.example/item"), ProductAdapter())
    assert "HTTP 403" in str(captured.value)
    assert "验证页" in str(captured.value)


@pytest.mark.anyio
async def test_configured_pipeline_never_uses_unselected_http_page():
    class UnsafeDefaultHttp:
        async def fetch(self, _url):
            raise AssertionError("Configured checks must skip the default HTTP page")

    class ConfiguredBrowser:
        async def fetch(self, url, dell_selection=None):
            assert dell_selection == {"Graphics Card": "RTX 5090"}
            return AcquiredPage(
                str(url),
                str(url),
                200,
                b"<html></html>",
                {},
                "browser",
                datetime.now(UTC),
            )

    class Adapter:
        def extract(self, _page):
            return "configured"

    pipeline = AcquisitionPipeline(UnsafeDefaultHttp(), ConfiguredBrowser())
    _, snapshot = await pipeline.acquire(
        URL("https://www.dell.com/en-us/shop/spd/example"),
        Adapter(),
        dell_selection={"Graphics Card": "RTX 5090"},
    )
    assert snapshot == "configured"


@pytest.mark.anyio
async def test_us_dell_preview_with_proxy_skips_direct_http_request():
    class DirectHttp:
        async def fetch(self, _url):
            raise AssertionError("Dell preview should not make a direct request")

    class ProxiedBrowser:
        upstream_socks = ("192.168.50.199", 1070)

        async def fetch(self, url, dell_selection=None):
            assert dell_selection is None
            return AcquiredPage(
                str(url), str(url), 200, b"<html></html>", {}, "browser", datetime.now(UTC)
            )

    class Adapter:
        def extract(self, _page):
            return "proxied-preview"

    pipeline = AcquisitionPipeline(DirectHttp(), ProxiedBrowser())
    _, snapshot = await pipeline.acquire(
        URL("https://www.dell.com/en-us/shop/desktops/spd/alienware-aurora/example"),
        Adapter(),
    )

    assert snapshot == "proxied-preview"


@pytest.mark.anyio
async def test_cross_site_script_uses_safe_fetcher_then_fulfills():
    class ScriptRequest:
        url = "https://static.example.net/product.js"
        resource_type = "script"

    class ScriptRoute:
        request = ScriptRequest()
        response = None
        aborted = False

        async def abort(self):
            self.aborted = True

        async def fulfill(self, **kwargs):
            self.response = kwargs

    class SafeFetcher:
        async def fetch(self, url):
            assert url.host == "static.example.net"
            return AcquiredPage(
                str(url),
                str(url),
                200,
                b"window.product=1",
                {"content-type": "application/javascript"},
                "http",
                datetime.now(UTC),
            )

    route = ScriptRoute()
    await BrowserFetcher(
        resolver=lambda _: ["93.184.216.34"], subresource_fetcher=SafeFetcher()
    ).handle_route(route, "shop.example")
    assert route.response["body"] == b"window.product=1"
    assert not route.aborted
