import re

import pytest
from sqlalchemy import select

from pricewatch.db.models import Setting


def token(html):
    return re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)


@pytest.mark.anyio
async def test_save_feishu_encrypted_and_status_redacts_secret(client):
    page = await client.get("/initialize")
    await client.post(
        "/initialize",
        data={
            "username": "owner",
            "password": "VeryStrongSecret123!",
            "confirm_password": "VeryStrongSecret123!",
            "csrf_token": token(page.text),
        },
    )
    app = client._transport.app
    page = await client.get("/settings")
    webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/0123456789abcdef0123456789abcdef"
    result = await client.post(
        "/settings",
        data={
            "feishu_webhook": webhook,
            "feishu_signing_secret": "private-sign-key",
            "csrf_token": token(page.text),
        },
    )
    assert result.status_code == 303
    with app.state.session_factory() as session:
        stored = session.scalar(select(Setting).where(Setting.key == "feishu_webhook"))
        assert webhook not in stored.value_text
        signing = session.get(Setting, "feishu_signing_secret")
        assert signing is not None
        assert "private-sign-key" not in signing.value_text
    created = await client.post("/backups/create", data={"csrf_token": token(page.text)})
    assert created.status_code == 200
    assert created.json()["created_at"] in (await client.get("/settings")).text
    downloaded = await client.get(created.json()["download_url"])
    assert downloaded.status_code == 200
    assert webhook.encode() not in downloaded.content
    assert b"private-sign-key" not in downloaded.content
    assert webhook not in (await client.get("/settings")).text
    assert webhook not in (await client.get("/status")).text
    assert "private-sign-key" not in (await client.get("/settings")).text


@pytest.mark.anyio
async def test_bark_settings_and_test_send_are_isolated(client, monkeypatch, settings):
    import httpx

    from pricewatch.app import create_app
    from pricewatch.db.models import NotificationDelivery

    page = await client.get("/initialize")
    await client.post(
        "/initialize",
        data={
            "username": "owner",
            "password": "VeryStrongSecret123!",
            "confirm_password": "VeryStrongSecret123!",
            "csrf_token": token(page.text),
        },
    )
    state = client._transport.app.state
    csrf = {"csrf_token": token((await client.get("/settings")).text)}
    calls = []

    def fake_post(url, **args):
        calls.append((url, args["json"]))
        return httpx.Response(200, json={"code": 200})

    monkeypatch.setattr(httpx, "post", fake_post)
    key = "testDeviceKeyExample"
    value = f"https://api.day.app/{key}/Title/Body?sound=abc"
    resp = await client.post("/settings/bark", data={"csrf_token": "bad", "bark_device_key": key})
    assert resp.status_code == 403
    resp = await client.post("/settings/bark", data={**csrf, "bark_device_key": value})
    assert resp.headers["location"] == "/settings?bark=saved#bark"
    factory = state.session_factory
    with factory() as session:
        assert key not in session.get(Setting, "bark_device_key").value_text
    assert key not in (await client.get("/settings")).text
    assert key not in (await client.get("/status")).text
    bad = await client.post("/settings/bark", data={**csrf, "bark_device_key": "invalid"})
    assert bad.headers["location"] == "/settings?bark=invalid#bark"
    webhook = "https://open.feishu.cn/open-apis/bot/v2/hook/0123456789abcdef0123456789abcdef"
    await client.post("/settings", data={**csrf, "feishu_webhook": webhook})
    assert not calls
    assert set(state.check_service.notifiers) == {"feishu", "bark"}
    result = await client.post("/settings/bark/test", data=csrf)
    assert result.headers["location"] == "/settings?bark=sent#bark"
    [(url, payload)] = calls
    assert url == "https://api.day.app/push" and payload["device_key"] == key
    assert "sound" not in payload
    with factory.begin() as session:
        for channel in ("feishu", "bark"):
            session.add(
                NotificationDelivery(
                    event_key=channel, event_type="price_changed", destination_type=channel
                )
            )
    await client.post("/settings/bark", data={**csrf, "bark_device_key": "newDeviceExample"})
    with factory() as session:
        rows = session.scalars(select(NotificationDelivery)).all()
        assert {r.destination_type: r.status for r in rows} == {
            "bark": "cancelled",
            "feishu": "pending",
        }
    route = "/settings/notifications/bark/enabled"
    await client.post(route, data={**csrf, "enabled": "false"})
    assert (await client.post("/settings/bark/test", data=csrf)).status_code == 400
    restarted = create_app(settings)
    assert set(restarted.state.check_service.notifiers) == {"feishu"}
    restarted.state.engine.dispose()
    await client.post(route, data={**csrf, "enabled": "true"})
    await client.post("/settings/notifications/feishu/enabled", data={**csrf, "enabled": "false"})
    restarted = create_app(settings)
    assert set(restarted.state.check_service.notifiers) == {"bark"}
    assert restarted.state.check_service.notifiers["bark"].destination == "newDeviceExample"
    restarted.state.engine.dispose()
    assert len(calls) == 1
