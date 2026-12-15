"""Read and apply public Dell option groups without guessing option deltas."""

import re

from bs4 import BeautifulSoup
from bs4.element import Tag
from playwright.async_api import Locator, Page, Response

from pricewatch.domain.dell_specs import RULES, clean, group_name, resolve_choice, same_choice
from pricewatch.fetching.http import AcquisitionError
from pricewatch.fetching.types import ConfiguredOffer

GROUP_SELECTOR = '[role="group"][aria-label], [role="radiogroup"][aria-label]'
SEMANTIC = '[role="radio"][aria-checked], button[aria-pressed], [role="button"][aria-pressed]'


def _groups(html: str) -> dict[str, Tag]:
    soup = BeautifulSoup(html, "lxml")
    groups: dict[str, Tag] = {}
    for group in soup.select(GROUP_SELECTOR):
        name = group_name(str(group.get("aria-label", "")))
        if not name:
            continue
        if not group.select_one(".option-grid-wrapper") and (
            name not in RULES.vocabulary.groups or not group.select_one(SEMANTIC)
        ):
            continue
        if name in groups:
            raise ValueError(f"重复的戴尔配置分组: {name}")
        groups[name] = group
    return groups


def _options(group: Tag) -> list[tuple[str, bool]]:
    options: list[tuple[str, bool]] = []
    wrappers = group.select(".option-grid-wrapper")
    for wrapper in wrappers or group.select(SEMANTIC):
        button = (
            wrapper.select_one('[role="button"], button, [role="radio"]') if wrappers else wrapper
        )
        if not isinstance(button, Tag):
            continue
        title = wrapper.select_one(RULES.titles)
        if title:
            label = title.get_text(" ", strip=True)
        elif not wrappers:
            label = str(button.get("aria-label") or button.get_text(" ", strip=True)).strip()
        else:
            continue
        if not label:
            raise ValueError("戴尔配置选项名称为空")
        indicator = wrapper.select_one(".price.scoprice")
        flag = button.get("aria-checked", button.get("aria-pressed"))
        marked = indicator is not None and clean(indicator.get_text(" ", strip=True)) in {
            clean(s) for s in RULES.vocabulary.selected_labels
        }
        if marked and flag == "false":
            raise ValueError("戴尔配置选中标记冲突")
        options.append((label, marked or flag == "true"))
    return options


def catalog_from_html(html: str) -> dict[str, list[str]]:
    return {
        name: list(dict.fromkeys(label for label, _ in _options(group)))
        for name, group in _groups(html).items()
    }


def selected_from_html(html: str) -> dict[str, str]:
    selected: dict[str, str] = {}
    for name, group in _groups(html).items():
        choices = [label for label, chosen in _options(group) if chosen]
        if len(choices) > 1:
            raise ValueError(f"戴尔配置分组有多个选中项: {name}")
        if choices:
            selected[name] = choices[0]
    return selected


def active_price_minor(visible_text: str) -> int:
    if "price momentarily unavailable" in visible_text.casefold():
        raise AcquisitionError("戴尔官网提示价格暂不可用")
    values = re.findall(r"Dell Price\s*\$\s*([\d,]+\.\d{2})(?!\d)", visible_text, re.I)
    if len(set(values)) != 1:
        raise ValueError("无法唯一确认戴尔当前美元成交价")
    digits = values[0].replace(",", "")
    whole, cents = digits.split(".")
    return int(whole) * 100 + int(cents)


def configured_price_minor(html: str) -> int:
    soup = BeautifulSoup(html, "lxml")
    body = soup.body
    if body is None:
        raise ValueError("戴尔页面没有可见价格")
    for hidden in body.select("script, style, template, [hidden]"):
        hidden.decompose()
    return active_price_minor(body.get_text(" ", strip=True))


async def read_catalog(page: Page) -> dict[str, list[str]]:
    return catalog_from_html(await page.content())


async def settled_offer(
    page: Page,
    recipe: dict[str, str],
    baseline_price: int | None,
    changed: bool,
    quote_confirmed: bool = False,
    quote_responses: list[Response] | None = None,
) -> ConfiguredOffer:
    last_price: int | None = None
    stable_reads = 0
    for _ in range(20):
        selected = selected_from_html(await page.content())
        if any(
            not same_choice(group, label, selected.get(group)) for group, label in recipe.items()
        ):
            raise ValueError("戴尔最终选中配置与要求不符")
        try:
            price = active_price_minor(await page.evaluate("document.body.innerText"))
        except ValueError:
            price = None
        needs_quote = changed and (baseline_price is None or price == baseline_price)
        if needs_quote and not quote_confirmed and quote_responses:
            # Reading the completed quote avoids Playwright finished()'s orphaned
            # target-close watcher, while still rejecting incomplete/failed responses.
            await quote_responses[-1].body()
            quote_confirmed = True
        # Dell can mark the new option selected before its asynchronous quote arrives.
        if needs_quote and not quote_confirmed:
            price = None
        stable_reads = stable_reads + 1 if price is not None and price == last_price else 1
        if price is not None and stable_reads >= 3:
            return ConfiguredOffer(selected, price)
        last_price = price
        await page.wait_for_timeout(1000)
    if changed:
        raise ValueError("戴尔切换配置后价格未更新; 未保存旧报价")
    raise ValueError("戴尔配置价格未稳定显示")


