"""Short-lived Chromium fallback with an origin-pinned network policy."""

import json
import re
from collections.abc import Callable
from contextlib import AsyncExitStack
from datetime import UTC, datetime

from httpx import URL
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page, Response, Route, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from pricewatch.adapters.base import ExtractionError, ProductAdapter
from pricewatch.domain.dell_specs import CORE_GROUPS, RULES
from pricewatch.domain.products import ProductSnapshot
from pricewatch.fetching.dell_entries import (
    DellConfiguratorUnavailable as DellConfiguratorUnavailable,
)
from pricewatch.fetching.dell_entries import linked_entries, offer_id, validate_model
from pricewatch.fetching.dell_options import (
    GROUP_SELECTOR,
    SEMANTIC,
    apply_selection,
    selected_from_html,
)
from pricewatch.fetching.http import AcquisitionError, HttpFetcher
from pricewatch.fetching.safety import Resolver, UnsafeUrlError, public_addresses, system_resolver
from pricewatch.fetching.socks_proxy import SafeSocksProxy
from pricewatch.fetching.types import AcquiredPage

# Use the same group vocabulary as the parser. A heading alone never means
# a configurator is ready. The final quote is validated separately.
DELL_OPTIONS_READY_SCRIPT = r"""() => {
  const rules = RULES_JSON;
  const norm = s => s.replace(/[™®©]/g, '').trim().replace(/\s+/g, ' ').toLowerCase();
  const groups = new Set();
  const marked = node => rules.markers.includes(norm(node.textContent));
  for (const group of document.querySelectorAll(rules.groups)) {
    const key = rules.aliases[norm(group.getAttribute('aria-label'))];
    if (!key) continue;
    if (group.querySelector('[aria-checked=true], [aria-pressed=true]') ||
        [...group.querySelectorAll('.price.scoprice')].some(marked)) groups.add(key);
  }
  if (rules.required.every(key => groups.has(key))) return true;
  if (groups.size) return false;
  // Legacy pages may omit accessible group names entirely.
  const titles = [...document.querySelectorAll('.option-grid-item')]
    .filter(card => [...card.querySelectorAll('.price.scoprice')].some(marked))
    .map(card => norm(card.querySelector(rules.titles)?.textContent || ''));
  const has = pattern => titles.some(title => pattern.test(title));
  return has(/Core\s*(?:Ultra|i[3579])|Ryzen/i) && has(/RTX\W*\d{4}|Radeon/i) &&
    has(/\d+\s*GB.*\bDDR/i) && has(/\d+\s*(?:TB|GB).*(?:SSD|M\.2)/i);
}""".replace(
    "RULES_JSON",
    json.dumps(
        {
            "groups": GROUP_SELECTOR,
            "aliases": RULES.aliases,
            "required": CORE_GROUPS,
            "titles": RULES.titles,
            "markers": [label.lower() for label in RULES.vocabulary.selected_labels],
        }
    ),
)

DELL_READY_SCRIPT = r"""() => {
  if (!(READY)()) return false;
  const products = [...document.querySelectorAll('script[type="application/ld+json"]')]
    .flatMap(node => {
      try {
        const value = JSON.parse(node.textContent);
        const rows = Array.isArray(value) ? value : [value];
        return rows.flatMap(row =>
          Array.isArray(row?.["@graph"]) ? [row, ...row["@graph"]] : [row]);
      } catch { return []; }
    });
  const product = products.find(value => value?.['@type'] === 'Product');
  const offers = product?.offers;
  const offer = Array.isArray(offers) && offers.length === 1 ? offers[0] : offers;
  const visible = document.body?.innerText.match(/Dell Price\s*\$([\d,]+\.\d{2})/i);
  if (!offer || offer.priceCurrency?.toUpperCase() !== 'USD' || !visible) return false;
  return Math.abs(Number(offer.price) - Number(visible[1].replaceAll(',', ''))) < 0.005;
}""".replace("READY", DELL_OPTIONS_READY_SCRIPT)

DELL_CONFIG_READY_SCRIPT = """() => {
  const options = document.querySelectorAll('CONTROLS');
  return [...options].some(el => !el.disabled && el.getAttribute('aria-disabled') !== 'true');
}""".replace("CONTROLS", ".detailed-option, .option-grid-wrapper [role=button], " + SEMANTIC)


async def navigate_with_retry(page: Page, url: str) -> Response | None:
    try:
        return await page.goto(url, wait_until="domcontentloaded", timeout=30000)
    except PlaywrightError as error:
        if "net::ERR_NETWORK_CHANGED" not in str(error):
            raise
        await page.wait_for_timeout(500)
        return await page.goto(url, wait_until="domcontentloaded", timeout=30000)


