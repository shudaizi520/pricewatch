"""Compact administrator diagnostics without exposing secrets."""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select

from pricewatch.db.models import CheckRun, Product
from pricewatch.web.dependencies import csrf_token, require_admin
from pricewatch.web.timezone import beijing_label

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parents[1] / "templates")
templates.env.filters["beijing"] = beijing_label


@router.get("/status")
async def status(request: Request) -> Response:
    admin = require_admin(request)
    with request.app.state.session_factory() as session:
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
            "active": len(products),
            "last": recent[0] if recent else None,
            "recent": recent,
            "products": products,
            "pending": pending,
            "names": names,
        },
    )
