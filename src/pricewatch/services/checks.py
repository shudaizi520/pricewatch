"""Trusted observation comparison and persistent check outcomes."""

import gc
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from httpx import URL
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pricewatch.adapters.base import ExtractionError
from pricewatch.adapters.registry import AdapterRegistry
from pricewatch.db.models import CheckRun, Observation, Product, Setting
from pricewatch.domain.dell_specs import same_choice
from pricewatch.domain.events import DomainEvent
from pricewatch.domain.products import ProductConfiguration, ProductSnapshot
from pricewatch.domain.recovery import failure_retry_at
from pricewatch.fetching.browser import AcquisitionPipeline, DellConfiguratorUnavailable
from pricewatch.fetching.dell_entries import add_links, dell_check_entries, recover_entry
from pricewatch.fetching.http import AcquisitionError
from pricewatch.fetching.safety import UnsafeUrlError
from pricewatch.services.notifications import Channel, NotificationService, queued_delivery

CheckTrigger = Literal["initial", "manual", "scheduled"]


def dell_entry_key(product_id: int) -> str:
    return f"dell_entry_preference:{product_id}"


def event_key(event: DomainEvent) -> str:
    return event.key()


@dataclass(slots=True)
class CheckOutcome:
    product: Product
    events: list[DomainEvent]
    status: str

    def events_of_type(self, kind: str) -> list[DomainEvent]:
        return [event for event in self.events if event.kind == kind]


