"""Plain-text phone layout. Never use these display labels for product matching."""

import re

from pricewatch.domain.events import DomainEvent
from pricewatch.web.configuration import EXTRA_LABELS, LABELS, configuration_rows

TITLE_PREFIX = "PriceWatch · "


def _product_name(name: str) -> str:
    name = " ".join(name.split())
    return re.sub(r" Gaming Laptop$", " 笔记本", re.sub(r" Gaming Desktop$", " 台式机", name))


def _spec(label: str, raw: str) -> str:
    text = " ".join(raw.split())
    if not text:
        return "未识别"
    value = text.replace("®", "").replace("™", "")
    if label == "处理器":
        value = re.sub(r"^Intel (?=Core )|\bprocessor\b", "", value, flags=re.I)
        return " ".join(value.partition(" (")[0].split()) or text
    if label == "显卡":
        value = re.sub(r"^(?:NVIDIA )?GeForce ", "", value, flags=re.I)
        return re.sub(r"(\d) GB\b", r"\1GB", value)
    if label == "内存":
        ram = re.match(r"(\d+)\s*GB\b.*?\b(DDR\d+)\b", value, re.I)
        if ram:
            speed = re.search(r"(\d{4,5})\s*MT/s", value, re.I)
            return f"{ram[1]}GB {ram[2]}" + (f"-{speed[1]}" if speed else "")
    if label == "存储":
        sizes = re.findall(r"\b(\d+(?:\.\d+)?)\s*([GT]B)\b", value, re.I)
        if len(sizes) == 1 and re.search(r"\bSSD\b", value, re.I):
            parts = ["".join(sizes[0])]
            gen = re.search(r"\bGen\s*(\d+)(?:x\d+)?\b", value, re.I)
            if gen and "PCIe" in value:
                parts.append(f"PCIe {gen[1]}.0")
            elif gen:
                parts.append(gen[0])
            if "NVMe" in value:
                parts.append("NVMe")
            return " ".join([*parts, "SSD"])
    if label == "屏幕":
        display = re.match(r'^(\d+(?:\.\d+)?)",\s*([^,]+),\s*(\d+\s*Hz)\b', value, re.I)
        if display:
            return f"{display[1]} 英寸 {display[2]} {display[3]}"
    if label == "键盘":
        if value.casefold() == "no keyboard selected":
            return "未选配"
        if "CherryMX" in value and "mechanical keyboard" in value:
            return "CherryMX 机械键盘" + (" · 美式" if "English US" in value else "")
    return text


def _row(label: str, text: str) -> str:
    gap = "\u3000" * max(1, 4 - len(label))
    return f"{label}{gap}{text}"


def _change(label: str, old: str, new: str) -> str:
    before, after = _spec(label, old), _spec(label, new)
    if before == after:
        # A detail hidden by the short form may be the only change.
        before, after = old or "未识别", new or "未识别"
    if label == "系统":
        version = re.match(r"Windows \d+ ", before)
        if version and after.startswith(version[0]) and len(after) > len(version[0]):
            after = after.removeprefix(version[0])
    if len(before) + len(after) > 36:
        return f"原　{before}\n新　{after}"
    return f"{before} → {after}"


def bark_message(
    event: DomainEvent, name: str, record: dict[str, object] | None, status: str, lines: list[str]
) -> str:
    """Persist the title on line one so retries can replay the exact alert."""
    changes: list[tuple[str, str, str]] = []
    if event.kind == "configuration_changed":
        for key, old, new in event.configuration_changes:
            group = key.removeprefix("extras.")
            label = LABELS.get(key) or EXTRA_LABELS.get(group, group)
            changes.append((label, old, new))
        for key, label in (("sku", "型号"), ("currency", "币种"), ("name", "商品名")):
            before, after = event.old.get(key), event.new.get(key)
            if before != after:
                changes.append((label, before or "未知", after or "未知"))
        status = "配置变更"
        title_labels = {*LABELS.values(), "键盘", "型号", "币种", "商品名"}
        if len(changes) == 1 and changes[0][0] in title_labels:
            status = changes[0][0] + "变更"
            lines.append(_change(*changes[0]))
        else:
            for label, old, new in changes:
                lines.append(_row(" ".join(label.split()), _change(label, old, new)))
        if not lines:
            lines.append("请在商品详情中核对配置和来源")

    changed = {label for label, _, _ in changes}
    details = [_product_name(name)]
    if event.kind != "check_failed":
        details.extend(
            _row(label, _spec(label, value))
            for label, value in configuration_rows(record)
            if label not in changed
        )
    body = "\n\n".join(section for section in ("\n".join(lines), "\n".join(details)) if section)
    return f"{TITLE_PREFIX}{status}\n{body}"
