"""Conservative Dell US product extraction."""

import json
import re
from decimal import Decimal
from urllib.parse import urlparse

from bs4 import BeautifulSoup
from bs4.element import Tag
from httpx import URL

from pricewatch.adapters.base import AmbiguousExtraction, ExtractionError
from pricewatch.domain.dell_specs import RULES, clean
from pricewatch.domain.products import Money, ProductConfiguration, ProductIdentity, ProductSnapshot
from pricewatch.fetching.dell_entries import validate_model
from pricewatch.fetching.dell_options import selected_from_html
from pricewatch.fetching.types import AcquiredPage

PRICE_PRIORITY = (
    "embedded.product.sale_price",
    "jsonld.offers.price",
    "meta.product.price.amount",
    "visible.purchase_price",
)


def _text(value: object) -> str:
    return str(value).strip() if value is not None else ""


def _find_description(description: str, expression: str) -> str | None:
    match = re.search(expression, description, flags=re.I)
    return match.group(0).strip() if match else None


def _visible(soup: BeautifulSoup, identifier: str) -> str | None:
    element = soup.select_one(f'[data-testid="{identifier}"]')
    return element.get_text(" ", strip=True) if isinstance(element, Tag) else None


def _selected_option(soup: BeautifulSoup, expression: str) -> str | None:
    for card in soup.select(".option-grid-item"):
        indicator = card.select_one(".price.scoprice")
        title = card.select_one(RULES.titles)
        if (
            isinstance(indicator, Tag)
            and indicator.get_text(" ", strip=True).casefold() == "selected"
            and isinstance(title, Tag)
        ):
            name = title.get_text(" ", strip=True)
            if re.search(expression, clean(name), re.I):
                return name
    return None


