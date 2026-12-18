"""Live Dell SOCKS5 routing and a bounded, read-only reachability check."""

import asyncio
import ipaddress
import ssl
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from datetime import UTC, datetime

from httpx import URL
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy.orm import Session, sessionmaker

from pricewatch.config import Settings
from pricewatch.db.models import Setting
from pricewatch.fetching.browser import AcquisitionPipeline, BrowserFetcher, NetworkFailure
from pricewatch.fetching.http import AcquisitionError, HttpFetcher
from pricewatch.fetching.safety import UnsafeUrlError, public_addresses
from pricewatch.fetching.socks_proxy import SafeSocksProxy
from pricewatch.fetching.types import AcquiredPage

NETWORK_KEY = "dell_network"
DELL = URL("https://www.dell.com/en-us/")


class Endpoint(BaseModel):
    model_config = ConfigDict(frozen=True)
    name: str = Field(default="", max_length=50)
    host: str
    port: int = Field(ge=1, le=65535)

    @field_validator("host")
    @classmethod
    def valid_host(cls, value: str) -> str:
        ip = ipaddress.ip_address(value.strip())
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        if (
            ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_unspecified
            or ip.is_reserved
            or "%" in str(ip)
        ):
            raise ValueError("请填写有效的软路由 IP")
        return str(ip)

    @property
    def address(self) -> tuple[str, int]:
        return self.host, self.port

    @property
    def display(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.name} · {host}:{self.port}" if self.name else f"{host}:{self.port}"


class ProxyPlan(BaseModel):
    model_config = ConfigDict(frozen=True)
    primary: Endpoint | None = None
    backup: Endpoint | None = None
    automatic: bool = False

    @model_validator(mode="after")
    def distinct(self) -> "ProxyPlan":
        if self.backup is not None:
            if self.primary is None:
                raise ValueError("请先填写主用代理")
            if self.primary.address == self.backup.address:
                raise ValueError("主用与备用地址不能相同")
        elif self.automatic:
            raise ValueError("请先填写备用代理")
        return self


def default_plan(settings: Settings) -> ProxyPlan:
    primary = (
        Endpoint(
            name=settings.dell_socks_proxy_name,
            host=str(settings.dell_socks_proxy_host),
            port=settings.dell_socks_proxy_port,
        )
        if settings.dell_socks_proxy_host is not None and settings.dell_socks_proxy_port is not None
        else None
    )
    backup = (
        Endpoint(
            name=settings.dell_socks_backup_name,
            host=str(settings.dell_socks_backup_host),
            port=settings.dell_socks_backup_port,
        )
        if settings.dell_socks_backup_host is not None
        and settings.dell_socks_backup_port is not None
        else None
    )
    return ProxyPlan(primary=primary, backup=backup, automatic=backup is not None)


@dataclass(frozen=True)
class RouteState:
    route: str
    result: str
    when: datetime
    failed_over: bool


@dataclass(frozen=True)
class Reachability:
    ok: bool
    message: str
    elapsed_ms: int

    def response(self) -> dict[str, object]:
        return asdict(self)


async def probe(endpoint: Endpoint) -> Reachability:
    """Use the same validated public IP and SOCKS negotiation as the browser."""
    start = time.monotonic()
    writer = None
    ok = False
    try:
        async with asyncio.timeout(10):
            address = (await asyncio.to_thread(public_addresses, DELL))[0]
            proxy = SafeSocksProxy(upstream_socks=endpoint.address)
            reader, writer = await proxy.open_target(address, 443)
            await writer.start_tls(ssl.create_default_context(), server_hostname=DELL.host)
            writer.write(
                b"GET /en-us/ HTTP/1.1\r\nHost: www.dell.com\r\n"
                b"Accept: text/html\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            line = (await reader.readline()).split()
            if len(line) < 2 or not line[0].startswith(b"HTTP/"):
                raise ValueError
            status = int(line[1])
            ok = 200 <= status < 400
            message = ("可达" if ok else "网站响应") + f" · HTTP {status}"
    except TimeoutError:
        message = "连接超时"
    except UnsafeUrlError:
        message = "戴尔域名解析异常"
    except ssl.SSLError:
        message = "TLS 校验失败"
    except (OSError, ValueError, asyncio.IncompleteReadError):
        message = "连接失败 请检查地址和端口"
    finally:
        if writer is not None:
            writer.close()
    return Reachability(ok, message, round((time.monotonic() - start) * 1000))


class RoutedBrowser(BrowserFetcher):
    """Retry an entire Dell page once on a fresh browser, never individual assets."""

    def __init__(self, network: "DellNetwork", *, direct: bool = False) -> None:
        self.network = network
        self.primary = None if direct else network.plan.primary
        self.secondary = network.plan.backup if self.primary and network.plan.automatic else None
        super().__init__(upstream_socks=self.primary.address if self.primary else None)

    async def fetch(
        self,
        url: URL,
        browser_factory: Callable[[], object] | None = None,
        dell_selection: dict[str, str] | None = None,
        dell_catalog: bool = False,
    ) -> AcquiredPage:
        if url.host not in {"www.dell.com", "dell.com"} or not url.path.startswith("/en-us/shop/"):
            return await super().fetch(url, browser_factory, dell_selection, dell_catalog)
        routes = (self.primary, self.secondary) if self.secondary else (self.primary,)
        for index, endpoint in enumerate(routes):
            label = endpoint.display if endpoint else "直连"
            self.network.record(label, "连接中", backup=bool(index))
            fetcher = BrowserFetcher(upstream_socks=endpoint.address if endpoint else None)
            try:
                page = await fetcher.fetch(url, browser_factory, dell_selection, dell_catalog)
            except NetworkFailure as error:
                self.network.record(label, "连接失败", backup=bool(index))
                if index == 0 and self.secondary:
                    continue
                if index:
                    raise NetworkFailure("主用和备用代理均连接失败 请检查网络") from error
                raise
            except AcquisitionError as error:
                reason = f"HTTP {error.status_code}" if error.status_code else "页面处理失败"
                self.network.record(label, reason, backup=bool(index))
                raise
            except Exception:
                self.network.record(label, "请求失败", backup=bool(index))
                raise
            self.network.record(label, "页面已获取", backup=bool(index))
            return page
        raise AssertionError("Missing primary route")


class DellNetwork:
    def __init__(self, settings: Settings, plan: ProxyPlan | None = None) -> None:
        self.plan = plan or default_plan(settings)
        self.enabled = self.plan.primary is not None
        self.last: RouteState | None = None
        self.pipeline = AcquisitionPipeline(
            HttpFetcher(),
            RoutedBrowser(self, direct=not self.enabled),
            direct_browser=RoutedBrowser(self, direct=True)
            if self.enabled and settings.dell_direct_fallback
            else None,
        )

    def record(self, route: str, result: str, *, backup: bool) -> None:
        self.last = RouteState(route, result, datetime.now(UTC), backup)

    @classmethod
    def load(cls, settings: Settings, factory: sessionmaker[Session]) -> "DellNetwork":
        with factory() as session:
            row = session.get(Setting, NETWORK_KEY)
            return cls(settings, ProxyPlan.model_validate(row.value_json) if row else None)
