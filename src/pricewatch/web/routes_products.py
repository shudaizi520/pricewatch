"""Authenticated product dashboard and management workflows."""

import csv
import io
import secrets
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from httpx import URL
from sqlalchemy import func, select
from sqlalchemy.orm import Session, load_only

from pricewatch.adapters.base import ExtractionError
from pricewatch.db.models import Administrator, CheckRun, Observation, Product, Setting
from pricewatch.domain.dell_specs import same_choice
from pricewatch.domain.events import DomainEvent
from pricewatch.domain.products import Money, ProductSnapshot
from pricewatch.fetching.dell_entries import offer_id, recover_entry, validate_model
from pricewatch.fetching.dell_options import catalog_from_html
from pricewatch.fetching.http import AcquisitionError
from pricewatch.fetching.safety import UnsafeUrlError, validate_public_url
from pricewatch.fetching.types import AcquiredPage
from pricewatch.services.scheduler import check_time_key, parse_check_time
from pricewatch.web.configuration import configuration_rows, secondary_configuration_rows
from pricewatch.web.dependencies import csrf_token, require_admin, verify_csrf
from pricewatch.web.timezone import beijing_label, beijing_time

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parents[1] / "templates")
templates.env.filters["beijing"] = beijing_label


def _context(request: Request, **values: object) -> dict[str, object]:
    admin = require_admin(request)
    return {"request": request, "admin": admin, "csrf_token": csrf_token(request), **values}


def _product(request: Request, product_id: int) -> Product:
    require_admin(request)
    with request.app.state.session_factory() as session:
        product = session.get(Product, product_id)
        if product is None:
            raise HTTPException(404)
        session.expunge(product)
        return product  # type: ignore[no-any-return]


def _display_price(currency: str, minor: int) -> str:
    return f"{'$' if currency == 'USD' else currency + ' '}{minor / 100:.2f}"


def _price_change(observations: Sequence[Observation]) -> dict[str, str]:
    if len(observations) < 2 or observations[0].currency != observations[1].currency:
        return {"text": "暂无对比", "kind": "unknown"}
    delta = observations[0].price_minor - observations[1].price_minor
    if delta == 0:
        return {"text": "较上次持平", "kind": "flat"}
    direction = "上涨" if delta > 0 else "下降"
    return {
        "text": f"{direction} {_display_price(observations[0].currency, abs(delta))}",
        "kind": "up" if delta > 0 else "down",
    }


def _has_issue(product: Product, run: CheckRun | None) -> bool:
    return product.status == "needs_attention" or (
        product.status == "active"
        and run is not None
        and run.outcome in {"failed", "needs_attention"}
    )


def _overview(
    products: Sequence[Product], latest_checks: dict[int, CheckRun | None]
) -> dict[str, str | int]:
    due = [
        local
        for product in products
        if product.status == "active"
        if (local := beijing_time(product.next_check_at)) is not None
    ]
    abnormal_count = sum(_has_issue(product, latest_checks.get(product.id)) for product in products)
    return {
        "monitoring_count": sum(product.status == "active" for product in products),
        "abnormal_count": abnormal_count,
        "next_check_time": beijing_label(min(due)) if due else "未安排",
    }


def _check_status(run: CheckRun | None, pending: bool) -> dict[str, object]:
    if pending:
        return {
            "pending": True,
            "run_id": run.id if run else None,
            "status_kind": "running",
            "status_text": "正在检查…",
        }
    if run is None:
        return {
            "pending": False,
            "run_id": None,
            "status_kind": "idle",
            "status_text": "尚无检查记录",
        }
    trigger = {"manual": "手动", "scheduled": "自动", "initial": "首次"}.get(run.trigger, "")
    outcome = {"ok": "成功", "failed": "失败", "needs_attention": "需确认"}.get(
        run.outcome, "未完成"
    )
    return {
        "pending": False,
        "run_id": run.id,
        "status_kind": run.outcome,
        "status_text": f"{trigger}检查{outcome} · {beijing_label(run.created_at)} 北京时间",
    }