async def _locate_option(page: Page, group: str, label: str) -> Locator:
    option_group = page.get_by_role("group", name=group, exact=True)
    wrappers = option_group.locator(".option-grid-wrapper")
    if not await wrappers.count():
        # A new layout can use a renamed accessible group or pure radio buttons.
        current = _groups(await page.content()).get(group)
        if current is None:
            raise ValueError(f"戴尔分组定位失败: {group}")
        option_group = page.get_by_role(
            "radiogroup" if current["role"] == "radiogroup" else "group",
            name=str(current["aria-label"]),
            exact=True,
        )
        wrappers = option_group.locator(".option-grid-wrapper")
    matches = []
    legacy = await wrappers.count()
    nodes = wrappers if legacy else option_group.locator(SEMANTIC)
    for index in range(await nodes.count()):
        node = nodes.nth(index)
        title = node.locator(RULES.titles)
        if await title.count() == 1:
            text = await title.inner_text()
        elif not legacy:
            text = await node.get_attribute("aria-label") or await node.inner_text()
        else:
            continue
        if clean(text) == clean(label):
            matches.append(
                node.locator('[role="button"], button, [role="radio"]') if legacy else node
            )
    if len(matches) != 1:
        raise ValueError(f"戴尔配置定位失败: {group} / {label}")
    return matches[0]


async def apply_selection(page: Page, recipe: dict[str, str]) -> ConfiguredOffer:
    if not recipe:
        raise ValueError("请选择至少一个戴尔配置")
    last_offer: ConfiguredOffer | None = None
    for group, label in recipe.items():
        catalog = await read_catalog(page)
        label = resolve_choice(group, label, catalog.get(group, []))
        selected = selected_from_html(await page.content())
        if selected.get(group) == label:
            continue
        try:
            baseline_price = active_price_minor(await page.evaluate("document.body.innerText"))
        except ValueError:
            # Some Dell pages expose options before any initial purchase price.
            # The click must then produce its own completed quote before acceptance.
            baseline_price = None
        button = await _locate_option(page, group, label)
        get_attribute = getattr(button, "get_attribute", None)
        option_id = await get_attribute("data-option-id") if callable(get_attribute) else None
        legacy_accept = (
            page.get_by_role("dialog")
            .filter(has_text="Spec changes required")
            .get_by_role("button", name="Accept", exact=True)
        )
        page_locator = getattr(page, "locator", None)
        current_accept = (
            page_locator("#selection-modal-change-btn") if callable(page_locator) else None
        )
        accept_buttons = [button for button in (current_accept, legacy_accept) if button]

        quote_responses: list[Response] = []
        configure_requests: list[object] = []

        async def choose_option(
            button: Locator = button,
            dialogs: list[Locator] = accept_buttons,
            option_group: str = group,
            option_label: str = label,
            requests: list[object] = configure_requests,
        ) -> None:
            await button.click()
            for poll in range(40):
                for dialog in dialogs:
                    if await dialog.is_visible():
                        await dialog.click()
                if selected_from_html(await page.content()).get(option_group) == option_label:
                    return
                if poll == 19 and not requests:
                    await button.click()
                await page.wait_for_timeout(500)
            raise ValueError(f"戴尔没有完成配置切换: {option_group} / {option_label}")

        def record_request(request: object, requests: list[object] = configure_requests) -> None:
            if "/shopapi/unifiedpd/configure/" in str(getattr(request, "url", "")):
                requests.append(request)

        def record_response(
            response: Response,
            responses: list[Response] = quote_responses,
            requests: list[object] = configure_requests,
            selected_option_id: str | None = option_id,
            selected_label: str = label,
        ) -> None:
            if (
                "/shopapi/unifiedpd/configure/" not in response.url
                or response.status != 200
                or not any(response.request is request for request in requests)
            ):
                return
            marker = selected_option_id or selected_label
            request_data = f"{response.request.url} {response.request.post_data or ''}"
            if re.search(
                rf"(?<![A-Za-z0-9]){re.escape(marker)}(?![A-Za-z0-9])",
                request_data,
            ):
                responses.append(response)

        on = getattr(page, "on", None)
        if callable(on):
            on("request", record_request)
            on("response", record_response)
        try:
            await choose_option()
            last_offer = await settled_offer(
                page,
                {group: label},
                baseline_price,
                changed=True,
                quote_responses=quote_responses,
            )
        finally:
            remove_listener = getattr(page, "remove_listener", None)
            if callable(remove_listener) and callable(on):
                remove_listener("request", record_request)
                remove_listener("response", record_response)
    if last_offer is None:
        return await settled_offer(page, recipe, baseline_price=None, changed=False)
    if any(
        not same_choice(group, label, last_offer.selected.get(group))
        for group, label in recipe.items()
    ):
        raise ValueError("戴尔最终选中配置与要求不符")
    return last_offer