class CheckService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        pipeline: AcquisitionPipeline | None = None,
        registry: AdapterRegistry | None = None,
        dell_lookup: Callable[[str], Awaitable[list[ProductSnapshot]]] | None = None,
        notifiers: dict[Channel, NotificationService] | None = None,
    ) -> None:
        self.factory = factory
        self.pipeline = pipeline
        self.registry = registry or AdapterRegistry()
        self.dell_lookup = dell_lookup
        self.notifiers = notifiers

    def _notify(self, events: list[DomainEvent]) -> None:
        for notifier in (self.notifiers or {}).values():
            for event in events:
                notifier.deliver(event)

    def _queue_events(self, session: Session, product: Product, events: list[DomainEvent]) -> None:
        if not product.notifications_enabled:
            return
        # Standalone checks without a dispatcher retain the original Feishu outbox.
        channels: list[Channel] = ["feishu"] if self.notifiers is None else list(self.notifiers)
        for event in events:
            for channel in channels:
                session.add(queued_delivery(event, product, channel))

    def accept_snapshot(
        self,
        product_id: int,
        snapshot: ProductSnapshot,
        observed_at: datetime | None = None,
        trigger: CheckTrigger = "manual",
        successful_entry: URL | None = None,
        acquisition_method: str | None = None,
    ) -> CheckOutcome:
        now = observed_at or datetime.now(UTC)
        events: list[DomainEvent] = []
        with self.factory.begin() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise LookupError("Product not found")
            previous = session.scalar(
                select(Observation)
                .where(Observation.product_id == product_id, Observation.trusted.is_(True))
                .order_by(Observation.observed_at.desc(), Observation.id.desc())
                .limit(1)
            )
            pending = session.scalar(
                select(Observation)
                .where(Observation.product_id == product_id, Observation.trusted.is_(False))
                .order_by(Observation.observed_at.desc(), Observation.id.desc())
                .limit(1)
            )
            fingerprint = snapshot.configuration.fingerprint()
            identity_drift = snapshot.identity.site != product.source_site or (
                product.source_site != "dell-us"
                and previous is not None
                and (
                    (
                        product.name is not None
                        and product.name.casefold() != snapshot.name.casefold()
                    )
                    or (
                        not product.sku
                        and product.canonical_url is not None
                        and product.canonical_url != snapshot.canonical_url
                    )
                )
            )
            if identity_drift:
                product.status = "needs_attention"
                events.append(
                    DomainEvent(
                        product_id,
                        "configuration_changed",
                        now,
                        {"name": product.name, "url": product.canonical_url},
                        {"name": snapshot.name, "url": snapshot.canonical_url},
                    )
                )
            elif product.sku and snapshot.identity.sku and product.sku != snapshot.identity.sku:
                product.status = "needs_attention"
                events.append(
                    DomainEvent(
                        product_id,
                        "configuration_changed",
                        now,
                        {"sku": product.sku},
                        {"sku": snapshot.identity.sku},
                    )
                )
            elif (
                previous is not None
                and (
                    ProductConfiguration.from_record(previous.configuration).fingerprint()
                    if previous.configuration
                    and any(
                        key in previous.configuration
                        for key in ("cpu", "gpu", "memory", "storage", "display", "os", "extras")
                    )
                    else previous.configuration_fingerprint
                )
                != fingerprint
            ):
                product.status = "needs_attention"
                events.append(
                    DomainEvent(
                        product_id,
                        "configuration_changed",
                        now,
                        {
                            "fingerprint": previous.configuration_fingerprint,
                            "summary": (
                                ProductConfiguration.from_record(previous.configuration).summary()
                                if previous.configuration
                                else None
                            ),
                        },
                        {"fingerprint": fingerprint, "summary": snapshot.configuration.summary()},
                        configuration_changes=(
                            snapshot.configuration.changes_from(
                                ProductConfiguration.from_record(previous.configuration)
                            )
                            if previous.configuration else ()
                        ),
                    )
                )
            else:
                if previous is None:
                    events.append(
                        DomainEvent(
                            product_id,
                            "initial_observation",
                            now,
                            {},
                            {
                                "price_minor": snapshot.price.minor,
                                "currency": snapshot.price.currency,
                            },
                        )
                    )
                else:
                    if previous.currency != snapshot.price.currency:
                        product.status = "needs_attention"
                        events.append(
                            DomainEvent(
                                product_id,
                                "configuration_changed",
                                now,
                                {"currency": previous.currency},
                                {"currency": snapshot.price.currency},
                            )
                        )
                    if product.status != "needs_attention":
                        if previous.price_minor != snapshot.price.minor:
                            events.append(
                                DomainEvent(
                                    product_id,
                                    "price_changed",
                                    now,
                                    {"price_minor": previous.price_minor},
                                    {
                                        "price_minor": snapshot.price.minor,
                                        "currency": snapshot.price.currency,
                                    },
                                )
                            )
                        if previous.availability != snapshot.availability:
                            events.append(
                                DomainEvent(
                                    product_id,
                                    "stock_changed",
                                    now,
                                    {"availability": previous.availability},
                                    {
                                        "availability": snapshot.availability,
                                        "price_minor": snapshot.price.minor,
                                        "currency": snapshot.price.currency,
                                    },
                                )
                            )
                        if (
                            previous.list_price_minor
                            != (snapshot.list_price.minor if snapshot.list_price else None)
                            or previous.coupon_text != snapshot.coupon_text
                            or previous.discount_text != snapshot.discount_text
                        ):
                            events.append(
                                DomainEvent(
                                    product_id,
                                    "offer_changed",
                                    now,
                                    {
                                        "coupon": previous.coupon_text,
                                        "discount": previous.discount_text,
                                    },
                                    {
                                        "coupon": snapshot.coupon_text,
                                        "discount": snapshot.discount_text,
                                        "price_minor": snapshot.price.minor,
                                        "currency": snapshot.price.currency,
                                    },
                                )
                            )
                if product.status != "needs_attention":
                    daily_checkpoint = previous is None or previous.observed_at.date() < now.date()
                    if events or daily_checkpoint:
                        session.add(
                            Observation(
                                product_id=product_id,
                                currency=snapshot.price.currency,
                                price_minor=snapshot.price.minor,
                                list_price_minor=snapshot.list_price.minor
                                if snapshot.list_price
                                else None,
                                discount_text=snapshot.discount_text,
                                coupon_text=snapshot.coupon_text,
                                availability=snapshot.availability,
                                configuration_fingerprint=fingerprint,
                                configuration=snapshot.configuration.as_record(),
                                evidence=snapshot.evidence,
                                observed_at=now,
                                trusted=True,
                            )
                        )
                    if product.failure_reported:
                        events.append(
                            DomainEvent(
                                product_id,
                                "check_recovered",
                                now,
                                {},
                                {
                                    "price_minor": snapshot.price.minor,
                                    "currency": snapshot.price.currency,
                                },
                            )
                        )
                    product.failure_reported = False
                    product.consecutive_failures = 0
                    product.canonical_url = snapshot.canonical_url
                    product.name = snapshot.name
                    product.sku = snapshot.identity.sku or product.sku
                    product.configuration_fingerprint = fingerprint
                    product.configuration = snapshot.configuration.as_record()
                    product.last_success_at = now
                    if (
                        product.source_site == "dell-us" and product.dell_selection
                        and successful_entry is not None
                        and successful_entry.scheme == "https"
                        and successful_entry.host in {"www.dell.com", "dell.com"}
                        and successful_entry.port in {None, 443}
                        and successful_entry.path.startswith("/en-us/shop/")
                        and not successful_entry.userinfo
                        and not successful_entry.query and not successful_entry.fragment
                    ):
                        entry_setting = session.get(Setting, dell_entry_key(product_id))
                        if entry_setting is None:
                            entry_setting = Setting(key=dell_entry_key(product_id))
                            session.add(entry_setting)
                        if entry_setting.value_text != str(successful_entry):
                            entry_setting.value_text = str(successful_entry)
            if product.status == "needs_attention":
                if (
                    pending is None or pending.configuration_fingerprint != fingerprint
                    or (pending.configuration or {}).get("sku") != snapshot.identity.sku
                ):
                    session.add(
                        Observation(
                            product_id=product_id,
                            currency=snapshot.price.currency,
                            price_minor=snapshot.price.minor,
                            list_price_minor=snapshot.list_price.minor
                            if snapshot.list_price
                            else None,
                            discount_text=snapshot.discount_text,
                            coupon_text=snapshot.coupon_text,
                            availability=snapshot.availability,
                            configuration_fingerprint=fingerprint,
                            configuration={
                                **snapshot.configuration.as_record(),
                                "sku": snapshot.identity.sku,
                                "canonical_url": snapshot.canonical_url,
                                "name": snapshot.name,
                            },
                            evidence=snapshot.evidence,
                            observed_at=now,
                            trusted=False,
                        )
                    )
                elif (
                    pending is not None
                    and (pending.configuration or {}).get("name") == snapshot.name
                ):
                    events = []
            product.last_checked_at = now
            session.add(
                CheckRun(
                    product_id=product_id,
                    trigger=trigger,
                    outcome="ok" if product.status != "needs_attention" else "needs_attention",
                    acquisition_method=acquisition_method,
                    created_at=now,
                )
            )
            self._queue_events(session, product, events)
            session.flush()
            session.expunge(product)
        self._notify(events)
        return CheckOutcome(
            product, events, "ok" if product.status != "needs_attention" else "needs_attention"
        )

    def record_failure(
        self,
        product_id: int,
        category: str,
        trigger: CheckTrigger = "scheduled",
        error_message: str | None = None,
    ) -> CheckOutcome:
        now = datetime.now(UTC)
        events: list[DomainEvent] = []
        with self.factory.begin() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise LookupError("Product not found")
            product.consecutive_failures += 1
            product.last_checked_at = now
            if product.status == "active":
                product.next_check_at = failure_retry_at(
                    now, product.consecutive_failures, product.next_check_at,
                )
            if product.consecutive_failures >= 2 and not product.failure_reported:
                product.failure_reported = True
                events.append(
                    DomainEvent(
                        product_id,
                        "check_failed",
                        now,
                        {},
                        {
                            "category": category,
                            "detail": error_message[:240] if error_message else None,
                        },
                    )
                )
            session.add(
                CheckRun(
                    product_id=product_id,
                    trigger=trigger,
                    outcome="failed",
                    error_category=category,
                    error_message=error_message,
                    created_at=now,
                )
            )
            self._queue_events(session, product, events)
            session.flush()
            session.expunge(product)
        self._notify(events)
        return CheckOutcome(product, events, "failed")

    async def check_product(self, product_id: int, trigger: CheckTrigger) -> CheckOutcome:
        pipeline = self.pipeline
        if pipeline is None:
            raise RuntimeError("Acquisition pipeline is not configured")
        with self.factory() as session:
            product = session.get(Product, product_id)
            if product is None:
                raise LookupError("Product not found")
            url = URL(product.canonical_url or product.requested_url)
            original_url = URL(product.requested_url)
            sku = product.sku
            site = product.source_site
            dell_selection = product.dell_selection
            entry_setting = session.get(Setting, dell_entry_key(product_id))
            preferred_entry = entry_setting.value_text if entry_setting else None
        entry_failures: list[str] = []
        current_entry_label = "直达入口"
        successful_entry = None
        acquisition_method = None
        try:
            adapter = self.registry.for_url(url)
            if dell_selection:
                entries = (dell_check_entries(original_url, url, sku, preferred_entry)
                           if site == "dell-us" else [("直达入口", url)])
                all_proxy_denied = True
                for index, (current_entry_label, entry_url) in enumerate(entries):
                    try:
                        _, snapshot = await pipeline.acquire(
                            entry_url, adapter, dell_selection=dell_selection,
                        )
                        successful_entry = entry_url
                        break
                    except AcquisitionError as error:
                        add_links(entries,index,error)
                        all_proxy_denied = all_proxy_denied and error.status_code == 403
                        if (
                            index == len(entries) - 1 and site == "dell-us"
                            and all_proxy_denied
                            and getattr(pipeline, "allow_dell_direct_fallback", False)
                        ):
                            entry_failures.append(f"{current_entry_label} HTTP 403")
                            current_entry_label = "直连备用"
                            direct_target = (original_url if any(
                                candidate == original_url for _, candidate in entries
                            ) else url)
                            _, snapshot = await pipeline.acquire_direct(
                                direct_target, adapter, dell_selection=dell_selection,
                            )
                            successful_entry = direct_target
                            acquisition_method = "browser-direct"
                            break
                        if index == len(entries) - 1 or (
                            error.status_code not in {403, 404, 410}
                            and not isinstance(error, DellConfiguratorUnavailable)
                        ):
                            raise
                        # Keep entry failure summaries, not URLs/cookies, and count
                        # all bounded entry attempts as one logical check.
                        reason = (str(error)[:40] if isinstance(error, DellConfiguratorUnavailable)
                                  else f"HTTP {error.status_code}")
                        separator = ": " if isinstance(error, DellConfiguratorUnavailable) else " "
                        entry_failures.append(f"{current_entry_label}{separator}{reason}")
                if any(
                    not same_choice(group, label, snapshot.configuration.extras.get(group))
                    for group, label in dell_selection.items()
                ):
                    raise ExtractionError("戴尔返回的配置与此卡片选择不符")
            elif site == "dell-us":
                async def fetch_default(entry: URL) -> ProductSnapshot:
                    return (await pipeline.acquire(entry, adapter))[1]

                successful_entry, snapshot = await recover_entry(url, fetch_default)
            else:
                _, snapshot = await pipeline.acquire(url, adapter)
        except Exception as error:
            if not dell_selection and site == "dell-us" and sku and self.dell_lookup:
                candidates = await self.dell_lookup(sku)
                if len(candidates) == 1 and candidates[0].identity.sku == sku:
                    return self.accept_snapshot(product_id, candidates[0], trigger=trigger)
                if len(candidates) > 1:
                    with self.factory.begin() as session:
                        item = session.get(Product, product_id)
                        if item is not None:
                            item.status = "needs_attention"
            detail = (
                str(error)[:240]
                if isinstance(error, (AcquisitionError, ExtractionError, UnsafeUrlError))
                else None
            )
            if entry_failures:
                final_failure = f"{current_entry_label}: {detail or type(error).__name__}"
                detail = "; ".join([*entry_failures, final_failure])[:240]
            return self.record_failure(product_id, type(error).__name__, trigger, detail)
        else:
            return self.accept_snapshot(
                product_id, snapshot, trigger=trigger, successful_entry=successful_entry,
                acquisition_method=acquisition_method,
            )
        finally:
            # BeautifulSoup and lxml build cyclic DOM graphs. A price check is an infrequent,
            # bounded job, so collect those transient graphs immediately instead of retaining
            # them until Python's next heuristic collection.
            gc.collect()