def _chart_points(observations: Sequence[Observation]) -> list[dict[str, object]]:
    # Keep the full history table, but never chart different currencies together.
    if not observations:
        return []
    ordered = [row for row in reversed(observations) if row.currency == observations[0].currency]
    low = min(item.price_minor for item in ordered)
    high = max(item.price_minor for item in ordered)
    span = high - low
    return [
        {
            "x": round(18 + index * 564 / (len(ordered) - 1)) if len(ordered) > 1 else 300,
            "y": round(142 - (item.price_minor - low) * 120 / span) if span else 82,
            "minor": item.price_minor,
            "date": beijing_label(item.observed_at),
            "price": _display_price(item.currency, item.price_minor),
        }
        for index, item in enumerate(ordered)
    ]


def _dashboard_state(
    session: Session, products: Sequence[Product], pending: set[int]
) -> tuple[dict[int, dict[str, object]], dict[str, str | int]]:
    """Use the same trusted quotes and check results on load and on refresh."""
    latest_id = (
        select(CheckRun.id)
        .where(CheckRun.product_id == Product.id)
        .order_by(CheckRun.created_at.desc(), CheckRun.id.desc())
        .limit(1)
        .correlate(Product)
        .scalar_subquery()
    )
    latest_checks: dict[int, CheckRun | None] = {
        run.product_id: run
        for run in session.scalars(
            select(CheckRun)
            .select_from(Product)
            .join(CheckRun, CheckRun.id == latest_id)
            .where(Product.status != "archived")
        )
    }
    ranked = (
        select(
            Observation.id,
            func.row_number()
            .over(
                partition_by=Observation.product_id,
                order_by=(Observation.observed_at.desc(), Observation.id.desc()),
            )
            .label("position"),
            func.min(Observation.price_minor)
            .over(partition_by=(Observation.product_id, Observation.currency))
            .label("lowest"),
        )
        .join(Product)
        .where(Observation.trusted.is_(True), Product.status != "archived")
        .subquery()
    )
    recent: dict[int, list[Observation]] = {}
    minimum: dict[int, int] = {}
    for row, low in session.execute(
        select(Observation, ranked.c.lowest)
        .options(load_only(Observation.product_id, Observation.price_minor, Observation.currency))
        .join(ranked, ranked.c.id == Observation.id)
        .where(ranked.c.position <= 30)
        .order_by(ranked.c.position)
    ):
        recent.setdefault(row.product_id, []).append(row)
        minimum.setdefault(row.product_id, low)

    states = {}
    for product in products:
        run = latest_checks.get(product.id)
        rows = recent.get(product.id, [])
        latest = rows[0] if rows else None
        change = _price_change(rows)
        states[product.id] = {
            **_check_status(run, product.id in pending),
            "status": product.status,
            "has_issue": _has_issue(product, run),
            "price": _display_price(latest.currency, latest.price_minor) if latest else "—",
            "lowest": f"最低 {_display_price(latest.currency, minimum[product.id])}"
            if latest
            else "尚无价格记录",
            "price_change_text": change["text"],
            "price_change_kind": change["kind"],
            "trend": [
                r.price_minor for r in reversed(rows) if latest and r.currency == latest.currency
            ],
        }
    return states, _overview(products, latest_checks)


@router.get("/", response_class=HTMLResponse)
async def dashboard(request: Request) -> Response:
    context = _context(request)
    with request.app.state.session_factory() as session:
        products = session.scalars(
            select(Product).where(Product.status != "archived").order_by(Product.id.desc())
        ).all()
        states, overview = _dashboard_state(
            session, products, set(request.app.state.scheduler.pending)
        )
        times = dict(
            session.execute(
                select(Setting.key, Setting.value_text).where(
                    Setting.key.in_([check_time_key(product.id) for product in products])
                )
            )
            .tuples()
            .all()
        )
        cards = [
            {
                "product": product,
                "configuration_rows": configuration_rows(product.configuration),
                "secondary_rows": secondary_configuration_rows(product.configuration),
                "check_time": times.get(check_time_key(product.id)),
                "check_state": states[product.id],
            }
            for product in products
        ]
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context={**context, "cards": cards, "overview": overview},
    )


