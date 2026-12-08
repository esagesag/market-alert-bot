"""Free RSS market news aggregator (FXStreet primary + asset feeds) with local caching."""

from __future__ import annotations

import json
import os
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Sequence

import httpx

from market_bot.config import NewsFeedConfig

_ASSET_KEYWORDS: dict[str, tuple[str, ...]] = {
    "GOLD": ("gold", "xau", "bullion", "precious", "fed", "powell", "cpi", "inflation", "treasury", "dollar", "usd"),
    "OIL_CRUDE": ("oil", "wti", "crude", "opec", "brent", "energy", "barrel", "iran", "middle east"),
    "US100": ("nasdaq", "tech", "s&p", "wall street", "stocks", "equity", "fed", "powell", "cpi", "nvidia", "apple", "ai"),
    "BTCUSD": ("bitcoin", "btc", "crypto", "etf", "sec", "digital asset", "blockchain"),
}


@dataclass(frozen=True)
class NewsItem:
    """Normalized market news headline parsed from RSS/Atom."""

    title: str
    source: str
    link: str
    published_utc: datetime | None
    matched_epics: tuple[str, ...]


def _parse_pubdate(raw: str | None) -> datetime | None:
    if not raw:
        return None
    text = raw.strip()
    if not text:
        return None
    try:
        dt = parsedate_to_datetime(text)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        pass
    try:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    except Exception:
        return None


def _match_epics(title: str, default_epics: Sequence[str]) -> tuple[str, ...]:
    allowed = tuple(e.strip().upper() for e in default_epics if e.strip())
    if len(allowed) == 1:
        return allowed
    lowered = title.lower()
    matched = [
        epic
        for epic in allowed
        if any(kw in lowered for kw in _ASSET_KEYWORDS.get(epic, ()))
    ]
    return tuple(matched) if matched else ()


def parse_rss_xml(
    xml_bytes: bytes,
    source_name: str,
    default_epics: Sequence[str],
    max_items: int = 20,
) -> list[NewsItem]:
    """Parse RSS 2.0 or Atom XML bytes into normalized NewsItem objects."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return []

    items: list[NewsItem] = []

    # RSS 2.0 <item>
    rss_nodes = root.findall(".//item")
    for node in rss_nodes[:max_items]:
        title = (node.findtext("title") or "").strip()
        title = re.sub(r"\s+", " ", title)
        if not title:
            continue
        link = (node.findtext("link") or "").strip()
        pub_dt = _parse_pubdate(node.findtext("pubDate"))
        epics = _match_epics(title, default_epics)
        items.append(
            NewsItem(
                title=title,
                source=source_name,
                link=link,
                published_utc=pub_dt,
                matched_epics=epics,
            )
        )

    # Atom <entry> fallback
    if not items:
        atom_ns = "{http://www.w3.org/2005/Atom}"
        for entry in root.findall(f".//{atom_ns}entry")[:max_items]:
            title = (entry.findtext(f"{atom_ns}title") or "").strip()
            title = re.sub(r"\s+", " ", title)
            if not title:
                continue
            link_el = entry.find(f"{atom_ns}link")
            link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            pub_dt = _parse_pubdate(
                entry.findtext(f"{atom_ns}updated") or entry.findtext(f"{atom_ns}published")
            )
            epics = _match_epics(title, default_epics)
            items.append(
                NewsItem(
                    title=title,
                    source=source_name,
                    link=link,
                    published_utc=pub_dt,
                    matched_epics=epics,
                )
            )

    return items


def _save_news_cache(cache_path: Path, fetched_at: datetime, items: Sequence[NewsItem]) -> None:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "fetched_at_utc": fetched_at.astimezone(timezone.utc).isoformat(),
        "items": [
            {
                "title": it.title,
                "source": it.source,
                "link": it.link,
                "published_utc": it.published_utc.isoformat() if it.published_utc else None,
                "matched_epics": list(it.matched_epics),
            }
            for it in items
        ],
    }
    tmp = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, cache_path)


def _load_news_cache(cache_path: Path) -> tuple[datetime | None, list[NewsItem]]:
    if not cache_path.exists():
        return None, []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        fetched_raw = data.get("fetched_at_utc")
        fetched_dt = datetime.fromisoformat(fetched_raw) if fetched_raw else None
        if fetched_dt and fetched_dt.tzinfo is None:
            fetched_dt = fetched_dt.replace(tzinfo=timezone.utc)
        out: list[NewsItem] = []
        for row in data.get("items") or []:
            pub_raw = row.get("published_utc")
            pub_dt = datetime.fromisoformat(pub_raw) if pub_raw else None
            if pub_dt and pub_dt.tzinfo is None:
                pub_dt = pub_dt.replace(tzinfo=timezone.utc)
            out.append(
                NewsItem(
                    title=str(row.get("title") or ""),
                    source=str(row.get("source") or ""),
                    link=str(row.get("link") or ""),
                    published_utc=pub_dt,
                    matched_epics=tuple(row.get("matched_epics") or ()),
                )
            )
        return fetched_dt, out
    except Exception:
        return None, []


def fetch_market_news(
    feeds: Sequence[NewsFeedConfig],
    cache_path: Path,
    *,
    cache_minutes: int = 5,
    timeout_sec: float = 10.0,
    now_utc: datetime | None = None,
    http_client: httpx.Client | None = None,
) -> list[NewsItem]:
    """Fetch and merge configured RSS feeds with local caching and deduplication."""
    ref_now = now_utc or datetime.now(timezone.utc)
    fetched_at, cached_items = _load_news_cache(cache_path)
    if fetched_at is not None and cached_items:
        if (ref_now - fetched_at) <= timedelta(minutes=max(1, cache_minutes)):
            return cached_items

    owns_client = http_client is None
    client = http_client or httpx.Client(
        timeout=timeout_sec,
        follow_redirects=True,
        headers={"User-Agent": "MarketAlertBot/1.0"},
    )
    collected: list[NewsItem] = []
    try:
        for feed in feeds:
            try:
                resp = client.get(feed.url)
                if resp.status_code == 200:
                    collected.extend(parse_rss_xml(resp.content, feed.name, feed.assets))
            except Exception:
                continue
    finally:
        if owns_client:
            client.close()

    if not collected:
        return cached_items

    # Deduplicate by normalized title and sort newest-first
    seen: set[str] = set()
    unique: list[NewsItem] = []
    for item in collected:
        key = item.title.lower()
        if key not in seen:
            seen.add(key)
            unique.append(item)

    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    unique.sort(key=lambda it: it.published_utc or epoch, reverse=True)
    _save_news_cache(cache_path, ref_now, unique)
    return unique


def select_news_for_epic(
    items: Sequence[NewsItem],
    epic: str,
    limit: int = 2,
) -> list[NewsItem]:
    """Return up to `limit` newest headlines relevant to `epic`."""
    target = epic.strip().upper()
    return [it for it in items if target in it.matched_epics][:limit]