async def navigate_product_page(page: Page, url: str) -> Response | None:
    response = await navigate_with_retry(page, url)
    target = URL(url)
    if not (
        response is not None
        and response.status == 403
        and target.scheme == "https"
        and target.host == "www.dell.com"
        and target.port in (None, 443)
        and not target.userinfo
        and target.path.startswith("/en-us/shop/")
    ):
        return response

    # Keep server-issued cookies in this short-lived context. A normal US
    # homepage visit can initialize a session when a cold product entry fails.
    # Never parse that homepage as an offer or attempt an interactive challenge.
    home_url = "https://www.dell.com/en-us"
    try:
        home = await page.goto(home_url, wait_until="domcontentloaded", timeout=10000)
        if home is None or home.status != 200:
            return response
        await page.wait_for_load_state("load", timeout=5000)
        if URL(home.url) != URL(home_url) or URL(page.url) != URL(home_url):
            return response
    except PlaywrightError:
        return response
    return await page.goto(url, wait_until="domcontentloaded", timeout=30000)


async def prepare_dell_configurator(page: Page) -> None:
    try:
        await page.wait_for_function(DELL_OPTIONS_READY_SCRIPT, timeout=5000)
        return
    except PlaywrightTimeoutError:
        pass

    try:
        entry_visible = False
        for entry_label in RULES.vocabulary.entry_labels:
            build_your_own = page.get_by_text(entry_label, exact=True)
            if await build_your_own.count():
                entry_visible = True
                break
        if entry_visible:
            await build_your_own.last.scroll_into_view_if_needed()
            try:
                await page.wait_for_function(DELL_OPTIONS_READY_SCRIPT, timeout=1000)
                return
            except PlaywrightTimeoutError:
                # New family pages require activating the public custom-order button.
                await build_your_own.last.click()
    except PlaywrightError as error:
        raise DellConfiguratorUnavailable("戴尔自定义配置器入口无法激活") from error

    try:
        await page.wait_for_function(DELL_OPTIONS_READY_SCRIPT, timeout=15000)
    except PlaywrightTimeoutError as error:
        if entry_visible:
            message = f"戴尔“{entry_label}”区域已出现, 但自定义配置器未加载"
        else:
            message = "戴尔页面未找到可用的自定义配置器入口"
        if hasattr(page, "content"):
            try:
                fields = selected_from_html(await page.content())
                missing = [name for name in CORE_GROUPS if name not in fields]
                if fields and missing:
                    message += " (未识别选中项: " + ", ".join(missing) + ")"
            except ValueError as cause:
                raise DellConfiguratorUnavailable("戴尔配置分组或选中标记冲突") from cause
        raise DellConfiguratorUnavailable(message) from error


class NetworkFailure(AcquisitionError):
    """Browser transport failure eligible for a different SOCKS5 route."""