@router.get("/check-status")
async def check_status(request: Request) -> JSONResponse:
    require_admin(request)
    with request.app.state.session_factory() as session:
        products = session.scalars(
            select(Product)
            .options(load_only(Product.status, Product.next_check_at))
            .where(Product.status != "archived")
        ).all()
        states, overview = _dashboard_state(
            session, products, set(request.app.state.scheduler.pending)
        )
    return JSONResponse(
        {"products": states, "summary": overview}, headers={"Cache-Control": "no-store"}
    )


@router.get("/products/new", response_class=HTMLResponse)
async def product_add(request: Request) -> Response:
    return templates.TemplateResponse(
        request=request,
        name="product_add.html",
        context=_context(request, preview=None, error=None, catalog=None),
    )


@router.post("/products/options", response_class=HTMLResponse)
async def product_options(
    request: Request, url: str = Form(), submitted_csrf: str = Form(alias="csrf_token")
) -> Response:
    verify_csrf(request, submitted_csrf)
    admin = require_admin(request)
    try:
        target = validate_public_url(url)
        if target.host not in {"dell.com", "www.dell.com"} or not target.path.startswith(
            "/en-us/shop/"
        ):
            raise ValueError("配置选择仅支持美国戴尔商品页")
        pipeline = request.app.state.check_service.pipeline
        if pipeline is None:
            raise ValueError("检查器尚未启动")

        async def read_catalog(entry: URL) -> AcquiredPage:
            if hasattr(pipeline, "dell_catalog"):
                return await pipeline.dell_catalog(entry)  # type: ignore[no-any-return]
            return await pipeline.browser.fetch(entry, dell_catalog=True)  # type: ignore[no-any-return]

        working, acquired = await recover_entry(target, read_catalog)
        validate_model(target, URL(acquired.final_url))
        if offer_id(target) and offer_id(URL(acquired.final_url)) not in {None, offer_id(target)}:
            raise ValueError("戴尔跳转到了其他商品编号, 请核对链接")
        catalog = catalog_from_html(acquired.html)
        if not catalog:
            raise ValueError("戴尔页面未提供可选配置")
    except (UnsafeUrlError, ValueError, RuntimeError, AcquisitionError) as error:
        return templates.TemplateResponse(
            request=request,
            name="product_add.html",
            context=_context(request, preview=None, catalog=None, error=str(error), url=url),
            status_code=422,
        )
    request.app.state.option_catalogs = {
        key: value
        for key, value in request.app.state.option_catalogs.items()
        if value[3] >= datetime.now(UTC) and value[0] != admin.id
    }
    token = secrets.token_urlsafe(32)
    request.app.state.option_catalogs[token] = (
        admin.id,
        str(target),
        catalog,
        datetime.now(UTC) + timedelta(minutes=15),
        working,
    )
    return templates.TemplateResponse(
        request=request,
        name="product_add.html",
        context=_context(
            request, preview=None, catalog=catalog, catalog_token=token, url=url, error=None
        ),
    )


