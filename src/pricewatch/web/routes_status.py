"""Compact administrator diagnostics without exposing secrets."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select

from pricewatch.db.models import CheckRun, Product
from pricewatch.domain.dell_specs import RULES
from pricewatch.web.dependencies import csrf_token, require_admin
from pricewatch.web.timezone import beijing_label

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parents[1] / "templates")
templates.env.filters["beijing"] = beijing_label


def _reason(outcome: str, category: str | None, message: str | None) -> str:
    if outcome == "needs_attention":
        return "商品或配置待确认"
    detail = (message or "").rsplit("; ", 1)[-1]
    for label, markers in [
        ("网站限制请求频率", ("HTTP 429",)),
        ("网站拒绝访问", ("HTTP 403",)),
        ("商品入口失效", ("HTTP 404", "HTTP 410", "跳转")),
        ("配置器未加载", ("配置器", "配置程序")),
        ("配置无法核对", ("配置已不存在", "配置与", "选中", "identity", "定位失败")),
        ("报价无法核对", ("价格", "成交价", "报价", "price")),
        ("网络或加载超时", ("网络", "超时", "timeout", "DNS")),
    ]:
        if any(marker in detail for marker in markers):
            return label
    if category == "DellConfiguratorUnavailable":
        return "配置器未加载"
    return "其他异常"


@router.get("/status")
async def status(request: Request) -> Response:
    admin = require_admin(request)
    with request.app.state.session_factory() as session:
        reasons: Counter[str] = Counter()
        columns = (CheckRun.outcome, CheckRun.error_category, CheckRun.error_message)
        for outcome, category, detail, count in session.execute(
            select(*columns, func.count())
            .where(
                CheckRun.created_at >= datetime.now(UTC) - timedelta(days=30),
                CheckRun.outcome.in_(("failed", "needs_attention")),
            )
            .group_by(*columns)
        ):
            reasons[_reason(outcome, category, detail)] += count
        recent = session.scalars(
            select(CheckRun).order_by(CheckRun.created_at.desc(), CheckRun.id.desc()).limit(10)
        ).all()
        products = session.scalars(
            select(Product).where(Product.status == "active").order_by(Product.next_check_at)
        ).all()
        names = dict(
            session.execute(
                select(Product.id, Product.name).where(
                    Product.id.in_([run.product_id for run in recent])
                )
            )
            .tuples()
            .all()
        )
    pending = len(request.app.state.scheduler.pending)
    if request.query_params.get("refresh") and pending == 0:
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request=request,
        name="status.html",
        context={
            "admin": admin,
            "csrf_token": csrf_token(request),
            "reasons": reasons.most_common(),
            "rules": RULES.source,
            "active": len(products),
            "last": recent[0] if recent else None,
            "recent": recent,
            "products": products,
            "pending": pending,
            "names": names,
        },
    )
