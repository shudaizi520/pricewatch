"""Administrator settings, notification channels and downloadable backups."""

from pathlib import Path

from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from pricewatch.db.models import Administrator, BackupRecord, NotificationDelivery, Setting
from pricewatch.services.auth import hash_password, verify_password
from pricewatch.services.crypto import SecretBox
from pricewatch.services.notifications import (
    DESTINATIONS,
    Channel,
    load_notifiers,
    normalize_bark_key,
    normalize_feishu_destination,
)
from pricewatch.web.dependencies import csrf_token, require_admin, verify_csrf
from pricewatch.web.forms import FormError, validate_password
from pricewatch.web.timezone import beijing_label

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).parents[1] / "templates")
templates.env.filters["beijing"] = beijing_label


@router.get("/settings")
async def settings_page(request: Request) -> Response:
    admin = require_admin(request)
    with request.app.state.session_factory() as session:
        configured = session.get(Setting, "feishu_webhook") is not None
        bark_configured = session.get(Setting, "bark_device_key") is not None
        signing_configured = session.get(Setting, "feishu_signing_secret") is not None
        backups = session.scalars(
            select(BackupRecord).order_by(BackupRecord.created_at.desc()).limit(10)
        ).all()
    return templates.TemplateResponse(
        request=request,
        name="settings.html",
        context={
            "admin": admin,
            "csrf_token": csrf_token(request),
            "configured": configured,
            "bark_configured": bark_configured,
            "channels": set(request.app.state.check_service.notifiers),
            "signing_configured": signing_configured,
            "backups": backups,
            "message": None,
        },
    )


