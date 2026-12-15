"""Declarative Dell vocabulary and conservative option identity shared by all readers."""

import logging
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError


class Vocabulary(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int
    entry_labels: list[str]
    selected_labels: list[str]
    desktop_categories: list[str]
    title_attributes: list[str]
    title_values: list[str]
    groups: dict[str, list[str]]


@dataclass(frozen=True)
class Rules:
    vocabulary: Vocabulary
    aliases: dict[str, str]
    titles: str
    source: str


def clean(text: str) -> str:
    return " ".join(text.translate(str.maketrans("", "", "™®©")).casefold().split())


def load_rules(path: Path | None = None) -> Rules:
    base = tomllib.loads(Path(__file__).with_name("dell_rules.toml").read_text())
    source = "内置规则"
    if path:
        if path.stat().st_size > 32768:
            raise ValueError("Dell vocabulary too large")
        additions = tomllib.loads(path.read_text())
        if additions.pop("version", None) != 1:
            raise ValueError("Unsupported Dell vocabulary version")
        for key, values in additions.pop("groups", {}).items():
            if key not in base["groups"] or not isinstance(values, list):
                raise ValueError("Invalid group")
            base["groups"][key] += values
        for key, values in additions.items():
            if key not in base or not isinstance(values, list):
                raise ValueError("Invalid rule")
            base[key] += values
        source = "本地扩展"
    rules = Vocabulary.model_validate(base)
    labels = rules.entry_labels + rules.selected_labels
    if len(labels) > 32 or any(not clean(s) or len(s) > 80 for s in labels):
        raise ValueError("Invalid label")
    if (
        len(rules.title_attributes) * len(rules.title_values) > 64
        or len(rules.desktop_categories) > 12
    ):
        raise ValueError("Too many selectors or categories")
    for item in rules.desktop_categories + rules.title_values + rules.title_attributes:
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,63}", item):
            raise ValueError("Invalid rule identifier")
    if any(not a.startswith("data-") for a in rules.title_attributes):
        raise ValueError("Invalid title attribute")
    aliases: dict[str, str] = {}
    for name, synonyms in rules.groups.items():
        for alias in [name, *synonyms]:
            key = clean(alias)
            if not key or aliases.setdefault(key, name) != name:
                raise ValueError("Conflicting group names")
    titles = ", ".join(
        f'[{attr}="{name}"]' for attr in rules.title_attributes for name in rules.title_values
    )
    return Rules(rules, aliases, titles, source)


def _startup_rules() -> Rules:
    path = Path(os.getenv("PRICEWATCH_DATA_DIR", "/data")) / "dell-rules.toml"
    try:
        if path.is_file():
            return load_rules(path)
    except (OSError, ValueError, TypeError, AttributeError, ValidationError):
        logging.getLogger(__name__).warning("Dell rule extension invalid; using bundled rules")
        base = load_rules()
        return Rules(base.vocabulary, base.aliases, base.titles, "扩展无效, 已回退内置规则")
    return load_rules()


RULES = _startup_rules()
CORE_GROUPS = ("Processor", "Graphics Card", "Memory", "Storage")


def group_name(name: str) -> str:
    return RULES.aliases.get(clean(name), name.strip())


# Only reorder an entire, unambiguous GPU description. Unknown qualifiers,
# laptop/desktop variants, power limits, Ti/Super and memory type stay significant.
_GPU = re.compile(
    r"(?:(?P<before>\d+gbgddr\d+x?)?)rtx(?P<chip>\d{4}(?:ti)?(?:super)?)"
    r"(?P<after>\d+gbgddr\d+x?)?"
)


def spec_key(group: str, value: str) -> str:
    text = clean(value)
    # Keep decimal points, plus signs and the order of compound drive descriptions.
    text = re.sub(r"(?<!\d)\.|\.(?!\d)|[\s,():;\u2013\u2014-]+", "", text)
    if group == "Graphics Card":
        short = text.replace("nvidia", "").replace("geforce", "")
        gpu = _GPU.fullmatch(short)
        if gpu and not (gpu["before"] and gpu["after"]):
            return "rtx" + gpu["chip"] + (gpu["before"] or gpu["after"] or "")
    if group == "Processor" and "core" in text:
        text = text.removeprefix("intel").replace("processor", "")
    return text


def same_choice(group: str, expected: str, actual: str | None) -> bool:
    return bool(actual and spec_key(group, expected) == spec_key(group, actual))


def resolve_choice(group: str, saved: str, options: list[str]) -> str:
    matches = [label for label in options if same_choice(group, saved, label)]
    if len(matches) != 1:
        reason = "未找到原配置" if not matches else "多个选项符合原配置"
        raise ValueError(f"戴尔配置已不存在或不唯一: {group} / {saved} ({reason})")
    return matches[0]
