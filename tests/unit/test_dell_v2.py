"""Offline Dell layout drift, identity, recovery and purchase-price contracts."""

from datetime import UTC, datetime

import pytest
from httpx import URL
from playwright.async_api import async_playwright

from pricewatch.adapters.dell_us import DellUsAdapter
from pricewatch.domain.products import ProductConfiguration
from pricewatch.fetching.browser import (
    DELL_CONFIG_READY_SCRIPT,
    DELL_OPTIONS_READY_SCRIPT,
    DELL_READY_SCRIPT,
)
from pricewatch.fetching.dell_entries import dell_check_entries
from pricewatch.fetching.dell_options import (
    apply_selection,
    catalog_from_html,
    selected_from_html,
)
from pricewatch.fetching.types import AcquiredPage

URL_A = (
    "https://www.dell.com/en-us/shop/desktop-computers/spd/alienwarearea51aat2250/aat2250_reg_01"
)
GPU = "NVIDIA® GeForce RTX™ 5090 32GB GDDR7"
ALT = "32 GB GDDR7 GeForce RTX 5090"
CPU = "Intel® Core™ Ultra 9 285K processor"
BASE = """<h1>Example</h1><div id="hero-section" data-product-id="aat2250_reg_01"></div>
<script type="application/ld+json">{"@type":"Product","sku":"aat2250_reg_01",
"offers":{"priceCurrency":"USD","price":"1234.00"}}</script>
<div>Dell Price $<span id="amount">1,234.00</span></div>"""


def layout(semantic=False):
    parts = [BASE]
    for name, title in [
        ("Processor", CPU),
        ("Graphics Card", "RTX 5080 16GB GDDR7"),
        ("Memory", "32GB DDR5"),
        ("Storage", "512 GB SSD"),
    ]:
        if semantic:
            group = "GPU" if name == "Graphics Card" else name
            parts.append(
                f'<div role="radiogroup" aria-label="{group}">'
                f'<button role="radio" aria-checked="true">{title}</button>'
            )
            if name == "Graphics Card":
                parts.append(f'<button role="radio" aria-checked="false">{ALT}</button>')
        else:
            parts.append(
                f'<div role="group" aria-label="{name}"><div class="option-grid-wrapper">'
                '<div role="button" aria-pressed="true"></div>'
                f'<div class="option-grid-item"><span data-test-id="option-title">'
                f'{title}</span><span class="price scoprice">Selected</span></div></div>'
            )
        parts.append("</div>")
    return "".join(parts)


@pytest.mark.parametrize("semantic", [False, True])
def test_option_groups_override_marketing_text_and_preserve_raw_evidence(semantic):
    html = layout(semantic)
    assert selected_from_html(html).get("Processor") == CPU
    page = AcquiredPage(URL_A, URL_A, 200, html.encode(), {}, "http", datetime.now(UTC))
    product = DellUsAdapter().extract(page)
    assert product.configuration.cpu == CPU
    assert product.configuration.storage == "512 GB SSD"
    assert product.configuration.gpu == "RTX 5080 16GB GDDR7"
    assert product.price.minor == 123400


@pytest.mark.anyio
async def test_ready_and_live_selection_survive_trademarks_and_layout_change():
    async with async_playwright() as pw:
        browser = await pw.chromium.launch()
        try:
            page = await browser.new_page()
            for semantic in [False, True]:
                await page.set_content(layout(semantic))
                assert await page.evaluate(DELL_OPTIONS_READY_SCRIPT)
                assert await page.evaluate(DELL_CONFIG_READY_SCRIPT)
                assert await page.evaluate(DELL_READY_SCRIPT)
            await page.evaluate("""() => {
              const cards = document.querySelectorAll('[aria-label=GPU] button');
              cards[1].onclick = () => {
                cards[0].setAttribute('aria-checked','false');
                cards[1].setAttribute('aria-checked','true');
                document.querySelector('#amount').textContent = '2,234.00';
              };
            }""")
            result = await apply_selection(page, {"Graphics Card": GPU})
            assert result.selected["Graphics Card"] == ALT
            assert result.price_minor == 223400
            await page.locator("[aria-label=Memory]").evaluate("e => e.remove()")
            assert not await page.evaluate(DELL_OPTIONS_READY_SCRIPT)
        finally:
            await browser.close()


def test_identity_tolerates_vendor_and_word_order_but_not_hardware_changes():
    def fingerprint(label):
        return ProductConfiguration(gpu=label, extras={"Graphics Card": label}).fingerprint()

    assert fingerprint(GPU) == fingerprint(ALT)
    for other in [
        "RTX 5090 24GB GDDR7",
        "RTX 5090 Ti 32GB GDDR7",
        "RTX 5090 32GB GDDR7 175W",
        "RTX 5090 Laptop 32GB GDDR7",
        "RTX 5090 32GB GDDR6",
        "RTX 5090",
        "RTX 5080 32GB GDDR7",
    ]:
        assert fingerprint(GPU) != fingerprint(other)