class BrowserFetcher:
    def __init__(
        self,
        resolver: Resolver = system_resolver,
        max_body_bytes: int = 8 * 1024 * 1024,
        subresource_fetcher: HttpFetcher | None = None,
        upstream_socks: tuple[str, int] | None = None,
    ) -> None:
        self.resolver = resolver
        self.max_body_bytes = max_body_bytes
        self.subresource_fetcher = subresource_fetcher or HttpFetcher(resolver=resolver)
        self.upstream_socks = upstream_socks

    async def handle_route(self, route: Route, expected_host: str) -> None:
        try:
            url = URL(route.request.url)
            public_addresses(url, self.resolver)
            if url.host == expected_host:
                await route.continue_()
                return
            if url.scheme != "https" or route.request.resource_type not in ("script", "stylesheet"):
                await route.abort()
                return
            resource = await self.subresource_fetcher.fetch(url)
            allowed_headers = {
                key: value
                for key, value in resource.headers.items()
                if key.lower() in ("content-type", "access-control-allow-origin")
            }
            await route.fulfill(status=resource.status, body=resource.body, headers=allowed_headers)
        except (AcquisitionError, UnsafeUrlError, ValueError):
            await route.abort()

    async def fetch(
        self,
        url: URL,
        browser_factory: Callable[[], object] | None = None,
        dell_selection: dict[str, str] | None = None,
        dell_catalog: bool = False,
    ) -> AcquiredPage:
        host = url.host
        if not host:
            raise AcquisitionError("Browser target has no hostname")
        if (dell_selection is not None or dell_catalog) and not (
            host in {"www.dell.com", "dell.com"} and url.path.startswith("/en-us/shop/")
        ):
            raise AcquisitionError("配置选择仅支持美国戴尔商品页")
        address = public_addresses(url, self.resolver)[0]
        if browser_factory is not None:
            try:
                browser_factory()
            except Exception as error:
                raise AcquisitionError("Browser startup failed") from error
            raise AcquisitionError("Browser startup failed")
        try:
            async with AsyncExitStack() as stack:
                launch_args = [
                    "--blink-settings=imagesEnabled=false",
                    "--disable-background-networking",
                    "--disable-component-update",
                    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                    "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                ]
                if host in {"www.dell.com", "dell.com"}:
                    upstream = self.upstream_socks if url.path.startswith("/en-us/shop/") else None
                    proxy = await stack.enter_async_context(
                        SafeSocksProxy(self.resolver, upstream_socks=upstream)
                    )
                    launch_args.extend(
                        [
                            f"--proxy-server=socks5://127.0.0.1:{proxy.port}",
                            "--proxy-bypass-list=<-loopback>",
                        ]
                    )
                else:
                    launch_args.append(f"--host-resolver-rules=MAP {host} {address}")
                playwright = await stack.enter_async_context(async_playwright())
                browser = await playwright.chromium.launch(
                    headless=False,
                    args=launch_args,
                )
                try:
                    context = await browser.new_context(
                        accept_downloads=False,
                        service_workers="block",
                    )
                    page = await context.new_page()
                    configure_statuses: list[int] = []
                    configure_failures = 0
                    if dell_selection is not None:

                        def record_configure_response(response: Response) -> None:
                            if URL(response.url).path.startswith("/shopapi/unifiedpd/configure/"):
                                configure_statuses.append(response.status)

                        def record_configure_failure(request: object) -> None:
                            nonlocal configure_failures
                            request_url = getattr(request, "url", "")
                            if URL(request_url).path.startswith("/shopapi/unifiedpd/configure/"):
                                configure_failures += 1

                        page.on("response", record_configure_response)
                        page.on("requestfailed", record_configure_failure)
                    if host not in {"www.dell.com", "dell.com"}:
                        await page.route("**/*", lambda route: self.handle_route(route, host))
                    response = await navigate_product_page(page, str(url))
                    if response is None:
                        raise NetworkFailure("浏览器未收到商品页面响应")
                    if response.status >= 400:
                        response_host = URL(getattr(response, "url", str(url))).host or host
                        response_headers = getattr(response, "headers", {})
                        server = re.sub(r"[^A-Za-z0-9._-]", "", response_headers.get("server", ""))[
                            :48
                        ]
                        source = f" (来源={response_host}"
                        if server:
                            source += f", server={server}"
                        source += ")"
                        raise AcquisitionError(
                            f"浏览器访问商品页面返回 HTTP {response.status}{source}",
                            status_code=response.status,
                        )
                    if (
                        host in {"www.dell.com", "dell.com"}
                        and url.path.startswith("/en-us/shop/")
                        and (
                            dell_catalog
                            or dell_selection
                            or "/spd/alienware" in url.path.casefold()
                        )
                    ):
                        if dell_selection is not None or dell_catalog:
                            try:
                                await prepare_dell_configurator(page)
                            except DellConfiguratorUnavailable as error:
                                final = URL(page.url)
                                if hasattr(page, "content") and final.host == url.host:
                                    error.links = linked_entries(url, await page.content())
                                requested_parts = (
                                    url.path.partition("/spd/")[2].strip("/").split("/")
                                )
                                final_parts = final.path.partition("/spd/")[2].strip("/").split("/")
                                if (
                                    len(requested_parts) == 2
                                    and len(final_parts) == 1
                                    and requested_parts[0].casefold() == final_parts[0].casefold()
                                    and final.scheme == url.scheme == "https"
                                    and final.host == url.host
                                    and final.port == url.port
                                    and not final.userinfo
                                    and final.path.startswith("/en-us/shop/")
                                ):
                                    raise DellConfiguratorUnavailable(
                                        "戴尔原定制 SKU 入口已跳转到配置列表; "
                                        "当前无法核验原配置报价",
                                        links=error.links,
                                    ) from error
                                raise
                        else:
                            try:
                                await page.wait_for_function(DELL_READY_SCRIPT, timeout=15000)
                            except PlaywrightTimeoutError as error:
                                raise AcquisitionError("戴尔商品配置或价格尚未完整加载") from error
                    if dell_catalog or dell_selection:
                        validate_model(url, URL(page.url))
                    configured_offer = None
                    if dell_selection is not None:
                        try:
                            await page.wait_for_function(
                                DELL_CONFIG_READY_SCRIPT,
                                timeout=15000,
                            )
                            configured_offer = await apply_selection(page, dell_selection)
                        except PlaywrightTimeoutError as error:
                            raise AcquisitionError("戴尔配置程序尚未完整加载") from error
                        except ValueError as error:
                            if configure_statuses:
                                detail = f"配置接口 HTTP {configure_statuses[-1]}"
                            elif configure_failures:
                                detail = "配置接口请求失败 (网络错误)"
                            else:
                                detail = "未收到配置接口响应"
                            raise AcquisitionError(f"{error}; {detail}") from error
                    html = await page.content()
                    body = html.encode("utf-8")
                    if len(body) > self.max_body_bytes:
                        raise AcquisitionError("Browser page exceeds response limit")
                    return AcquiredPage(
                        str(url),
                        page.url,
                        response.status,
                        body,
                        {},
                        "browser",
                        datetime.now(UTC),
                        configured_offer,
                    )
                finally:
                    await browser.close()
        except AcquisitionError:
            raise
        except PlaywrightTimeoutError as error:
            raise NetworkFailure("浏览器操作超时") from error
        except PlaywrightError as error:
            # Retain only a standardized network code, never Playwright's full
            # request trace (which can contain query strings and cookies).
            code = re.search(r"net::ERR_[A-Z0-9_]+", str(error))
            message = f"浏览器网络错误: {code[0]}" if code else "浏览器操作失败"
            if code and code[0].startswith((
                "net::ERR_PROXY_", "net::ERR_SOCKS_", "net::ERR_TUNNEL_",
                "net::ERR_CONNECTION_", "net::ERR_NETWORK_", "net::ERR_ADDRESS_UNREACHABLE",
                "net::ERR_INTERNET_DISCONNECTED", "net::ERR_TIMED_OUT", "net::ERR_EMPTY_RESPONSE",
            )):
                raise NetworkFailure(message) from error
            raise AcquisitionError(message) from error
        except Exception as error:
            message = f"Browser acquisition failed ({type(error).__name__})"
            raise AcquisitionError(message) from error


class AcquisitionPipeline:
    def __init__(
        self,
        http: HttpFetcher,
        browser: BrowserFetcher,
        direct_browser: BrowserFetcher | None = None,
    ) -> None:
        self.http = http
        self.browser = browser
        self.direct_browser = direct_browser

    @property
    def allow_dell_direct_fallback(self) -> bool:
        return (
            self.direct_browser is not None
            and self.direct_browser.upstream_socks is None
            and self.browser.upstream_socks is not None
        )

    async def dell_catalog(self, url: URL) -> AcquiredPage:
        # An HTML catalog may supply choices only. Always obtain the final
        # configured price from a separate, validated browser selection.
        if self.browser.upstream_socks is None:
            try:
                page = await self.http.fetch(url)
                final = URL(page.final_url)
                validate_model(url, final)
                if (
                    url.host == final.host
                    and offer_id(url) == offer_id(final)
                    and set(CORE_GROUPS) <= selected_from_html(page.html).keys()
                ):
                    return page
            except AcquisitionError as error:
                if error.status_code in {403, 429}:
                    raise
            except ValueError:
                pass
        return await self.browser.fetch(url, dell_catalog=True)

    async def acquire_direct(
        self,
        url: URL,
        adapter: ProductAdapter,
        dell_selection: dict[str, str],
    ) -> tuple[AcquiredPage, ProductSnapshot]:
        if not (
            self.allow_dell_direct_fallback
            and self.direct_browser is not None
            and dell_selection
            and url.scheme == "https"
            and url.host in {"www.dell.com", "dell.com"}
            and url.port in {None, 443}
            and not url.userinfo
            and not url.query
            and not url.fragment
            and url.path.startswith("/en-us/shop/")
        ):
            raise AcquisitionError("戴尔直连备用未授权或目标不符合安全限制")
        page = await self.direct_browser.fetch(url, dell_selection=dell_selection)
        return page, adapter.extract(page)

    async def acquire(
        self,
        url: URL,
        adapter: ProductAdapter,
        dell_selection: dict[str, str] | None = None,
    ) -> tuple[AcquiredPage, ProductSnapshot]:
        if dell_selection:
            page = await self.browser.fetch(url, dell_selection=dell_selection)
            return page, adapter.extract(page)
        if (
            getattr(self.browser, "upstream_socks", None) is not None
            and url.host in {"www.dell.com", "dell.com"}
            and url.path.startswith("/en-us/shop/")
        ):
            page = await self.browser.fetch(url)
            return page, adapter.extract(page)
        try:
            page = await self.http.fetch(url)
            return page, adapter.extract(page)
        except (AcquisitionError, ExtractionError) as first_error:
            try:
                page = await self.browser.fetch(url)
                return page, adapter.extract(page)
            except (AcquisitionError, ExtractionError) as browser_error:
                if (
                    isinstance(first_error, AcquisitionError)
                    and isinstance(browser_error, AcquisitionError)
                    and first_error.status_code == browser_error.status_code == 403
                ):
                    raise AcquisitionError(
                        "普通请求和浏览器都被网站拒绝 (HTTP 403), 目前无法读取真实价格。",
                        status_code=403,
                    ) from browser_error
                raise AcquisitionError(
                    f"普通请求失败: {first_error}; 浏览器请求失败: {browser_error}",
                    status_code=getattr(browser_error, "status_code", None),
                ) from browser_error
