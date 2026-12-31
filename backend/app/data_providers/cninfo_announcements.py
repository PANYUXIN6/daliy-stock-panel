"""巨潮单股近期公告：官方证券映射、披露日期与 PDF 原文。"""
from __future__ import annotations

import html
import re
from datetime import date, datetime, time
from urllib.parse import unquote, urlsplit

import httpx

from app.market_time import CN_TZ

_ORG_URL = "https://www.cninfo.com.cn/new/data/szse_stock.json"
_QUERY_URL = "https://www.cninfo.com.cn/new/hisAnnouncement/query"
_HEADERS = {"Referer": "https://www.cninfo.com.cn/", "User-Agent": "Mozilla/5.0"}
_SYMBOL = re.compile(r"(?:(?:60|68)[0-9]{4}\.SH|(?:00|30)[0-9]{4}\.SZ|(?:43|83|87|92)[0-9]{4}\.BJ)")


class AnnouncementSourceError(RuntimeError):
    pass


class AnnouncementTimeoutError(AnnouncementSourceError, TimeoutError):
    pass


_DEFAULT_TIMEOUT_S = 8.0


def _effective_timeout(timeout: float | None) -> float:
    if timeout is None:
        return _DEFAULT_TIMEOUT_S
    val = float(timeout)
    if val <= 0:
        raise AnnouncementTimeoutError("巨潮公告请求预算已耗尽")
    return min(_DEFAULT_TIMEOUT_S, val)


def validate_symbol(symbol: str) -> str:
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError("请提供沪深京 A 股股票代码，例如 600519.SH")
    return symbol


def fetch_org_map(*, timeout: float | None = None) -> dict[str, str]:
    eff_timeout = _effective_timeout(timeout)
    try:
        response = httpx.get(_ORG_URL, headers=_HEADERS, timeout=eff_timeout)
        response.raise_for_status()
        rows = response.json()["stockList"]
        orgs = {row["code"]: row["orgId"] for row in rows if row["code"] and row["orgId"]}
        if not orgs:
            raise ValueError("空证券映射")
        return orgs
    except httpx.TimeoutException as exc:
        raise AnnouncementTimeoutError("巨潮证券映射获取超时，请稍后重试") from exc
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        raise AnnouncementSourceError("巨潮证券映射获取失败，请稍后重试") from exc


def _pdf_url(path) -> str | None:
    if not isinstance(path, str) or not path:
        return None
    decoded = unquote(path)
    if (decoded.lower().startswith(("/", "http")) or ".." in decoded or "\\" in decoded
            or not decoded.lower().endswith(".pdf") or any(ord(c) < 32 for c in decoded)):
        return None
    parts = urlsplit(decoded)
    if parts.scheme or parts.netloc or parts.query or parts.fragment:
        return None
    return f"https://static.cninfo.com.cn/{path}"


def fetch_items(
    symbol: str,
    org_id: str,
    start: date,
    end: date,
    *,
    timeout: float | None = None,
) -> list[dict]:
    eff_timeout = _effective_timeout(timeout)
    code, market = symbol.split(".")
    form = {
        "column": "bj" if market == "BJ" else "szse", "plate": market.lower(),
        "stock": f"{code},{org_id}", "tabName": "fulltext", "searchkey": "", "category": "",
        "pageNum": "1", "pageSize": "30", "seDate": f"{start}~{end}",
    }
    try:
        response = httpx.post(_QUERY_URL, data=form, headers=_HEADERS, timeout=eff_timeout)
        response.raise_for_status()
        payload = response.json()
        rows = payload["announcements"]
        if rows is None and payload.get("totalAnnouncement") == 0:
            return []
        if not isinstance(rows, list) or (not rows and payload.get("totalAnnouncement") != 0):
            raise ValueError("公告列表无效")
        items = []
        for row in sorted(rows, key=lambda r: (r["announcementTime"], str(r["announcementId"])), reverse=True):
            published = datetime.fromtimestamp(row["announcementTime"] / 1000, CN_TZ)
            if row["secCode"] != code or not start <= published.date() <= end:
                raise ValueError("返回的证券或披露日与请求不符")
            title = html.unescape(re.sub(r"<[^>]+>", "", row["announcementTitle"])).strip()
            if not title or not row["announcementId"]:
                raise ValueError("缺少公告标识或标题")
            items.append({
                "id": str(row["announcementId"]), "title": title, "published_date": published.date().isoformat(),
                "published_at": published.strftime("%Y-%m-%d %H:%M") if published.time() != time.min else None,
                "pdf_url": _pdf_url(row.get("adjunctUrl")),
            })
        return items
    except httpx.TimeoutException as exc:
        raise AnnouncementTimeoutError("巨潮公告拉取超时，请稍后重试") from exc
    except (httpx.HTTPError, KeyError, ValueError, TypeError, OverflowError, OSError) as exc:
        raise AnnouncementSourceError("巨潮公告拉取失败，请稍后重试") from exc