@router.post("/products/preview", response_class=HTMLResponse)
async def product_preview(
    request: Request,
    url: str = Form(),
    catalog_token: str = Form(""),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    admin = require_admin(request)
    retry_catalog: dict[str, list[str]] | None = None
    recipe: dict[str, str] | None = None
    try:
        target = validate_public_url(url)
        working = target
        if catalog_token:
            entry = request.app.state.option_catalogs.get(catalog_token)
            if (
                entry is None
                or entry[0] != admin.id
                or entry[1] != str(target)
                or entry[3] < datetime.now(UTC)
            ):
                raise ValueError("配置选择已过期, 请重新读取")
            if len(entry) > 4:
                working = entry[4]
            form = await request.form()
            recipe = {}
            for group, choices in entry[2].items():
                label = str(form.get(f"option__{group}", ""))
                if label:
                    if label not in choices:
                        raise ValueError(f"选项已不可用: {group} / {label}")
                    recipe[group] = label
            retry_catalog = entry[2]
            if not recipe:
                recipe = None
        pipeline = request.app.state.check_service.pipeline
        if pipeline is None:
            raise ValueError("检查器尚未启动")
        adapter = request.app.state.check_service.registry.for_url(target)

        async def quote(entry_url: URL) -> ProductSnapshot:
            if recipe:
                _, result = await pipeline.acquire(entry_url, adapter, dell_selection=recipe)
            else:
                _, result = await pipeline.acquire(entry_url, adapter)
            return result  # type: ignore[no-any-return]

        working, snapshot = await recover_entry(working, quote)
        validate_model(target, URL(snapshot.canonical_url))
        if offer_id(target) and offer_id(target) != snapshot.identity.sku:
            raise ValueError("戴尔返回的商品编号与链接不符, 请核对链接")
        if recipe and any(
            not same_choice(k, v, snapshot.configuration.extras.get(k)) for k, v in recipe.items()
        ):
            raise ValueError("戴尔返回的配置与选择不符, 未采用默认报价")
    except (UnsafeUrlError, ValueError, RuntimeError, AcquisitionError, ExtractionError) as error:
        return templates.TemplateResponse(
            request=request,
            name="product_add.html",
            context=_context(
                request, preview=None, catalog=retry_catalog, error=str(error), url=url,
                catalog_token=catalog_token, recipe=recipe,
            ),
            status_code=422,
        )
    request.app.state.previews = {
        key: value
        for key, value in request.app.state.previews.items()
        if value[2] >= datetime.now(UTC) and value[0] != admin.id
    }
    token = secrets.token_urlsafe(32)
    request.app.state.previews[token] = (
        admin.id,
        snapshot,
        datetime.now(UTC) + timedelta(minutes=15),
        recipe,
        str(target),
        working,
    )
    return templates.TemplateResponse(
        request=request,
        name="product_add.html",
        context=_context(
            request,
            preview=snapshot,
            preview_token=token,
            error=None,
            catalog=None,
            recipe=recipe,
            preview_rows=configuration_rows(
                snapshot.configuration.as_record(), include_extras=True
            ),
            url=url,
        ),
    )


@router.post("/products/confirm")
async def product_confirm(
    request: Request, preview_token: str = Form(), submitted_csrf: str = Form(alias="csrf_token")
) -> Response:
    verify_csrf(request, submitted_csrf)
    admin = require_admin(request)
    entry = request.app.state.previews.pop(preview_token, None)
    if entry is None or entry[0] != admin.id or entry[2] < datetime.now(UTC):
        raise HTTPException(400, "预览已过期 请重新获取")
    snapshot: ProductSnapshot = entry[1]
    recipe: dict[str, str] | None = entry[3] if len(entry) > 3 else None
    original_url: str = entry[4] if len(entry) > 4 else snapshot.canonical_url
    with request.app.state.session_factory.begin() as session:
        candidates = session.scalars(
            select(Product).where(
                Product.source_site == snapshot.identity.site, Product.sku == snapshot.identity.sku
            )
        ).all()
        for existing in candidates:
            if existing.status != "archived" and (
                existing.dell_selection == recipe
                or (
                    recipe
                    and existing.dell_selection
                    and recipe.keys() == existing.dell_selection.keys()
                    and all(
                        same_choice(k, v, existing.dell_selection[k]) for k, v in recipe.items()
                    )
                )
            ):
                return RedirectResponse(f"/products/{existing.id}", status_code=303)
        product = Product(
            source_site=snapshot.identity.site,
            requested_url=original_url,
            canonical_url=snapshot.canonical_url,
            name=snapshot.name,
            sku=snapshot.identity.sku,
            dell_selection=recipe,
            status="paused",
        )
        session.add(product)
        session.flush()
        product_id = product.id
    request.app.state.check_service.accept_snapshot(
        product_id,
        snapshot,
        trigger="initial",
        successful_entry=entry[5] if len(entry) > 5 else None,
    )
    request.app.state.scheduler.schedule_product(product_id)
    return RedirectResponse(f"/products/{product_id}", status_code=303)


@router.get("/products/archived", response_class=HTMLResponse)
async def archived_products(request: Request) -> Response:
    require_admin(request)
    with request.app.state.session_factory() as session:
        latest_id = (
            select(Observation.id)
            .where(Observation.product_id == Product.id, Observation.trusted.is_(True))
            .order_by(Observation.observed_at.desc(), Observation.id.desc())
            .limit(1)
            .correlate(Product)
            .scalar_subquery()
        )
        products = session.execute(
            select(Product, Observation)
            .outerjoin(Observation, Observation.id == latest_id)
            .where(Product.status == "archived")
            .order_by(Product.id.desc())
        ).all()
    return templates.TemplateResponse(
        request=request,
        name="product_archived.html",
        context=_context(request, products=products),
    )


@router.get("/products/{product_id}", response_class=HTMLResponse)
async def product_detail(request: Request, product_id: int) -> Response:
    product = _product(request, product_id)
    with request.app.state.session_factory() as session:
        history = session.scalars(
            select(Observation)
            .where(Observation.product_id == product_id, Observation.trusted.is_(True))
            .order_by(Observation.observed_at.desc(), Observation.id.desc())
            .limit(100)
        ).all()
        pending = session.scalar(
            select(Observation)
            .where(Observation.product_id == product_id, Observation.trusted.is_(False))
            .order_by(Observation.observed_at.desc(), Observation.id.desc())
            .limit(1)
        )
        check_time_setting = session.get(Setting, check_time_key(product_id))
        check_time = check_time_setting.value_text if check_time_setting else None
    return templates.TemplateResponse(
        request=request,
        name="product_detail.html",
        context=_context(
            request,
            product=product,
            history=history,
            pending=pending,
            configuration_rows=configuration_rows(product.configuration, include_extras=True),
            chart_points=_chart_points(history),
            price_change=_price_change(history),
            history_changes=[
                _price_change(history[index : index + 2]) for index in range(len(history))
            ],
            checking=product_id in request.app.state.scheduler.pending,
            pending_rows=configuration_rows(pending.configuration, include_extras=True)
            if pending
            else [],
            check_time=check_time,
        ),
    )


@router.post("/products/{product_id}/check")
async def manual_check(
    request: Request,
    product_id: int,
    return_to: str = Form("detail"),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    request.app.state.scheduler.request_check(product_id, "manual")
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"pending": True}, status_code=202)
    destination = "/" if return_to == "dashboard" else f"/products/{product_id}"
    return RedirectResponse(destination, status_code=303)


