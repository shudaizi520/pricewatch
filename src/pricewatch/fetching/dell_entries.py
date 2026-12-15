"""Bounded Dell entry recovery, retaining the US store, model and offer."""

import re
from collections.abc import Awaitable, Callable

from bs4 import BeautifulSoup
from httpx import URL, InvalidURL

from pricewatch.domain.dell_specs import RULES
from pricewatch.fetching.http import AcquisitionError

Entry = tuple[str, URL]
_PATH = re.compile(r"/en-us/shop/(?:([a-z0-9-]+)/)?spd/([a-z0-9-]+)(?:/([a-z0-9_-]+))?/?", re.I)
_LAPTOPS = ("laptop-computers", "dell-laptops")
_DESKTOPS = tuple(RULES.vocabulary.desktop_categories)


class DellConfiguratorUnavailable(AcquisitionError):
    def __init__(self, message: str, *, links: list[URL] | None = None):
        super().__init__(message)
        self.links = links or []


def _parts(url: URL) -> re.Match[str] | None:
    if (
        url.scheme != "https"
        or url.host not in {"www.dell.com", "dell.com"}
        or url.port not in {None, 443}
        or url.userinfo
        or url.query
        or url.fragment.casefold() not in {"", "customization", "customize", "custom"}
        or b"%" in url.raw_path
    ):
        return None
    return _PATH.fullmatch(url.path)


def offer_id(url: URL) -> str | None:
    match = _parts(url.copy_with(query=None, fragment=None))
    return match[3].lower() if match and match[3] else None


def validate_model(target: URL, final: URL) -> None:
    original = _parts(target.copy_with(query=None, fragment=None))
    current = _parts(final.copy_with(query=None, fragment=None))
    if original and (not current or original[2].casefold() != current[2].casefold()):
        raise AcquisitionError("戴尔跳转后的商品型号不符, 未采用报价")


def linked_entries(target: URL, html: str) -> list[URL]:
    """Allow a renamed category advertised by Dell, never a different offer."""
    origin = _parts(target)
    if not origin:
        return []
    found: list[URL] = []
    for node in BeautifulSoup(html, "lxml").select("link[rel=canonical][href], a[href]"):
        try:
            url = target.join(str(node["href"]))
        except (InvalidURL, ValueError):
            continue
        match = _parts(url)
        if match and url.host == target.host and match.groups()[1:] == origin.groups()[1:]:
            url = url.copy_with(fragment=None)
            if url != target.copy_with(fragment=None) and url not in found:
                found.append(url)
                if len(found) == 2:
                    break
    return found


def add_links(entries: list[Entry], index: int, error: AcquisitionError) -> None:
    if isinstance(error, DellConfiguratorUnavailable):
        for url in reversed(error.links):
            if all(url != other for _, other in entries):
                entries.insert(index + 1, ("官网同型号入口", url))
        del entries[4:]


def dell_check_entries(
    original: URL,
    canonical: URL,
    sku: str | None,
    preferred: str | None = None,
) -> list[Entry]:
    first, saved = _parts(original), _parts(canonical)
    if first and saved:
        original, canonical = (u.copy_with(fragment=None) for u in (original, canonical))
    same_store = (
        original.scheme == canonical.scheme == "https"
        and original.host == canonical.host
        and canonical.host in {"www.dell.com", "dell.com"}
        and original.port == canonical.port
        and not original.userinfo
        and not canonical.userinfo
        and original.path.startswith("/en-us/shop/")
        and canonical.path.startswith("/en-us/shop/")
    )
    entries: list[Entry] = [("直达入口", canonical)]
    if not same_store or not sku:
        return entries
    if (
        first
        and saved
        and (
            first[2] != saved[2]
            or (first[3] or sku).lower() != sku.lower()
            or (saved[3] or sku).lower() != sku.lower()
        )
    ):
        return entries
    if original != canonical:
        entries.insert(0, ("原始入口", original))
    if first and saved and re.fullmatch(r"[A-Za-z0-9_-]+", sku):
        model = saved[2]

        def family(category: str) -> URL:
            return canonical.copy_with(path=f"/en-us/shop/{category}/spd/{model}")

        def direct(category: str) -> URL:
            return canonical.copy_with(path=f"/en-us/shop/{category}/spd/{model}/{sku}")

        if saved[1] == "dell-laptops" and first[1] == "laptop-computers":
            entries = [
                ("已验证分类入口", family(saved[1])),
                ("直达入口", canonical),
                ("原始入口", original),
                ("原分类直达入口", direct(first[1])),
            ]
        elif first[1] == saved[1] and saved[1] in _LAPTOPS:
            alt = _LAPTOPS[1 - _LAPTOPS.index(saved[1])]
            label = "官方分类" if alt == "dell-laptops" else "原分类"
            entries += [(label + "入口", family(alt)), (label + "直达入口", direct(alt))]
        elif first[1] in _DESKTOPS or saved[1] in _DESKTOPS:
            entries += [("同型号直达入口", direct(k)) for k in _DESKTOPS if k != saved[1]]
            entries.append(
                ("同型号配置入口", family(first[1] if first[1] in _DESKTOPS else saved[1]))
            )
    unique: list[Entry] = []
    for entry in entries:
        if all(entry[1] != prior[1] for prior in unique):
            unique.append(entry)
    return sorted(unique[:4], key=lambda item: str(item[1]) != preferred)


async def recover_entry[T](target: URL, fetch: Callable[[URL], Awaitable[T]]) -> tuple[URL, T]:
    """Resolve a new or unconfigured product. Only retry vanished pages and controls."""
    parts = _parts(target)
    entries = [("原始入口", target)]
    if parts:
        if parts[3]:
            entries = dell_check_entries(target, target, parts[3])
        else:
            for categories in (_LAPTOPS, _DESKTOPS):
                if parts[1] in categories:
                    entries += [
                        (
                            "同型号入口",
                            target.copy_with(path=f"/en-us/shop/{k}/spd/{parts[2]}", fragment=None),
                        )
                        for k in categories
                        if k != parts[1]
                    ]
    entries = entries[:4]
    for index, (_, url) in enumerate(entries):
        try:
            return url, await fetch(url)
        except AcquisitionError as error:
            if error.status_code not in {404, 410} and not isinstance(
                error, DellConfiguratorUnavailable
            ):
                raise
            add_links(entries, index, error)
            if index + 1 >= min(4, len(entries)):
                raise
    raise AcquisitionError("戴尔入口不可用")