class DellUsAdapter:
    def supports(self, url: URL) -> bool:
        return url.host in {"dell.com", "www.dell.com"} and url.path.startswith("/en-us/")

    def extract(self, page: AcquiredPage) -> ProductSnapshot:
        if not self.supports(URL(page.final_url)):
            raise ExtractionError("Not a Dell US product page")
        validate_model(URL(page.requested_url), URL(page.final_url))
        soup = BeautifulSoup(page.html, "lxml")
        structured: dict[str, object] = {}
        for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
            try:
                content = json.loads(script.get_text())
            except (ValueError, TypeError):
                continue
            products = content if isinstance(content, list) else [content]
            graph = [
                child
                for item in products
                if isinstance(item, dict) and isinstance(item.get("@graph"), list)
                for child in item["@graph"]
            ]
            for candidate in [*products, *graph]:
                if isinstance(candidate, dict) and candidate.get("@type") == "Product":
                    if structured and structured != candidate:
                        raise AmbiguousExtraction("Multiple Dell products on one page")
                    structured = candidate

        offers = structured.get("offers")
        if isinstance(offers, list):
            if len(offers) > 1 and not page.configured_offer:
                raise AmbiguousExtraction("Multiple Dell purchase offers")
            offers = offers[0] if len(offers) == 1 else None
        offer = offers if isinstance(offers, dict) else {}
        candidates: dict[str, Money] = {}
        try:
            selected = selected_from_html(page.html)
        except ValueError as error:
            raise ExtractionError("Configured Dell offer is not verifiable") from error
        if page.configured_offer is not None:
            if selected != page.configured_offer.selected:
                raise ExtractionError("Configured Dell options no longer match browser evidence")
            source = "browser.configured_purchase_price"
            price = Money("USD", page.configured_offer.price_minor)
        else:
            currency = _text(offer.get("priceCurrency")).upper()
            if offer.get("price") and currency:
                candidates["jsonld.offers.price"] = Money.from_decimal(
                    currency, _text(offer["price"])
                )
            amount = soup.find("meta", attrs={"property": "product:price:amount"})
            meta_currency = soup.find("meta", attrs={"property": "product:price:currency"})
            if isinstance(amount, Tag) and isinstance(meta_currency, Tag):
                candidates["meta.product.price.amount"] = Money.from_decimal(
                    _text(meta_currency.get("content")).upper(), _text(amount.get("content"))
                )
            visible_price = _visible(soup, "sale-price")
            if visible_price:
                digits = visible_price.replace("$", "").replace(",", "").strip()
                candidates["visible.purchase_price"] = Money.from_decimal("USD", digits)
            if not candidates:
                raise ExtractionError("No trusted Dell public purchase price found")
            if any(candidate.currency != "USD" for candidate in candidates.values()):
                raise ExtractionError("Dell US offer did not use USD")
            if len({candidate.minor for candidate in candidates.values()}) > 1:
                raise AmbiguousExtraction("Conflicting Dell purchase prices")
            source = next(source for source in PRICE_PRIORITY if source in candidates)
            price = candidates[source]

        canonical_tag = soup.find("link", attrs={"rel": "canonical"})
        canonical = (
            _text(canonical_tag.get("href"))
            if isinstance(canonical_tag, Tag) and canonical_tag.get("href")
            else page.final_url
        )
        if not self.supports(URL(canonical)):
            canonical = page.final_url
        sku = _text(structured.get("sku")) or urlparse(canonical).path.rstrip("/").split("/")[-1]
        sku = sku.lower()
        sku_source = "jsonld.sku" if structured.get("sku") else "url"
        if page.configured_offer is not None:
            live_products = soup.select("#hero-section[data-product-id]")
            final = urlparse(page.final_url)
            if live_products:
                if len(live_products) != 1:
                    raise ExtractionError("Configured Dell product identity is not verifiable")
                # Family JSON-LD can retain the default offer after the customizer opens.
                sku = _text(live_products[0].get("data-product-id")).lower()
                sku_source = "browser.configured_product_id"
            if "/spd/" not in final.path or final.path.rstrip("/").split("/")[-1].lower() != sku:
                raise ExtractionError("Configured Dell product identity is not verifiable")
            canonical = final._replace(fragment="").geturl()
        if not re.fullmatch(r"[a-z0-9_-]{3,160}", sku):
            raise ExtractionError("Dell product SKU is missing or invalid")
        description = _text(structured.get("description"))
        configuration = ProductConfiguration(
            cpu=selected.get("Processor")
            or _selected_option(soup, r"Core\s*(?:Ultra|i[3579])|Ryzen")
            or _visible(soup, "processor")
            or _find_description(description, r"(?:Intel )?Core Ultra\s*\d+\s*[A-Z0-9]+"),
            gpu=selected.get("Graphics Card")
            or _selected_option(soup, r"RTX\W*\d{4}|Radeon")
            or _visible(soup, "graphics")
            or _find_description(
                description, r"(?:NVIDIA )?(?:GeForce )?RTX\s*\d{4}(?:\s*\d+\s*GB)?"
            ),
            memory=selected.get("Memory")
            or _selected_option(soup, r"\d+\s*GB.*\bDDR")
            or _visible(soup, "memory")
            or _find_description(description, r"\d+\s*GB\s*DDR\d+"),
            storage=selected.get("Storage")
            or _selected_option(soup, r"\d+\s*(?:TB|GB).*(?:SSD|M\.2)")
            or _visible(soup, "storage")
            or _find_description(description, r"\d+\s*TB\s*SSD"),
            display=selected.get("Displays")
            or _selected_option(soup, r'\d{2}\s*(?:"|″|inch)')
            or _visible(soup, "display")
            or _find_description(description, r"\d+\s*(?:inch|\")\s*[A-Z0-9+]+\s*display"),
            os=page.configured_offer.selected.get("Operating System")
            if page.configured_offer
            else None,
            extras=page.configured_offer.selected if page.configured_offer else {},
        )
        if not configuration.gpu or not (
            configuration.cpu or configuration.memory or configuration.storage
        ):
            raise ExtractionError("Dell hardware configuration is incomplete")
        heading = soup.find("h1")
        name = _text(structured.get("name")) or (
            heading.get_text(" ", strip=True) if isinstance(heading, Tag) else ""
        )
        if not name:
            raise ExtractionError("Dell product name is missing")
        availability_text = _text(offer.get("availability")) or (_visible(soup, "stock") or "")
        availability = (
            "in_stock" if re.search(r"InStock|In stock", availability_text, re.I) else "unknown"
        )
        if re.search(r"OutOfStock|Out of stock", availability_text, re.I):
            availability = "out_of_stock"
        list_price = None
        original_price = _visible(soup, "list-price")
        if original_price:
            try:
                parsed_list_price = Money.from_decimal(
                    "USD", original_price.replace("$", "").replace(",", "").strip()
                )
                if parsed_list_price.minor > price.minor:
                    list_price = parsed_list_price
            except ValueError:
                pass
        discount = _visible(soup, "discount")
        coupon = _visible(soup, "coupon")
        return ProductSnapshot(
            identity=ProductIdentity("dell-us", sku=sku),
            canonical_url=canonical,
            name=name,
            configuration=configuration,
            price=price,
            list_price=list_price,
            discount_text=discount[:240] if discount else None,
            coupon_text=coupon[:500] if coupon else None,
            availability=availability,
            evidence={"price": source, "sku": sku_source},
            confidence=Decimal("0.95") if source != "visible.purchase_price" else Decimal("0.80"),
        )
