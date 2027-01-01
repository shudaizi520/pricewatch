"""Deduplicated delivery to Feishu/Lark and Bark."""

import base64
import hashlib
import hmac
import re
import time
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from pydantic import SecretStr
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from pricewatch.db.models import NotificationDelivery, Product, Setting
from pricewatch.domain.events import DomainEvent
from pricewatch.domain.products import ProductConfiguration
from pricewatch.services.crypto import SecretBox
from pricewatch.web.configuration import EXTRA_LABELS, LABELS, configuration_rows

Channel = Literal["feishu", "bark"]
DESTINATIONS: dict[Channel, str] = {"feishu": "feishu_webhook", "bark": "bark_device_key"}

_TOKEN = re.compile(r"[A-Za-z0-9_-]{20,128}\Z")
_FEISHU_HOSTS = {"open.feishu.cn", "open.larksuite.com"}


def normalize_feishu_destination(webhook: str) -> str:
    """Accept only an official webhook origin or the compact Feishu token form."""
    parsed = urlsplit(webhook)
    if parsed.scheme == "feishu" and parsed.netloc and not parsed.path and not parsed.query:
        token = parsed.netloc
    elif (
        parsed.scheme == "https"
        and parsed.hostname in _FEISHU_HOSTS
        and parsed.port is None
        and parsed.username is None
        and parsed.password is None
        and parsed.query == ""
        and parsed.fragment == ""
        and parsed.path.startswith("/open-apis/bot/v2/hook/")
    ):
        token = parsed.path.removeprefix("/open-apis/bot/v2/hook/")
    else:
        raise ValueError("请输入有效的飞书机器人 Webhook")
    if not _TOKEN.fullmatch(token):
        raise ValueError("飞书机器人 Webhook 格式不正确")
    return f"feishu://{token}"


class NotificationTransport(Protocol):
    def send(self, destination: str, title: str, body: str) -> bool: ...


def normalize_bark_key(value: str) -> str:
    """Extract only the key. Never follow a pasted URL or copy its options."""
    key = value.strip()
    if key.lower().startswith("https://"):
        url = urlsplit(key)
        if url.netloc.lower() != "api.day.app":
            raise ValueError("仅支持 Bark 官方服务")
        key = url.path.removeprefix("/").partition("/")[0]
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key):
        raise ValueError("Bark 设备密钥格式不正确")
    return key


class BarkTransport:
    def send(self, destination: str, title: str, body: str) -> bool:
        try:
            response = httpx.post(
                "https://api.day.app/push",
                json={
                    "device_key": normalize_bark_key(destination),
                    "title": title,
                    "body": body.encode()[:2400].decode(errors="ignore"),
                    "group": "PriceWatch",
                },
                timeout=10,
                follow_redirects=False,
            )
            data = response.json()
            return (
                response.status_code == 200 and isinstance(data, dict) and data.get("code") == 200
            )
        except (httpx.HTTPError, ValueError, TypeError):
            return False


class FeishuTransport:
    """Send directly to the official Feishu/Lark robot endpoint."""

    def __init__(self, webhook: str) -> None:
        token_url = normalize_feishu_destination(webhook)
        token = token_url.removeprefix("feishu://")
        self.destination = token_url
        self.webhook = (
            webhook
            if urlsplit(webhook).scheme.lower() == "https"
            else f"https://open.feishu.cn/open-apis/bot/v2/hook/{token}"
        )

    def payload(self, title: str, body: str) -> dict[str, object]:
        return {"msg_type": "text", "content": {"text": f"{title}\n{body}"}}

    def send(self, destination: str, title: str, body: str) -> bool:
        normalized = normalize_feishu_destination(destination)
        if urlsplit(destination).scheme.lower() == "https":
            endpoint = destination
        elif normalized == self.destination:
            endpoint = self.webhook
        else:
            token = normalized.removeprefix("feishu://")
            endpoint = f"https://open.feishu.cn/open-apis/bot/v2/hook/{token}"
        try:
            response = httpx.post(
                endpoint,
                json=self.payload(title, body),
                timeout=10,
                follow_redirects=False,
            )
            return response.status_code == 200 and response.json().get("code") == 0
        except (httpx.HTTPError, ValueError, TypeError):
            return False


class FeishuSignedTransport(FeishuTransport):
    """Use the official robot signing fields when signature verification is enabled."""

    def __init__(self, webhook: str, secret: SecretStr) -> None:
        super().__init__(webhook)
        self.secret = secret

    def payload(self, title: str, body: str) -> dict[str, object]:
        timestamp = str(int(time.time()))
        key = f"{timestamp}\n{self.secret.get_secret_value()}".encode()
        signature = base64.b64encode(hmac.new(key, b"", hashlib.sha256).digest()).decode()
        return {
            "timestamp": timestamp,
            "sign": signature,
            "msg_type": "text",
            "content": {"text": f"{title}\n{body}"},
        }