@router.post("/settings")
async def save_settings(
    request: Request,
    feishu_webhook: str = Form(),
    feishu_signing_secret: str = Form(""),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    require_admin(request)
    box = SecretBox(request.app.state.settings.app_secret_key.get_secret_value())
    with request.app.state.session_factory() as session:
        saved_webhook = session.get(Setting, "feishu_webhook")
        saved_signing = session.get(Setting, "feishu_signing_secret")
        webhook = feishu_webhook.strip() or (
            box.decrypt(saved_webhook.value_text)
            if saved_webhook is not None and saved_webhook.value_text
            else ""
        )
        signing = feishu_signing_secret.strip() or (
            box.decrypt(saved_signing.value_text)
            if saved_signing is not None and saved_signing.value_text
            else ""
        )
    if not webhook:
        raise HTTPException(422, "请先填写飞书 Webhook")
    try:
        normalize_feishu_destination(webhook)
    except ValueError as error:
        raise HTTPException(422, "飞书 Webhook 格式不正确") from error
    with request.app.state.session_factory.begin() as session:
        row = session.get(Setting, "feishu_webhook")
        if row is None:
            row = Setting(key="feishu_webhook")
            session.add(row)
        row.value_text = box.encrypt(webhook)
        if signing:
            signed = session.get(Setting, "feishu_signing_secret")
            if signed is None:
                signed = Setting(key="feishu_signing_secret")
                session.add(signed)
            signed.value_text = box.encrypt(signing)
    _reload_channels(request)
    return RedirectResponse("/settings?saved=1", status_code=303)


def _reload_channels(request: Request) -> None:
    state = request.app.state
    state.check_service.notifiers = load_notifiers(
        state.session_factory, state.settings.app_secret_key
    )


def _cancel_pending(session: Session, channel: Channel) -> None:
    session.execute(
        update(NotificationDelivery)
        .where(
            NotificationDelivery.destination_type == channel,
            NotificationDelivery.status.in_(("pending", "failed")),
            NotificationDelivery.attempts < 3,
        )
        .values(status="cancelled")
    )


@router.post("/settings/bark")
async def save_bark(
    request: Request,
    bark_device_key: str = Form(""),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    require_admin(request)
    try:
        key = normalize_bark_key(bark_device_key)
    except ValueError:
        return RedirectResponse("/settings?bark=invalid#bark", status_code=303)
    box = SecretBox(request.app.state.settings.app_secret_key.get_secret_value())
    with request.app.state.session_factory.begin() as session:
        row = session.get(Setting, "bark_device_key")
        if row is None:
            row = Setting(key="bark_device_key")
            session.add(row)
        elif row.value_text and box.decrypt(row.value_text) != key:
            _cancel_pending(session, "bark")
        row.value_text = box.encrypt(key)
        row.value_json = {"enabled": True}
    _reload_channels(request)
    return RedirectResponse("/settings?bark=saved#bark", status_code=303)


@router.post("/settings/notifications/{channel}/enabled")
async def enable_channel(
    request: Request,
    channel: Channel,
    enabled: bool = Form(),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    require_admin(request)
    with request.app.state.session_factory.begin() as session:
        row = session.get(Setting, DESTINATIONS[channel])
        if not row or not row.value_text:
            raise HTTPException(400, "请先保存通知设置")
        row.value_json = {**(row.value_json or {}), "enabled": enabled}
        if not enabled:
            _cancel_pending(session, channel)
    _reload_channels(request)
    panel = "bark" if channel == "bark" else "notifications"
    return RedirectResponse(f"/settings#{panel}", status_code=303)


@router.post("/settings/bark/test")
def bark_test(request: Request, submitted_csrf: str = Form(alias="csrf_token")) -> Response:
    verify_csrf(request, submitted_csrf)
    require_admin(request)
    notifier = request.app.state.check_service.notifiers.get("bark")
    if notifier is None:
        raise HTTPException(400, "请先保存并启用 Bark 通知")
    result = "sent" if notifier.test_bark().sent else "failed"
    return RedirectResponse(f"/settings?bark={result}#bark", status_code=303)


@router.post("/settings/notifications/test")
def notification_test(request: Request, submitted_csrf: str = Form(alias="csrf_token")) -> Response:
    verify_csrf(request, submitted_csrf)
    require_admin(request)
    notifier = request.app.state.check_service.notifiers.get("feishu")
    if notifier is None:
        raise HTTPException(400, "请先保存飞书 Webhook")
    result = notifier.test_feishu()
    return RedirectResponse(
        "/settings?test=sent" if result.sent else "/settings?test=failed", status_code=303
    )


@router.post("/settings/password")
async def change_password(
    request: Request,
    current_password: str = Form(),
    new_password: str = Form(),
    submitted_csrf: str = Form(alias="csrf_token"),
) -> Response:
    verify_csrf(request, submitted_csrf)
    admin = require_admin(request)
    try:
        validated = validate_password(new_password)
    except FormError as error:
        raise HTTPException(422, str(error)) from error
    with request.app.state.session_factory.begin() as session:
        stored = session.get(Administrator, admin.id)
        assert stored is not None
        if not verify_password(current_password, stored.password_hash):
            raise HTTPException(403, "当前密码不正确")
        stored.password_hash = hash_password(validated)
    return RedirectResponse("/settings?password=changed", status_code=303)


@router.post("/backups/create")
async def backup_create(
    request: Request, submitted_csrf: str = Form(alias="csrf_token")
) -> dict[str, str]:
    verify_csrf(request, submitted_csrf)
    require_admin(request)
    record = request.app.state.backups.create("manual")
    return {
        "download_url": f"/backups/{record.id}/download",
        "checksum": record.checksum,
        "created_at": beijing_label(record.created_at),
    }


@router.get("/backups/{backup_id}/download")
async def backup_download(request: Request, backup_id: int) -> Response:
    require_admin(request)
    with request.app.state.session_factory() as session:
        record = session.get(BackupRecord, backup_id)
        if record is None:
            raise HTTPException(404)
        filename = record.filename
        checksum = record.checksum
    path = request.app.state.backups.directory / filename
    if path.name != filename or not path.is_file():
        raise HTTPException(404)
    if request.app.state.backups.verify(path).checksum != checksum:
        raise HTTPException(409, "备份校验失败")
    if path.stat().st_size > 64 * 1024 * 1024:
        raise HTTPException(413, "备份较大 请通过 TrueNAS 下载数据集")
    return Response(
        path.read_bytes(),
        media_type="application/octet-stream",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