def _time_conflicts(session: Session, product_id: int, check_time: str) -> bool:
    for active_id in session.scalars(
        select(Product.id).where(Product.status == "active", Product.id != product_id)
    ):
        setting = session.get(Setting, check_time_key(active_id))
        if setting is not None and setting.value_text == check_time:
            return True
    return False


def _submitted_check_time(check_time: str, check_hour: str, check_minute: str) -> str:
    """Accept the existing HH:MM API or the two-column time picker."""
    if check_hour or check_minute:
        return f"{check_hour}:{check_minute}"
    return check_time.strip()


@router.post("/products/{product_id}/check-time")
async def product_check_time(
    request: Request,
    product_id: int,
    check_time: str = Form(""),
    check_hour: str = Form(""),
    check_minute: str = Form(""),
    return_to: str = Form("dashboard"),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    destination = f"/products/{product_id}" if return_to == "detail" else "/"
    selected_time = _submitted_check_time(check_time, check_hour, check_minute)
    try:
        parse_check_time(selected_time)
    except ValueError:
        return RedirectResponse(f"{destination}?schedule_error=invalid", status_code=303)
    with request.app.state.session_factory.begin() as session:
        product = session.get(Product, product_id)
        assert product is not None
        if product.status == "active" and _time_conflicts(session, product_id, selected_time):
            return RedirectResponse(f"{destination}?schedule_error=conflict", status_code=303)
        setting = session.get(Setting, check_time_key(product_id))
        if setting is None:
            session.add(Setting(key=check_time_key(product_id), value_text=selected_time))
        else:
            setting.value_text = selected_time
    request.app.state.scheduler.schedule_product(product_id)
    return RedirectResponse(destination, status_code=303)


@router.post("/products/{product_id}/settings")
async def product_settings(
    request: Request,
    product_id: int,
    target_price: str = Form(""),
    notify_mode: str = Form("changes"),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    if notify_mode not in ("changes", "target_or_change"):
        raise HTTPException(422)
    try:
        target = (
            Money.from_decimal("USD", Decimal(target_price)).minor if target_price.strip() else None
        )
    except (InvalidOperation, ValueError, TypeError) as error:
        raise HTTPException(422, "目标价格不正确") from error
    with request.app.state.session_factory.begin() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.target_price_minor = target
        product.notify_mode = notify_mode
    request.app.state.scheduler.schedule_product(product_id)
    return RedirectResponse(f"/products/{product_id}", status_code=303)


@router.post("/products/{product_id}/pause")
async def pause_product(
    request: Request,
    product_id: int,
    return_to: str = Form("detail"),
    check_time: str = Form(""),
    check_hour: str = Form(""),
    check_minute: str = Form(""),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    destination = "/" if return_to == "dashboard" else f"/products/{product_id}"
    with request.app.state.session_factory.begin() as session:
        product = session.get(Product, product_id)
        assert product is not None
        selected_time = _submitted_check_time(check_time, check_hour, check_minute)
        if selected_time:
            try:
                parse_check_time(selected_time)
            except ValueError:
                return RedirectResponse(f"{destination}?schedule_error=invalid", status_code=303)
        setting = session.get(Setting, check_time_key(product_id))
        saved_time = setting.value_text if setting is not None else None
        if product.status == "active":
            product.status = "paused"
        elif product.status == "paused":
            effective_time = selected_time or saved_time
            if not effective_time:
                return RedirectResponse(f"{destination}?schedule_error=missing", status_code=303)
            if _time_conflicts(session, product_id, effective_time):
                return RedirectResponse(f"{destination}?schedule_error=conflict", status_code=303)
            product.status = "active"
        else:
            raise HTTPException(409)
        if selected_time:
            if setting is None:
                session.add(Setting(key=check_time_key(product_id), value_text=selected_time))
            else:
                setting.value_text = selected_time
    request.app.state.scheduler.schedule_product(product_id)
    return RedirectResponse(destination, status_code=303)


@router.post("/products/{product_id}/archive")
async def archive_product(
    request: Request, product_id: int, submitted_csrf: str = Form(alias="csrf_token")
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    with request.app.state.session_factory.begin() as session:
        product = session.get(Product, product_id)
        assert product is not None
        product.status = "archived"
    return RedirectResponse("/", status_code=303)


@router.post("/products/{product_id}/restore")
async def restore_product(
    request: Request, product_id: int, submitted_csrf: str = Form(alias="csrf_token")
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    with request.app.state.session_factory.begin() as session:
        product = session.get(Product, product_id)
        if product is None or product.status != "archived":
            raise HTTPException(409)
        product.status = "paused"
        product.next_check_at = None
    return RedirectResponse(f"/products/{product_id}", status_code=303)


@router.get("/products/{product_id}/delete", response_class=HTMLResponse)
async def delete_confirmation(request: Request, product_id: int) -> Response:
    product = _product(request, product_id)
    return templates.TemplateResponse(
        request=request,
        name="product_delete.html",
        context=_context(request, product=product),
    )


@router.post("/products/{product_id}/delete")
async def delete_product(
    request: Request,
    product_id: int,
    confirmation: str = Form(),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    product = _product(request, product_id)
    if product.status != "archived" or confirmation != "DELETE":
        raise HTTPException(400, "请先归档并输入 DELETE 确认")
    with request.app.state.session_factory.begin() as session:
        stored = session.get(Product, product_id)
        setting = session.get(Setting, check_time_key(product_id))
        if setting is not None:
            session.delete(setting)
        session.delete(stored)
    return RedirectResponse("/", status_code=303)


@router.post("/products/{product_id}/confirm-configuration")
async def confirm_configuration(
    request: Request,
    product_id: int,
    action: str = Form("adopt"),
    pending_id: int | None = Form(None),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    _product(request, product_id)
    if action not in ("adopt", "separate"):
        raise HTTPException(422)
    initial_event = None
    target_product_id = product_id
    with request.app.state.session_factory.begin() as session:
        product = session.get(Product, product_id)
        assert product is not None
        if product.status != "needs_attention":
            raise HTTPException(409)
        if action == "separate" and product.dell_selection:
            raise HTTPException(409, "此卡片已绑定戴尔配置; 请从添加商品创建另一张配置卡片")
        pending = session.scalar(
            select(Observation)
            .where(Observation.product_id == product_id, Observation.trusted.is_(False))
            .order_by(Observation.observed_at.desc(), Observation.id.desc())
            .limit(1)
        )
        if pending is None:
            raise HTTPException(409, "没有待确认的新配置")
        if pending_id is not None and pending_id != pending.id:
            raise HTTPException(409, "待确认记录已更新, 请刷新并重新核对")
        pending_configuration = pending.configuration or {}
        structured_configuration = {
            key: value
            for key, value in pending_configuration.items()
            if key not in ("sku", "canonical_url", "name")
        }
        if action == "separate":
            fresh = Product(
                source_site=product.source_site,
                requested_url=pending_configuration.get("canonical_url") or product.requested_url,
                canonical_url=pending_configuration.get("canonical_url") or product.canonical_url,
                name=pending_configuration.get("name") or product.name,
                sku=pending_configuration.get("sku"),
                configuration=structured_configuration,
                configuration_fingerprint=pending.configuration_fingerprint,
                check_interval_hours=product.check_interval_hours,
                last_checked_at=pending.observed_at,
                last_success_at=pending.observed_at,
                status="paused",
            )
            session.add(fresh)
            session.flush()
            pending.product_id = fresh.id
            pending.trusted = True
            product.status = "paused"
            product.next_check_at = None
            target_product_id = fresh.id
            initial_event = DomainEvent(
                fresh.id,
                "initial_observation",
                datetime.now(UTC),
                {},
                {"price_minor": pending.price_minor, "currency": pending.currency},
            )
            request.app.state.check_service._queue_events(session, fresh, [initial_event])
        else:
            pending.trusted = True
            product.configuration = structured_configuration
            product.configuration_fingerprint = pending.configuration_fingerprint
            if (
                product.source_site == "dell-us"
                and pending_configuration.get("sku")
                and pending_configuration["sku"] != product.sku
                and pending_configuration.get("canonical_url")
            ):
                product.requested_url = pending_configuration["canonical_url"]
            product.sku = pending_configuration.get("sku") or product.sku
            product.name = pending_configuration.get("name") or product.name
            product.canonical_url = (
                pending_configuration.get("canonical_url") or product.canonical_url
            )
            product.last_success_at = pending.observed_at
            product.status = "paused"
            product.next_check_at = None
    if action == "separate":
        request.app.state.scheduler.schedule_product(target_product_id)
        if initial_event is not None:
            request.app.state.check_service._notify([initial_event])
    return RedirectResponse(f"/products/{target_product_id}", status_code=303)


@router.get("/products/{product_id}/history.csv")
async def history_csv(request: Request, product_id: int) -> Response:
    _product(request, product_id)
    with request.app.state.session_factory() as session:
        rows = session.scalars(
            select(Observation)
            .where(Observation.product_id == product_id, Observation.trusted.is_(True))
            .order_by(Observation.observed_at.asc())
        ).all()
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerow(("observed_at_beijing", "currency", "price_minor", "price", "availability"))
        for row in rows:
            local_time = beijing_time(row.observed_at)
            assert local_time is not None
            writer.writerow(
                (
                    local_time.isoformat(),
                    row.currency,
                    row.price_minor,
                    f"{row.price_minor / 100:.2f}",
                    row.availability,
                )
            )
    return Response(
        buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="product-{product_id}.csv"'},
    )


@router.post("/theme")
async def set_theme(
    request: Request, theme: str = Form(), submitted_csrf: str = Form(alias="csrf_token")
) -> Response:
    verify_csrf(request, submitted_csrf)
    admin = require_admin(request)
    if theme not in ("system", "light", "dark"):
        raise HTTPException(422)
    with request.app.state.session_factory.begin() as session:
        stored = session.get(Administrator, admin.id)
        assert stored is not None
        stored.theme = theme
    if "application/json" in request.headers.get("accept", ""):
        return JSONResponse({"theme": theme})
    return RedirectResponse("/", status_code=303)