@dataclass(frozen=True)
class DeliveryResult:
    sent: bool
    status: str


def _message_configuration(record: dict[str, object] | None) -> list[str]:
    if not record:
        return ["配置待确认"]
    config = ProductConfiguration.from_record(record)
    parts = [
        f"{label}: {value}"
        for label, value in (
            ("处理器", config.cpu),
            ("显卡", config.gpu),
            ("内存", config.memory),
            ("存储", config.storage),
            ("屏幕", config.display),
            ("系统", config.os),
        )
        if value
    ]
    keyboard = config.extras.get("Keyboard")
    if keyboard:
        parts.append(f"键盘: {keyboard}")
    if parts:
        return parts
    if config.extras:
        return ["配置待确认"]
    summary = record.get("summary")
    return [f"配置: {summary}"] if isinstance(summary, str) and summary.strip() else ["配置待确认"]


def _bark_row(label: str, value: str) -> str:
    # Pad short Chinese labels to the width of 处理器 in Bark's plain-text view.
    gap = "\u3000" * max(1, 4 - len(label))
    return f"{label}{gap}{' '.join(value.split())}"


def _bark_message(
    event: DomainEvent, product: Product, name: str, status: str, lines: list[str], time: str
) -> str:
    rows = configuration_rows(product.configuration)
    changed = set()
    if event.kind == "configuration_changed":
        for key, old, new in event.configuration_changes:
            group = key.removeprefix("extras.")
            label = LABELS.get(key) or EXTRA_LABELS.get(group, group)
            changed.add(label)
            lines.append(_bark_row(label, f"{old or '未识别'} → {new or '未识别'}"))
        for key, label in (("sku", "型号"), ("currency", "币种"), ("name", "商品名")):
            before, after = event.old.get(key), event.new.get(key)
            if before != after:
                lines.append(_bark_row(label, f"{before or '未知'} → {after or '未知'}"))
        if not lines:
            lines.append("请在商品详情中核对配置和来源")

    sections = [name, "\n".join([status, *lines])]
    remaining = [_bark_row(k, v) for k, v in rows if k not in changed]
    if remaining:
        sections.append("\n".join(remaining))
    sections.append(_bark_row("北京时间", time))
    return "\n\n".join(sections)


def format_message(event: DomainEvent, product: Product, channel: Channel = "feishu") -> str:
    name = product.name or "监控商品"
    if event.kind == "check_failed":
        category = event.new.get("category") or "未知错误"
        detail = event.new.get("detail")
        reason = f"{category}" + (f" · {detail}" if detail else "")
        return f"{name} · 检查重试失败\n失败原因: {reason}"
    time = event.observed_at.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M")
    labels = {
        "initial_observation": "首次价格",
        "price_changed": "价格变化",
        "offer_changed": "优惠变化",
        "stock_changed": "库存变化",
        "configuration_changed": "配置变化 请确认",
        "check_recovered": "检查已恢复",
    }
    status = labels.get(event.kind, event.kind)
    lines: list[str] = []
    previous = event.old.get("price_minor")
    current = event.new.get("price_minor")
    currency = event.new.get("currency") or "USD"
    price_prefix = "$" if currency == "USD" else f"{currency} "
    if isinstance(current, int):
        price = f"{price_prefix}{current / 100:,.2f}"
        if isinstance(previous, int):
            delta = current - previous
            lines.append(
                f"价格: {price_prefix}{previous / 100:,.2f} → {price}"
                f" ({delta / 100:+,.2f} {currency})"
            )
        else:
            lines.append(f"价格: {price}")
        if (
            event.kind in ("initial_observation", "price_changed")
            and product.notify_mode == "target_or_change"
            and product.target_price_minor is not None
            and current <= product.target_price_minor
            and (not isinstance(previous, int) or previous > product.target_price_minor)
        ):
            lines.append("目标价已达到")
    stock = event.new.get("availability")
    if stock:
        old_stock = event.old.get("availability")
        lines.append(f"库存: {old_stock} → {stock}" if old_stock else f"库存: {stock}")
    if event.kind == "offer_changed":
        for key, label in (("coupon", "优惠码"), ("discount", "优惠")):
            old_value, new_value = event.old.get(key), event.new.get(key)
            if old_value != new_value:
                lines.append(f"{label}: {old_value or '无'} → {new_value or '无'}")
    if channel == "bark":
        return _bark_message(event, product, name, status, lines, time)
    heading = f"{name} · {status}"
    config = _message_configuration(product.configuration)
    if event.kind == "configuration_changed":
        old_description = event.old.get("summary") or event.old.get("name") or event.old.get("sku")
        new_description = event.new.get("summary") or event.new.get("name") or event.new.get("sku")
        if old_description or new_description:
            lines.append(f"原配置: {old_description or '未知'}")
            lines.append(f"新配置: {new_description or '未知'}")
    lines.append(f"北京时间: {time}")
    lines.append(f"商品链接: {product.canonical_url or product.requested_url}")
    return "\n".join([heading, "", *config, "", *lines])