def test_desktop_link_recovery_only_proposes_same_model_and_offer():
    original = URL(URL_A + "#customization")
    urls = [str(url) for _, url in dell_check_entries(original, URL(URL_A), "aat2250_reg_01")]
    assert URL_A.replace("desktop-computers", "desktops") in urls
    assert len(urls) <= 4
    assert all("alienwarearea51aat2250" in u for u in urls)


def test_ambiguous_radio_states_and_colliding_group_names_are_not_accepted():
    html = layout(True)
    assert catalog_from_html(html).get("Graphics Card") == ["RTX 5080 16GB GDDR7", ALT]
    with pytest.raises(ValueError):
        selected_from_html(html.replace('aria-checked="false"', 'aria-checked="true"'))
    with pytest.raises(ValueError):
        catalog_from_html(html.replace('aria-label="Memory"', 'aria-label="Graphics Card"'))


def test_only_follow_public_same_offer_links_from_family():
    from pricewatch.fetching.dell_entries import linked_entries

    target = URL(URL_A)
    new = URL_A.replace("desktop-computers", "gaming-pcs")
    bad = [
        new + "?token=x",
        new + "#unknown",
        new.replace("www.dell.com", "example.com"),
        new.replace("en-us", "en-ca"),
        new.replace("aat2250_reg_01", "other"),
        new.replace("alienwarearea51aat2250", "other"),
        new.replace("/gaming-pcs/", "/a/b/"),
    ]
    html = "".join(f'<a href="{url}"></a>' for url in [*bad, new, new])
    assert linked_entries(target, html) == [URL(new)]


def test_local_extensions_are_additive_and_cannot_override_identity(tmp_path):
    from pricewatch.domain.dell_specs import load_rules

    path = tmp_path / "dell-rules.toml"
    path.write_text('version=1\n[groups]\nProcessor=["Chipset choice"]')
    rules = load_rules(path)
    assert rules.aliases["chipset choice"] == rules.aliases["cpu"] == "Processor"
    for line in [
        '[groups]\nProcessor=["RAM"]',
        'title_attributes=["onclick"]',
        'entry_labels=["™"]',
        'desktop_categories=["../x"]',
        'script=["eval"]',
    ]:
        path.write_text("version=1\n" + line)
        with pytest.raises(ValueError):
            load_rules(path)


@pytest.mark.anyio
async def test_reader_uses_complete_http_without_browser_and_respects_upstream():
    from pricewatch.fetching.browser import AcquisitionPipeline

    calls = []

    class Reader:
        upstream_socks = None

        async def fetch(self, url, dell_catalog=False):
            calls.append(dell_catalog)
            return AcquiredPage(
                str(url), str(url), 200, layout(True).encode(), {}, "http", datetime.now(UTC)
            )

    browser = Reader()
    pipeline = AcquisitionPipeline(Reader(), browser)
    await pipeline.dell_catalog(URL(URL_A))
    assert calls == [False]
    browser.upstream_socks = ("example", 1000)
    await pipeline.dell_catalog(URL(URL_A))
    assert calls == [False, True]


@pytest.mark.anyio
async def test_recovery_prefers_site_link_and_never_retries_rate_limits():
    from pricewatch.fetching.browser import DellConfiguratorUnavailable
    from pricewatch.fetching.dell_entries import recover_entry
    from pricewatch.fetching.http import AcquisitionError

    target = URL(URL_A)
    new = URL_A.replace("desktop-computers", "new-desktops")
    calls = []

    async def fetch(url):
        calls.append(url)
        if url == target:
            raise DellConfiguratorUnavailable("missing", links=[URL(new)])
        return "ok"

    assert await recover_entry(target, fetch) == (URL(new), "ok")
    assert calls == [target, URL(new)]

    async def limited(url):
        calls.append(url)
        raise AcquisitionError("limit", status_code=429)

    with pytest.raises(AcquisitionError):
        await recover_entry(target, limited)
    assert len(calls) == 3


def test_jsonld_graph_and_single_offer_survive_schema_layout_change():
    html = layout(True).replace('{"@type":"Product"', '{"@graph":[{"@type":"Product"')
    html = html.replace('"offers":{', '"offers":[{').replace('"}}<', '"}]}]}<')
    page = AcquiredPage(URL_A, URL_A, 200, html.encode(), {}, "http", datetime.now(UTC))
    assert DellUsAdapter().extract(page).price.minor == 123400


def test_distinct_default_and_recommended_offers_are_not_combined():
    from pricewatch.adapters.base import ExtractionError

    html = layout(True).replace(
        "</script>",
        """</script>
        <script type="application/ld+json">{"@type":"Product","sku":"other_sku",
        "offers":{"priceCurrency":"USD","price":"123.00"}}</script>""",
    )
    page = AcquiredPage(URL_A, URL_A, 200, html.encode(), {}, "http", datetime.now(UTC))
    with pytest.raises(ExtractionError):
        DellUsAdapter().extract(page)


def test_ambiguous_match_never_reorders_or_chooses_first_option():
    from pricewatch.domain.dell_specs import resolve_choice

    with pytest.raises(ValueError):
        resolve_choice("Graphics Card", GPU, [ALT, GPU])