def delivery_key(event: DomainEvent, channel: Channel) -> str:
    # Preserve existing Feishu delivery IDs across upgrades.
    key = event.key()
    return key if channel == "feishu" else hashlib.sha256(f"{channel}:{key}".encode()).hexdigest()


def queued_delivery(event: DomainEvent, product: Product, channel: Channel) -> NotificationDelivery:
    return NotificationDelivery(
        product_id=product.id,
        event_key=delivery_key(event, channel),
        event_type=event.kind,
        destination_type=channel,
        status="pending",
        attempts=0,
        message_text=format_message(event, product, channel),
    )


class NotificationService:
    def __init__(
        self,
        factory: sessionmaker[Session],
        webhook: SecretStr,
        transport: NotificationTransport | None = None,
        signing_secret: SecretStr | None = None,
        *,
        channel: Channel = "feishu",
    ) -> None:
        self.factory = factory
        self.channel = channel
        self.transport: NotificationTransport
        raw = webhook.get_secret_value()
        if channel == "bark":
            self.destination = normalize_bark_key(raw)
            self.transport = transport or BarkTransport()
        else:
            self.destination = normalize_feishu_destination(raw)
            self.transport = transport or (
                FeishuSignedTransport(raw, signing_secret)
                if signing_secret is not None
                else FeishuTransport(raw)
            )

    def test_feishu(self, webhook: SecretStr | None = None) -> DeliveryResult:
        target = webhook.get_secret_value() if webhook else self.destination
        normalize_feishu_destination(target)
        return self._send(target, "PriceWatch 测试", "飞书通知已连接。")

    def test_bark(self) -> DeliveryResult:
        return self._send(
            normalize_bark_key(self.destination), "PriceWatch 测试", "Bark 通知已连接。"
        )

    def _send(self, destination: str, title: str, message: str) -> DeliveryResult:
        try:
            sent = self.transport.send(destination, title, message)
        except Exception:
            sent = False
        return DeliveryResult(sent, "sent" if sent else "failed")

    def deliver(self, event: DomainEvent) -> DeliveryResult:
        key = delivery_key(event, self.channel)
        with self.factory.begin() as session:
            row = session.scalar(
                select(NotificationDelivery).where(NotificationDelivery.event_key == key)
            )
            if row is None:
                product = session.get(Product, event.product_id)
                if product is None or not product.notifications_enabled:
                    return DeliveryResult(False, "disabled")
                row = queued_delivery(event, product, self.channel)
                session.add(row)
                session.flush()
            identifier = row.id
        return self._attempt(identifier)

    def _attempt(self, identifier: int) -> DeliveryResult:
        with self.factory.begin() as session:
            row = session.get(NotificationDelivery, identifier)
            if row is None or row.destination_type != self.channel or not row.product_id:
                return DeliveryResult(False, "disabled")
            if row.status not in ("pending", "failed") or row.attempts >= 3 or not row.message_text:
                return DeliveryResult(False, row.status)
            product = session.get(Product, row.product_id)
            if product is None or not product.notifications_enabled:
                row.status = "cancelled"
                return DeliveryResult(False, "disabled")
            row.attempts += 1
            row.status = "pending"
            message = row.message_text
        result = self._send(self.destination, "PriceWatch", message)
        with self.factory.begin() as session:
            row = session.get(NotificationDelivery, identifier)
            if row is not None and row.status == "pending":
                row.status = result.status
                label = "Bark" if self.channel == "bark" else "飞书"
                row.last_error = None if result.sent else f"通知发送失败 请检查{label}配置或网络"
        return result

    def retry_failed(self) -> int:
        """Retry only this destination's messages without creating new events."""
        with self.factory() as session:
            identifiers = session.scalars(
                select(NotificationDelivery.id).where(
                    NotificationDelivery.destination_type == self.channel,
                    NotificationDelivery.status.in_(("failed", "pending")),
                    NotificationDelivery.attempts < 3,
                )
            ).all()
        return sum(self._attempt(identifier).sent for identifier in identifiers)


def load_notifiers(
    factory: sessionmaker[Session], secret: SecretStr
) -> dict[Channel, NotificationService]:
    result: dict[Channel, NotificationService] = {}
    box = SecretBox(secret.get_secret_value())
    with factory() as session:
        for channel, key in DESTINATIONS.items():
            row = session.get(Setting, key)
            if not row or not row.value_text or not (row.value_json or {}).get("enabled", True):
                continue
            signing = None
            if channel == "feishu":
                saved = session.get(Setting, "feishu_signing_secret")
                if saved and saved.value_text:
                    signing = SecretStr(box.decrypt(saved.value_text))
            result[channel] = NotificationService(
                factory,
                SecretStr(box.decrypt(row.value_text)),
                signing_secret=signing,
                channel=channel,
            )
    return result
