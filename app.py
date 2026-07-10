#!/usr/bin/env python3
# -*- coding: utf-8 -*-

from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import os
import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin

import aiohttp

import telebot
from telebot import types


# ──────────────────────────────────────────────────────────────────────────────
# Конфиг
# ──────────────────────────────────────────────────────────────────────────────

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "8980692003:AAHfY72rLzstK4DUahpZTd7K-uQui1eeuiQ").strip()
if not BOT_TOKEN:
    raise RuntimeError("Set TELEGRAM_BOT_TOKEN environment variable")

BASE_URL   = os.getenv("REMANGA_BASE_URL", "https://xn--80aaig9ahr.xn--c1avg").rstrip("/")
API_BASE   = os.getenv("REMANGA_API_BASE", "https://api.xn--80aaig9ahr.xn--c1avg").rstrip("/")

API_CARD_OWNERS_URL  = f"{BASE_URL}/api/v2/users/have-card"
API_USER_URL         = f"{BASE_URL}/api/v2/users"
API_USER_INFO_URL    = "https://api.remanga.org/api/users"
API_INVENTORY_V3_URL = f"{API_BASE}/api/v3/inventory/items/cards"

PAGE_SIZE_OWNERS     = 500
INVENTORY_PAGE_SIZE  = 700
INVENTORY_RANK_PARAM = "card__rank__in"

ALL_CARD_RANKS = ["S", "A", "B", "C", "E", "F", "RE", "EV"]

CANDIDATE_AFK_HOURS = float(os.getenv("REMANGA_CANDIDATE_AFK_HOURS", "8"))

# ── Статичные фильтры кандидатов (без управления со стороны пользователя) ──
MIN_REGISTRATION_DATE = datetime(2012, 1, 1, tzinfo=timezone.utc)
MAX_TOTAL_EXCHANGES = 600

RANK_ORDER = ["C", "B", "A", "S"]
RANK_EMOJI = {
    "S": "🟡", "A": "🟠", "B": "🟣", "C": "🔵",
    "E": "🟢", "F": "⚪️", "RE": "🔴", "EV": "🎴",
}
RANK_LABEL_TO_SLUG = {
    "S": "rank_s", "A": "rank_a", "B": "rank_b", "C": "rank_c",
    "E": "rank_e", "F": "rank_f", "RE": "rank_re", "EV": "rank_ev",
}

EXCHANGE_API_BASE = os.getenv("REMANGA_EXCHANGE_API_BASE", "https://api.xn--80aaig9ahr.xn--c1avg").rstrip("/")
EXCHANGE_DB_FILE  = os.getenv("REMANGA_EXCHANGE_DB_FILE", "exchange_users_db.json")

HARD_MAX_CYCLES = int(os.getenv("REMANGA_HARD_MAX_CYCLES", "500"))
DEFAULT_CYCLES        = 5
DEFAULT_PARTNER_COUNT = 5
DEFAULT_PARTNER_RANK  = "B"

EXCHANGE_DELAY_MIN_SEC = float(os.getenv("REMANGA_EXCHANGE_DELAY_MIN", "30"))
EXCHANGE_DELAY_MAX_SEC = float(os.getenv("REMANGA_EXCHANGE_DELAY_MAX", "60"))

HTTP_CONCURRENCY = int(os.getenv("REMANGA_HTTP_CONCURRENCY", "168"))
HUNTER_COUNT = int(os.getenv("REMANGA_HUNTER_COUNT", "168"))
CARDS_SAMPLE_SIZE = int(os.getenv("REMANGA_CARDS_SAMPLE", "10000"))
MAX_OWNER_PAGES_PER_CARD = int(os.getenv("REMANGA_MAX_OWNER_PAGES", "3000"))
UNKNOWN_OWNERS_PAGE_RANGE = int(os.getenv("REMANGA_UNKNOWN_OWNERS_PAGE_RANGE", "12000"))
MAX_PARTNER_PAGES = int(os.getenv("REMANGA_MAX_PARTNER_PAGES", "1000"))
HTTP_TIMEOUT_SEC = float(os.getenv("REMANGA_HTTP_TIMEOUT", "3"))
HTTP_RETRIES     = int(os.getenv("REMANGA_HTTP_RETRIES", "1"))
REQUEST_JITTER_MIN_SEC = float(os.getenv("REMANGA_REQUEST_JITTER_MIN", "0.15"))
REQUEST_JITTER_MAX_SEC = float(os.getenv("REMANGA_REQUEST_JITTER_MAX", "0.45"))

LOG_LEVEL = os.getenv("REMANGA_LOG_LEVEL", "DEBUG").upper()
logging.basicConfig(level=getattr(logging, LOG_LEVEL, logging.DEBUG),
                     format="%(asctime)s %(levelname)s: %(message)s")
log = logging.getLogger("remanga_exchange_bot")


# ──────────────────────────────────────────────────────────────────────────────
# Модели
# ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class RankCard:
    __slots__ = ("card_id", "rank", "title", "character", "owners_total", "api_url")
    card_id: int
    rank: str
    title: str
    character: str
    owners_total: int
    api_url: str


@dataclass
class ExchangeSettings:
    __slots__ = (
        "remanga_token", "my_user_id",
        "trade_card_links", "trade_card_type_ids",
        "partner_reqs",
        "partner_rank", "partner_count",
        "max_cycles",
        "excluded_guild_slugs",
        "min_cards", "max_cards",
        "blacklisted_partners",
    )
    remanga_token: Optional[str]
    my_user_id: Optional[int]
    trade_card_links: List[str]
    trade_card_type_ids: List[int]
    partner_reqs: Dict[str, int]
    partner_rank: str
    partner_count: int
    max_cycles: int
    excluded_guild_slugs: List[str]
    min_cards: int
    max_cards: int
    blacklisted_partners: List[int]


def default_exchange_settings() -> ExchangeSettings:
    return ExchangeSettings(
        remanga_token=None, my_user_id=None,
        trade_card_links=[], trade_card_type_ids=[],
        partner_reqs={DEFAULT_PARTNER_RANK: DEFAULT_PARTNER_COUNT},
        partner_rank=DEFAULT_PARTNER_RANK, partner_count=DEFAULT_PARTNER_COUNT,
        max_cycles=DEFAULT_CYCLES,
        excluded_guild_slugs=[], min_cards=0, max_cards=0,
        blacklisted_partners=[],
    )


@dataclass
class ChatState:
    __slots__ = (
        "exchange", "exchange_running",
        "awaiting_exchange_token", "awaiting_exchange_my_id", "awaiting_exchange_card",
        "awaiting_partner_count", "awaiting_max_cycles",
        "awaiting_guild_input", "awaiting_cards_input",
    )
    exchange: ExchangeSettings
    exchange_running: bool
    awaiting_exchange_token: bool
    awaiting_exchange_my_id: bool
    awaiting_exchange_card: bool
    awaiting_partner_count: bool
    awaiting_max_cycles: bool
    awaiting_guild_input: bool
    awaiting_cards_input: bool


def new_chat_state() -> ChatState:
    return ChatState(
        exchange=default_exchange_settings(),
        exchange_running=False,
        awaiting_exchange_token=False,
        awaiting_exchange_my_id=False,
        awaiting_exchange_card=False,
        awaiting_partner_count=False,
        awaiting_max_cycles=False,
        awaiting_guild_input=False,
        awaiting_cards_input=False,
    )


# ──────────────────────────────────────────────────────────────────────────────
# Карточные пулы
# ──────────────────────────────────────────────────────────────────────────────

def _load_cards_file(path: Path) -> List[RankCard]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    cards = raw.get("cards") if isinstance(raw, dict) else raw
    if not isinstance(cards, list):
        return []
    rank_letter = str(raw.get("rank") or "").strip().upper() if isinstance(raw, dict) else ""
    loaded: List[RankCard] = []
    for item in cards:
        if not isinstance(item, dict):
            continue
        try:
            card_id = int(item["id"])
        except Exception:
            continue
        rank_api = str(item.get("rank") or "").strip()
        rank = rank_letter or rank_api.replace("rank_", "").upper()[:1]
        if not rank:
            stem = path.stem.upper()
            for ch in RANK_ORDER:
                if ch in stem:
                    rank = ch
                    break
        title, character = "", ""
        title_obj = item.get("title")
        if isinstance(title_obj, dict):
            title = str(title_obj.get("main_name") or title_obj.get("secondary_name") or "").strip()
        char_obj = item.get("character")
        if isinstance(char_obj, dict):
            character = str(char_obj.get("name") or char_obj.get("alt_name") or "").strip()
        try:
            owners_total = int(item.get("count_owners") or 0)
        except Exception:
            owners_total = 0
        api_url = str(item.get("api_url") or f"{BASE_URL}/api/inventory/cards/{card_id}/")
        loaded.append(RankCard(
            card_id=card_id, rank=rank, title=title, character=character,
            owners_total=owners_total, api_url=api_url,
        ))
    return loaded


def load_all_card_pools() -> Dict[str, List[RankCard]]:
    pools: Dict[str, List[RankCard]] = {r: [] for r in RANK_ORDER}
    root = Path(__file__).resolve().parent
    cwd  = Path.cwd()
    for rank in RANK_ORDER:
        fname = f"cards_{rank}.json"
        for base in (root, cwd, Path("/mnt/data")):
            p = base / fname
            if p.exists():
                try:
                    items = _load_cards_file(p)
                    dedup: Dict[int, RankCard] = {}
                    for c in items:
                        dedup.setdefault(c.card_id, c)
                    pools[rank] = list(dedup.values())
                    log.info("Loaded %d %s cards from %s", len(pools[rank]), rank, p)
                except Exception as exc:
                    log.warning("Failed to load %s: %s", p, exc)
                break
    return pools


CARD_POOLS = load_all_card_pools()


def pool_summary() -> str:
    return ", ".join(f"{r}: {len(CARD_POOLS.get(r, []))}" for r in RANK_ORDER)


# ──────────────────────────────────────────────────────────────────────────────
# Утилиты
# ──────────────────────────────────────────────────────────────────────────────

def parse_dt(value: Any) -> Optional[datetime]:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        raw = value.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(raw)
        except Exception:
            pass
        for fmt in ("%Y-%m-%dT%H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
            try:
                return datetime.strptime(raw, fmt)
            except Exception:
                continue
    return None


def extract_last_seen(data: Dict[str, Any]) -> Optional[datetime]:
    for key in ("last_seen_date", "last_seen_at", "last_seen", "online_at", "last_seen_datetime"):
        dt = parse_dt(data.get(key))
        if dt is not None:
            return dt
    return None


def extract_registration_date(data: Dict[str, Any]) -> Optional[datetime]:
    for key in (
        "data_joined", "date_joined", "date_join", "created_at",
        "created", "registration_date", "reg_date", "date_create", "date_created",
    ):
        dt = parse_dt(data.get(key))
        if dt is not None:
            return dt
    return None


def is_recently_online(data: Dict[str, Any], now_utc: datetime, max_hours: float) -> bool:
    if data.get("is_online") is True:
        return True
    last_seen = extract_last_seen(data)
    if last_seen is None:
        return False
    if last_seen.tzinfo is None:
        last_seen = last_seen.replace(tzinfo=timezone.utc)
    return (now_utc - last_seen.astimezone(timezone.utc)) <= timedelta(hours=max_hours)


def candidate_passes_filters(
    profile: Dict[str, Any], now_utc: datetime, settings: ExchangeSettings,
) -> Tuple[bool, str]:
    if profile.get("is_private"):
        return False, "private_profile"
    if not is_recently_online(profile, now_utc, CANDIDATE_AFK_HOURS):
        return False, "afk"
    if settings.excluded_guild_slugs:
        for excl_slug in settings.excluded_guild_slugs:
            if user_in_excluded_guild(profile, excl_slug):
                return False, "excluded_guild"
    return True, ""


_REG_FIELD_WARNED = False


def _warn_registration_field_missing(profile: Dict[str, Any]) -> None:
    global _REG_FIELD_WARNED
    if _REG_FIELD_WARNED:
        return
    _REG_FIELD_WARNED = True
    log.warning(
        "Не найдено поле даты регистрации в профиле. Доступные ключи: %s. "
        "Если фильтр по дате регистрации отсекает всех подряд — добавь "
        "правильное имя поля в extract_registration_date().",
        sorted(profile.keys()),
    )


def extract_user_id(item: Dict[str, Any]) -> Optional[int]:
    for key in ("id", "user_id"):
        val = item.get(key)
        if val is not None:
            try:
                return int(val)
            except Exception:
                pass
    user = item.get("user")
    if isinstance(user, dict):
        val = user.get("id")
        if val is not None:
            try:
                return int(val)
            except Exception:
                pass
    return None


def extract_guilds(data: Dict[str, Any]) -> List[str]:
    names: List[str] = []

    def add_value(value: Any) -> None:
        if isinstance(value, str) and value.strip():
            names.append(value.strip())
        elif isinstance(value, dict):
            for k in ("name", "title", "label", "short_name"):
                v = value.get(k)
                if isinstance(v, str) and v.strip():
                    names.append(v.strip())
                    break
        elif isinstance(value, list):
            for item in value:
                add_value(item)

    for key in ("main_club", "club", "guild", "guilds", "clubs", "groups", "clan", "clans", "team", "teams"):
        if key in data:
            add_value(data[key])
    seen: set = set()
    dedup: List[str] = []
    for n in names:
        lo = n.lower()
        if lo not in seen:
            seen.add(lo)
            dedup.append(n)
    return dedup


def extract_guild_id_from_slug(slug: str) -> Optional[str]:
    parts = slug.rsplit("-", 1)
    if len(parts) == 2 and len(parts[1]) >= 6:
        return parts[1].lower()
    return None


def extract_guild_identifiers(data: Dict[str, Any]) -> List[str]:
    identifiers: List[str] = []

    def collect(value: Any) -> None:
        if isinstance(value, dict):
            for k in ("id", "guild_id", "club_id"):
                v = value.get(k)
                if v is not None:
                    identifiers.append(str(v).lower())
            for k in ("slug", "url", "link", "short_url", "dir"):
                v = value.get(k)
                if isinstance(v, str) and v.strip():
                    m = re.search(r"/guild/([^/\s?#]+)", v)
                    if m:
                        s = m.group(1).lower()
                        identifiers.append(s)
                        h = extract_guild_id_from_slug(s)
                        if h:
                            identifiers.append(h)
                    else:
                        identifiers.append(v.strip().lower())
        elif isinstance(value, list):
            for item in value:
                collect(item)

    for key in ("main_club", "club", "guild", "guilds", "clubs", "groups", "clan", "clans", "team", "teams"):
        if key in data:
            collect(data[key])
    return identifiers


def user_in_excluded_guild(data: Dict[str, Any], excluded_slug: str) -> bool:
    excluded_slug = excluded_slug.lower().strip()
    excluded_hash = extract_guild_id_from_slug(excluded_slug)
    identifiers = extract_guild_identifiers(data)
    if excluded_slug in identifiers:
        return True
    if excluded_hash and excluded_hash in identifiers:
        return True
    slug_words = (
        set(excluded_slug.rsplit("-", 1)[0].split("-"))
        if excluded_hash
        else set(excluded_slug.split("-"))
    )
    slug_words.discard("")
    if slug_words:
        for name in extract_guilds(data):
            name_lower = name.lower()
            if all(w in name_lower for w in slug_words if len(w) > 2):
                return True
    return False


def parse_guild_links(text: str) -> List[str]:
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    parsed: List[str] = []
    for line in lines:
        m = re.search(r"/guild/([^/\s?#]+)", line)
        if m:
            parsed.append(m.group(1).strip().lower())
        elif line and " " not in line and not line.startswith("http"):
            parsed.append(line.strip().lower())
    return parsed


# ──────────────────────────────────────────────────────────────────────────────
# Async API-клиент (один aiohttp.ClientSession + один семафор на всё)
# ──────────────────────────────────────────────────────────────────────────────

class RemangaClient:

    def __init__(self) -> None:
        self._session: Optional[aiohttp.ClientSession] = None
        self._sem = asyncio.Semaphore(HTTP_CONCURRENCY)
        self._init_lock = asyncio.Lock()

    async def init_session(self) -> None:
        if self._session is not None and not self._session.closed:
            return
        async with self._init_lock:
            if self._session is not None and not self._session.closed:
                return
            connector = aiohttp.TCPConnector(limit=HTTP_CONCURRENCY, ttl_dns_cache=300)
            self._session = aiohttp.ClientSession(
                connector=connector,
                headers={
                    "User-Agent": (
                        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
                    ),
                    "Accept": "application/json",
                    "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
                    "Referer": f"{BASE_URL}/",
                },
                timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SEC),
            )
            log.debug("RemangaClient: сессия инициализирована (concurrency=%d)", HTTP_CONCURRENCY)

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    async def _get_json(self, url: str, params: Optional[Dict[str, Any]] = None) -> Any:
        await self.init_session()
        last_exc: Optional[Exception] = None
        async with self._sem:
            await asyncio.sleep(random.uniform(REQUEST_JITTER_MIN_SEC, REQUEST_JITTER_MAX_SEC))
            for attempt in range(HTTP_RETRIES + 1):
                try:
                    async with self._session.get(url, params=params) as r:
                        if r.status in (429, 500, 502, 503, 504) and attempt < HTTP_RETRIES:
                            log.debug("GET %s params=%s → HTTP %s, повтор через %.1fs",
                                      url, params, r.status, 1.5 * (attempt + 1))
                            await asyncio.sleep(1.5 * (attempt + 1))
                            continue
                        if r.status != 200:
                            body_preview = (await r.text())[:300]
                            log.debug("GET %s params=%s → HTTP %s: %s", url, params, r.status, body_preview)
                        r.raise_for_status()
                        text = await r.text()
                        return json.loads(text) if text else None
                except Exception as exc:
                    last_exc = exc
                    log.debug("GET %s params=%s → исключение (attempt %d/%d): %s",
                              url, params, attempt + 1, HTTP_RETRIES + 1, exc)
                    if attempt < HTTP_RETRIES:
                        await asyncio.sleep(0.8 * (attempt + 1))
                        continue
        if last_exc:
            raise last_exc
        return None

    @staticmethod
    def _unwrap(data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        if "json" in data and len(data) <= 2:
            return data["json"]
        for key in ("content", "data", "result", "payload"):
            val = data.get(key)
            if isinstance(val, dict) and len(val) > 3:
                return val
        return data

    @staticmethod
    def _unwrap_profile(data: Any) -> Dict[str, Any]:
        if not isinstance(data, dict):
            return {}
        if "id" in data and "username" in data:
            return data
        for key in ("json", "content", "data", "result", "payload", "user"):
            val = data.get(key)
            if isinstance(val, dict) and "id" in val:
                return val
        return data

    @staticmethod
    def _extract_records(payload: Any) -> List[Dict[str, Any]]:
        if isinstance(payload, list):
            return [i for i in payload if isinstance(i, dict)]
        if isinstance(payload, dict):
            results = payload.get("results")
            if isinstance(results, list):
                return [i for i in results if isinstance(i, dict)]
            if payload:
                return [payload]
        return []

    async def fetch_card_owners_page(self, card_id: int, page: int) -> List[Dict[str, Any]]:
        try:
            data = await self._get_json(f"{API_CARD_OWNERS_URL}/{card_id}/", params={"page": page})
        except Exception as exc:
            log.debug("fetch_card_owners_page card_id=%s page=%s исключение: %s", card_id, page, exc)
            return []
        return self._extract_records(self._unwrap(data))

    async def fetch_card_owners(self, card: RankCard) -> List[Dict[str, Any]]:
        if card.owners_total and card.owners_total > 0:
            total_pages = max(1, math.ceil(card.owners_total / PAGE_SIZE_OWNERS))
            if total_pages > MAX_OWNER_PAGES_PER_CARD:
                pages = sorted(random.sample(range(1, total_pages + 1), MAX_OWNER_PAGES_PER_CARD))
            else:
                pages = list(range(1, total_pages + 1))
        else:
            pages = sorted(random.sample(
                range(1, UNKNOWN_OWNERS_PAGE_RANGE + 1),
                min(MAX_OWNER_PAGES_PER_CARD, UNKNOWN_OWNERS_PAGE_RANGE),
            ))

        results = await asyncio.gather(
            *(self.fetch_card_owners_page(card.card_id, p) for p in pages),
            return_exceptions=True,
        )
        collected: List[Dict[str, Any]] = []
        for r in results:
            if isinstance(r, list):
                collected.extend(r)

        dedup: Dict[str, Dict[str, Any]] = {}
        for item in collected:
            uid = extract_user_id(item)
            key = str(uid) if uid is not None else str(item.get("username") or id(item))
            dedup.setdefault(key, item)
        log.debug("fetch_card_owners card_id=%s pages=%s → %d уникальных владельцев",
                  card.card_id, pages, len(dedup))
        return list(dedup.values())

    async def fetch_user_profile(self, user_id: int) -> Dict[str, Any]:
        data = await self._get_json(f"{API_USER_URL}/{user_id}/")
        return self._unwrap_profile(data)

    async def fetch_user_registration_date(self, user_id: int) -> Optional[datetime]:
        try:
            data = await self._get_json(f"{API_USER_INFO_URL}/{user_id}/")
        except Exception as exc:
            log.debug("fetch_user_registration_date user_id=%s исключение: %s", user_id, exc)
            return None
        payload = self._unwrap_profile(data)
        reg_date = extract_registration_date(payload)
        if reg_date is None:
            _warn_registration_field_missing(payload)
            return None
        if reg_date.tzinfo is None:
            reg_date = reg_date.replace(tzinfo=timezone.utc)
        return reg_date

    async def fetch_user_inventory_total(self, user_id: int, ranks_needed: Optional[List[str]] = None) -> int:
        """Считает total карт нужных рангов.

        Ускорение относительно исходной версии:
        - Если ranks_needed передан (обычно 1-2 ранга, которые реально нужны
          для фильтра/обмена), запрашиваем ТОЛЬКО эти ранги, а не все 8.
        - Ранги запрашиваются параллельно через asyncio.gather, а не
          последовательным циклом.
        - Если API отдаёт суммарный "count" уже на первой странице —
          используем его напрямую и не листаем страницы вообще.
        """
        rank_values = ranks_needed if ranks_needed else list(RANK_LABEL_TO_SLUG.values())
        url = f"{API_INVENTORY_V3_URL}/{user_id}/"

        async def count_for_rank(rank_val: str) -> int:
            rank_total = 0
            page = 1
            while page <= 50:
                try:
                    data = await self._get_json(url, params={
                        "page": page, "page_size": INVENTORY_PAGE_SIZE,
                        INVENTORY_RANK_PARAM: rank_val,
                    })
                except Exception as exc:
                    log.debug("fetch_user_inventory_total user_id=%s rank=%s исключение: %s", user_id, rank_val, exc)
                    break
                payload = self._unwrap(data)
                if isinstance(payload, dict) and page == 1 and isinstance(payload.get("count"), int):
                    return int(payload["count"])
                if isinstance(payload, list):
                    items, has_next = payload, False
                elif isinstance(payload, dict):
                    results = payload.get("results")
                    items = results if isinstance(results, list) else []
                    has_next = bool(payload.get("next"))
                else:
                    break
                for item in items:
                    try:
                        rank_total += int(item.get("stack_count") or 1)
                    except Exception:
                        cl = item.get("cards")
                        rank_total += len(cl) if isinstance(cl, list) else 1
                if not has_next or not items:
                    break
                page += 1
            return rank_total

        totals = await asyncio.gather(*(count_for_rank(r) for r in rank_values))
        return sum(totals)


CLIENT = RemangaClient()

# ──────────────────────────────────────────────────────────────────────────────
# Кэш дорогих проверок по user_id в рамках ОДНОГО запуска автообмена.
# ──────────────────────────────────────────────────────────────────────────────

class _RunCache:
    def __init__(self) -> None:
        self.profile_lock: Dict[int, asyncio.Lock] = {}
        self.profile: Dict[int, Optional[Dict[str, Any]]] = {}
        self.reg_date_lock: Dict[int, asyncio.Lock] = {}
        self.reg_date: Dict[int, Optional[datetime]] = {}
        self.exch_count_lock: Dict[int, asyncio.Lock] = {}
        self.exch_count: Dict[int, Optional[int]] = {}
        self._guard = threading.Lock()

    def _get_lock(self, table: Dict[int, asyncio.Lock], key: int) -> asyncio.Lock:
        with self._guard:
            lock = table.get(key)
            if lock is None:
                lock = asyncio.Lock()
                table[key] = lock
            return lock

    async def get_profile(self, user_id: int) -> Optional[Dict[str, Any]]:
        if user_id in self.profile:
            return self.profile[user_id]
        async with self._get_lock(self.profile_lock, user_id):
            if user_id in self.profile:
                return self.profile[user_id]
            try:
                profile = await CLIENT.fetch_user_profile(user_id)
            except Exception as exc:
                log.debug("get_profile user_id=%s исключение: %s", user_id, exc)
                profile = None
            self.profile[user_id] = profile
            return profile

    async def get_reg_date(self, user_id: int) -> Optional[datetime]:
        if user_id in self.reg_date:
            return self.reg_date[user_id]
        async with self._get_lock(self.reg_date_lock, user_id):
            if user_id in self.reg_date:
                return self.reg_date[user_id]
            reg_date = await CLIENT.fetch_user_registration_date(user_id)
            self.reg_date[user_id] = reg_date
            return reg_date

    async def get_exch_count(
        self, session: aiohttp.ClientSession, user_id: int, limit: int, log_prefix: str,
    ) -> Optional[int]:
        if user_id in self.exch_count:
            return self.exch_count[user_id]
        async with self._get_lock(self.exch_count_lock, user_id):
            if user_id in self.exch_count:
                return self.exch_count[user_id]
            count = await fetch_user_exchange_count(session, user_id, limit, log_prefix=log_prefix)
            self.exch_count[user_id] = count
            return count


# ──────────────────────────────────────────────────────────────────────────────
# Обменный движок
# ──────────────────────────────────────────────────────────────────────────────

_EXCHANGE_LOOP = asyncio.new_event_loop()


def _run_exchange_loop() -> None:
    asyncio.set_event_loop(_EXCHANGE_LOOP)
    _EXCHANGE_LOOP.run_forever()


threading.Thread(target=_run_exchange_loop, daemon=True).start()


def run_exchange_coro(coro):
    return asyncio.run_coroutine_threadsafe(coro, _EXCHANGE_LOOP)


_EXCHANGE_DB_LOCK = threading.Lock()
_exchange_users_db: Dict[str, Dict[str, Any]] = {}


def _load_exchange_db() -> None:
    global _exchange_users_db
    if os.path.exists(EXCHANGE_DB_FILE):
        try:
            with open(EXCHANGE_DB_FILE, "r", encoding="utf-8") as f:
                _exchange_users_db = json.load(f)
        except (json.JSONDecodeError, OSError) as exc:
            log.warning("Не удалось прочитать %s: %s", EXCHANGE_DB_FILE, exc)
            _exchange_users_db = {}


def _save_exchange_db() -> None:
    with _EXCHANGE_DB_LOCK:
        try:
            with open(EXCHANGE_DB_FILE, "w", encoding="utf-8") as f:
                json.dump(_exchange_users_db, f, indent=2, ensure_ascii=False)
        except OSError as exc:
            log.error("Не удалось сохранить %s: %s", EXCHANGE_DB_FILE, exc)


_load_exchange_db()


def load_exchange_settings(chat_id: int) -> ExchangeSettings:
    cid = str(chat_id)
    raw = _exchange_users_db.get(cid, {})
    defaults = default_exchange_settings()

    trade_links = list(raw.get("trade_card_links") or [])
    trade_ids   = list(raw.get("trade_card_type_ids") or [])
    if not trade_links and raw.get("trade_card_link"):
        trade_links = [raw["trade_card_link"]]
        trade_ids   = [raw["trade_card_type_id"]]

    partner_reqs = raw.get("partner_reqs")
    if not partner_reqs:
        pr = raw.get("partner_rank") or defaults.partner_rank
        pc = int(raw.get("partner_count") or defaults.partner_count)
        partner_reqs = {pr: pc}

    return ExchangeSettings(
        remanga_token=raw.get("token"),
        my_user_id=raw.get("my_user_id"),
        trade_card_links=trade_links,
        trade_card_type_ids=[int(x) for x in trade_ids if x is not None],
        partner_reqs=partner_reqs,
        partner_rank=raw.get("partner_rank") or defaults.partner_rank,
        partner_count=int(raw.get("partner_count") or defaults.partner_count),
        max_cycles=int(raw.get("max_cycles") or defaults.max_cycles),
        excluded_guild_slugs=list(raw.get("excluded_guild_slugs") or []),
        min_cards=int(raw.get("min_cards") or 0),
        max_cards=int(raw.get("max_cards") or 0),
        blacklisted_partners=list(raw.get("blacklisted_partners") or []),
    )


def save_exchange_settings(chat_id: int, settings: ExchangeSettings) -> None:
    cid = str(chat_id)
    _exchange_users_db[cid] = {
        "token": settings.remanga_token,
        "my_user_id": settings.my_user_id,
        "trade_card_links": settings.trade_card_links,
        "trade_card_type_ids": settings.trade_card_type_ids,
        "partner_reqs": settings.partner_reqs,
        "partner_rank": settings.partner_rank,
        "partner_count": settings.partner_count,
        "max_cycles": settings.max_cycles,
        "excluded_guild_slugs": settings.excluded_guild_slugs,
        "min_cards": settings.min_cards,
        "max_cards": settings.max_cards,
        "blacklisted_partners": sorted(set(settings.blacklisted_partners)),
    }
    _save_exchange_db()


def exchange_headers(token: str) -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        "Accept": "application/json",
    }


def parse_card_link_for_exchange(text: str) -> Optional[int]:
    text = text.strip()
    if text.isdigit():
        return int(text)
    m = re.search(r"/cards?/(\d+)", text)
    if m:
        return int(m.group(1))
    m = re.search(r"[?&]card_id=(\d+)", text)
    if m:
        return int(m.group(1))
    return None


async def _fetch_my_inventory_page(
    session: aiohttp.ClientSession, my_user_id: int, page: int, extra_params: str,
) -> Optional[Dict[str, Any]]:
    url = (
        f"{EXCHANGE_API_BASE}/api/v3/inventory/items/cards/{my_user_id}/"
        f"?count=20&ordering=-id&group_by=card_id&page={page}{extra_params}"
    )
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
            if r.status != 200:
                body = await r.text()
                log.debug("[my_inv] user=%s page=%s HTTP %s: %s", my_user_id, page, r.status, body[:300])
                return None
            return json.loads(await r.text())
    except Exception as exc:
        log.debug("[my_inv] user=%s page=%s исключение: %s", my_user_id, page, exc)
        return None


async def fetch_my_card_instance(
    session: aiohttp.ClientSession, my_user_id: int, card_type_id: int, log_prefix: str = ""
) -> Optional[int]:
    page = 1
    while page <= 50:
        data = await _fetch_my_inventory_page(
            session, my_user_id, page,
            "&is_favorite=false",
        )
        if data is None:
            return None
        items = data.get("content") or data.get("results") or []
        log.info("%s [my_card] card_type_id=%s страница %d: %d записей", log_prefix, card_type_id, page, len(items))
        for item in items:
            card_obj = item.get("card") or {}
            if card_obj.get("id") != card_type_id:
                continue
            instances = item.get("cards") or []
            log.info("%s [my_card] card_type_id=%s найдена, %d экземпляров", log_prefix, card_type_id, len(instances))
            for inst in instances:
                if not inst.get("is_exchangeable", True):
                    log.debug("%s [my_card] инстанс %s не is_exchangeable, пропуск", log_prefix, inst.get("id"))
                    continue
                inst_id = inst.get("id")
                if inst_id is not None:
                    log.info("%s [my_card] card_type_id=%s → instance_id=%s", log_prefix, card_type_id, inst_id)
                    return inst_id
            log.warning("%s [my_card] card_type_id=%s найдена, но ВСЕ экземпляры не обмениваемые", log_prefix, card_type_id)
            return None
        if not data.get("next"):
            break
        page += 1

    log.warning(
        "%s [my_card] card_type_id=%s не найдена среди обмениваемых/неизбранных карт за %d страниц — "
        "запускаю диагностику без фильтров", log_prefix, card_type_id, page,
    )

    page = 1
    while page <= 50:
        data = await _fetch_my_inventory_page(session, my_user_id, page, "")
        if data is None:
            break
        items = data.get("content") or data.get("results") or []
        for item in items:
            card_obj = item.get("card") or {}
            if card_obj.get("id") != card_type_id:
                continue
            instances = item.get("cards") or []
            card_exchangeable = card_obj.get("is_exchangeable")
            inst_flags = [inst.get("is_exchangeable") for inst in instances]
            favorite_flags = [inst.get("is_favorite") for inst in instances]
            log.warning(
                "%s [my_card] ДИАГНОСТИКА: card_type_id=%s НАЙДЕНА без фильтров на стр. %d. "
                "card.is_exchangeable=%s, экземпляров=%d, is_exchangeable по экземплярам=%s, "
                "is_favorite по экземплярам=%s. Скорее всего карта помечена избранной или "
                "недоступна для обмена на стороне ReManga.",
                log_prefix, card_type_id, page, card_exchangeable, len(instances), inst_flags, favorite_flags,
            )
            return None
        if not data.get("next"):
            break
        page += 1

    log.warning(
        "%s [my_card] ДИАГНОСТИКА: card_type_id=%s ОТСУТСТВУЕТ в инвентаре вообще "
        "(не найдена даже без фильтров). Проверь, что ID карты указан правильно "
        "и что она действительно есть в твоём аккаунте.",
        log_prefix, card_type_id,
    )
    return None


async def fetch_my_card_instances(
    session: aiohttp.ClientSession, my_user_id: int, card_type_ids: List[int], log_prefix: str = ""
) -> Optional[List[int]]:
    """Получает instance_id для каждой из своих карт — параллельно вместо
    последовательного перебора card_type_ids (ускорение при нескольких картах)."""
    results = await asyncio.gather(
        *(fetch_my_card_instance(session, my_user_id, cid, log_prefix) for cid in card_type_ids)
    )
    if any(inst is None for inst in results):
        for cid, inst in zip(card_type_ids, results):
            if inst is None:
                log.warning("%s [my_cards] card_type_id=%s не найдена в инвентаре", log_prefix, cid)
        return None
    log.info("%s [my_cards] все карты найдены: %s", log_prefix, results)
    return list(results)


async def fetch_partner_instances_for_reqs(
    session: aiohttp.ClientSession,
    partner_id: int,
    partner_reqs: Dict[str, int],
    log_prefix: str = "",
) -> List[int]:
    needed: Dict[str, int] = {}
    for rank_label, count in partner_reqs.items():
        slug = RANK_LABEL_TO_SLUG.get(rank_label)
        if not slug:
            log.debug("%s неизвестный ранг %s в partner_reqs", log_prefix, rank_label)
            return []
        needed[slug] = count

    # Ускорение: вместо одной общей пагинации по всем рангам сразу
    # запрашиваем страницы для каждого нужного ранга отдельно и параллельно
    # через API-фильтр card__rank, а не листаем общий список карт партнёра
    # в поиске нужных рангов.
    async def collect_rank(slug: str, need_n: int) -> List[int]:
        collected_ids: List[int] = []
        page = 1
        while len(collected_ids) < need_n and page <= MAX_PARTNER_PAGES:
            url = (
                f"{EXCHANGE_API_BASE}/api/v3/inventory/items/cards/{partner_id}/"
                f"?count=20&ordering=-id&is_favorite=false"
                f"&is_exchangeable=true&card__is_exchangeable=true"
                f"&{INVENTORY_RANK_PARAM}={slug}"
                f"&group_by=card_id&page={page}"
            )
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    if r.status != 200:
                        log.debug("%s партнёр %s: HTTP %s на странице %d (ранг %s)",
                                  log_prefix, partner_id, r.status, page, slug)
                        break
                    data = json.loads(await r.text())
            except Exception as exc:
                log.debug("%s партнёр %s: исключение на странице %d (ранг %s): %s",
                          log_prefix, partner_id, page, slug, exc)
                break

            items = data.get("content") or data.get("results") or []
            if not items:
                break

            for item in items:
                card_rank = (item.get("card") or {}).get("rank")
                if card_rank != slug:
                    continue
                for inst in (item.get("cards") or []):
                    if not inst.get("is_exchangeable", True):
                        continue
                    inst_id = inst.get("id")
                    if inst_id is not None:
                        collected_ids.append(inst_id)
                        if len(collected_ids) >= need_n:
                            break
                if len(collected_ids) >= need_n:
                    break

            if not data.get("next"):
                break
            page += 1

        return collected_ids[:need_n]

    # Все нужные ранги запрашиваются параллельно (было — последовательно
    # по общей пагинации, отсеивая ненужные ранги вручную).
    results = await asyncio.gather(*(collect_rank(slug, n) for slug, n in needed.items()))

    for (slug, need_n), ids in zip(needed.items(), results):
        if len(ids) < need_n:
            log.debug("%s партнёр %s: не хватает ранга %s (нашли %d из %d)",
                      log_prefix, partner_id, slug, len(ids), need_n)
            return []

    all_ids: List[int] = []
    for ids in results:
        all_ids.extend(ids)
    return all_ids


async def fetch_user_exchange_count(
    session: aiohttp.ClientSession, user_id: int, limit: int, log_prefix: str = "",
) -> Optional[int]:
    url = f"{EXCHANGE_API_BASE}/api/v2/inventory/{user_id}/exchanges/"
    params: Optional[Dict[str, Any]] = {"count": 50}
    total = 0
    try:
        while url:
            async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as r:
                if r.status != 200:
                    log.debug("%s exch_count user=%s HTTP %s", log_prefix, user_id, r.status)
                    return None
                data = json.loads(await r.text())
            results = data.get("results") or data.get("content") or []
            total += len(results)
            if total > limit:
                return total
            next_url = data.get("next")
            if next_url:
                url = urljoin(EXCHANGE_API_BASE + "/", next_url)
                params = None
            else:
                url = None
    except Exception as exc:
        log.debug("%s exch_count user=%s исключение: %s", log_prefix, user_id, exc)
        return None
    return total


async def send_exchange(
    session: aiohttp.ClientSession,
    my_user_id: int,
    partner_id: int,
    my_card_instance_ids: List[int],
    partner_card_instance_ids: List[int],
    log_prefix: str = "",
) -> Dict[str, Any]:
    url = f"{EXCHANGE_API_BASE}/api/v2/inventory/{my_user_id}/exchanges/"
    payload = {
        "partner": partner_id,
        "items_creator": {"cards": my_card_instance_ids},
        "items_partner": {"cards": partner_card_instance_ids},
        "message_creator": "",
    }
    log.info("%s payload: %s", log_prefix, json.dumps(payload, ensure_ascii=False))
    try:
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as r:
            body = await r.text()
            ok = r.status in (200, 201, 204)
            try:
                data = json.loads(body) if body else {"raw": ""}
            except json.JSONDecodeError:
                data = {"raw": body}
            log.info("%s ответ сервера: HTTP %s ok=%s body=%s", log_prefix, r.status, ok, body[:300])
            return {"ok": ok, "status": r.status, "data": data}
    except Exception as e:
        log.warning("%s send_exchange исключение: %s", log_prefix, e)
        return {"ok": False, "error": str(e)}


# ──────────────────────────────────────────────────────────────────────────────
# Состояние чатов
# ──────────────────────────────────────────────────────────────────────────────

STATE_LOCK  = threading.Lock()
CHAT_STATES: Dict[int, ChatState] = {}

BOT = telebot.TeleBot(BOT_TOKEN, parse_mode="HTML", threaded=True)


def get_state(chat_id: int) -> ChatState:
    with STATE_LOCK:
        s = CHAT_STATES.get(chat_id)
        if s is None:
            s = new_chat_state()
            s.exchange = load_exchange_settings(chat_id)
            CHAT_STATES[chat_id] = s
        return s


def _run_async(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


# ──────────────────────────────────────────────────────────────────────────────
# UI
# ──────────────────────────────────────────────────────────────────────────────

def main_menu_text() -> str:
    return (
        "👋 <b>ReManga — автообмен карточками</b>\n\n"
        "Настрой параметры обмена и запускай."
    )


def main_menu_keyboard() -> types.InlineKeyboardMarkup:
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔁 Настройки обмена", callback_data="menu:settings"))
    kb.add(types.InlineKeyboardButton("🚀 Запустить автообмен", callback_data="menu:start_exchange"))
    return kb


def send_or_edit_main_menu(chat_id: int, message_id: Optional[int] = None) -> None:
    text = main_menu_text()
    kb   = main_menu_keyboard()
    if message_id is not None:
        try:
            BOT.edit_message_text(text, chat_id=chat_id, message_id=message_id, reply_markup=kb)
            return
        except Exception:
            pass
    BOT.send_message(chat_id, text, reply_markup=kb)


def exchange_settings_text(state: ChatState) -> str:
    s = state.exchange
    token_str = "задан ✅" if s.remanga_token else "не задан ❌"
    my_id_str = str(s.my_user_id) if s.my_user_id else "не задан ❌"
    card_str  = f"{len(s.trade_card_type_ids)} карт(ы) ✅" if s.trade_card_type_ids else "не заданы ❌"
    reqs_str  = ", ".join(f"{c}x {RANK_EMOJI.get(r,'')}{r}" for r, c in s.partner_reqs.items())
    guild_str = html.escape(", ".join(s.excluded_guild_slugs)) if s.excluded_guild_slugs else "нет"
    cards_str = f"{s.min_cards}–{s.max_cards}" if (s.min_cards or s.max_cards) else "нет ограничения"
    return (
        "🔁 <b>Настройки обмена</b>\n\n"
        f"🔑 Токен: <b>{token_str}</b>\n"
        f"🆔 Твой id: <b>{html.escape(my_id_str)}</b>\n"
        f"🃏 Мои карты: <b>{card_str}</b>\n\n"
        f"📥 Запрашиваю: <b>{reqs_str}</b>\n"
        f"🔄 Лимит обменов за запуск (циклов): <b>{s.max_cycles}</b>\n\n"
        f"⏱ Фильтр: онлайн не позже <b>{CANDIDATE_AFK_HOURS:g} ч</b> назад\n"
        f"⏳ Пауза между отправками: <b>{EXCHANGE_DELAY_MIN_SEC:g}–{EXCHANGE_DELAY_MAX_SEC:g} сек</b>\n"
        f"🏰 Исключить гильдии: <b>{guild_str}</b>\n"
        f"🃏 Общее кол-во карт: <b>{cards_str}</b>\n\n"
    )


def exchange_settings_keyboard(state: ChatState) -> types.InlineKeyboardMarkup:
    s  = state.exchange
    kb = types.InlineKeyboardMarkup()
    kb.add(types.InlineKeyboardButton("🔑 Токен ReManga",          callback_data="exchset:token"))
    kb.add(types.InlineKeyboardButton("🆔 Свой id",                callback_data="exchset:my_id"))
    kb.add(types.InlineKeyboardButton("🃏 Моя карта",              callback_data="exchset:card"))
    rank_btns = [
        types.InlineKeyboardButton(
            f"{'🟩' if s.partner_rank == r else '🟥'} {RANK_EMOJI.get(r,'')}{r}",
            callback_data=f"exchset:rank:{r}",
        )
        for r in RANK_ORDER
    ]
    kb.row(*rank_btns)
    kb.add(types.InlineKeyboardButton(f"📥 Количество карт получателя {s.partner_count}", callback_data="exchset:count"))
    kb.add(types.InlineKeyboardButton(f"🔄 Лимит циклов: {s.max_cycles}",                callback_data="exchset:cycles"))
    kb.add(types.InlineKeyboardButton("🏰 Исключить гильдии",      callback_data="exchset:guild"))
    kb.add(types.InlineKeyboardButton("🃏 Диапазон общих карт",    callback_data="exchset:cards"))
    kb.add(types.InlineKeyboardButton("⬅️ Назад",                   callback_data="exchset:back"))
    return kb


def redraw_settings(chat_id: int, message_id: int, state: ChatState) -> None:
    try:
        BOT.edit_message_text(
            exchange_settings_text(state), chat_id=chat_id, message_id=message_id,
            parse_mode="HTML", reply_markup=exchange_settings_keyboard(state),
        )
    except Exception:
        pass


# ──────────────────────────────────────────────────────────────────────────────
# Автообмен
# ──────────────────────────────────────────────────────────────────────────────

class _CandidateStream:

    def __init__(self, cards_pool: List[RankCard], my_user_id: int) -> None:
        sample = random.sample(cards_pool, min(CARDS_SAMPLE_SIZE, len(cards_pool)))
        self._cards      = sample
        self._card_idx   = 0
        self._owners: List[int] = []
        self._owner_idx  = 0
        self._my_user_id = my_user_id
        self._seen: Set[int] = set()
        self._exhausted  = False
        self._idx_lock   = asyncio.Lock()
        self._fill_lock  = asyncio.Lock()

    async def next_candidate(self) -> Optional[int]:
        while True:
            async with self._idx_lock:
                if self._owner_idx < len(self._owners):
                    uid = self._owners[self._owner_idx]
                    self._owner_idx += 1
                    return uid
                if self._exhausted:
                    return None

            async with self._fill_lock:
                async with self._idx_lock:
                    if self._owner_idx < len(self._owners):
                        continue
                    if self._card_idx >= len(self._cards):
                        self._exhausted = True
                        log.debug("_CandidateStream: пул карт исчерпан (%d карт просмотрено)", self._card_idx)
                        return None
                    card = self._cards[self._card_idx]
                    self._card_idx += 1

                raw_owners = await CLIENT.fetch_card_owners(card)

                new_ids: List[int] = []
                for item in raw_owners:
                    uid = extract_user_id(item)
                    if uid is None or uid == self._my_user_id:
                        continue
                    if uid in self._seen:
                        continue
                    self._seen.add(uid)
                    new_ids.append(uid)
                random.shuffle(new_ids)

                async with self._idx_lock:
                    self._owners    = new_ids
                    self._owner_idx = 0


async def _check_candidate(
    candidate_id: int,
    settings: ExchangeSettings,
    session: aiohttp.ClientSession,
    log_prefix: str,
    now_utc: datetime,
    blacklist_lock: asyncio.Lock,
    blacklist_set: Set[int],
    cache: _RunCache,
) -> Optional[Dict[str, Any]]:
    if candidate_id in blacklist_set:
        log.debug("%s кандидат %d уже в blacklist, пропуск", log_prefix, candidate_id)
        return None

    # Ускорение: profile и reg_date запрашиваются параллельно, а не
    # последовательно одно за другим — экономит один полный round-trip
    # на кандидата.
    profile_task = asyncio.create_task(cache.get_profile(candidate_id))
    reg_date_task = asyncio.create_task(cache.get_reg_date(candidate_id))

    profile = await profile_task
    if profile is None:
        log.debug("%s кандидат %d: профиль не получен", log_prefix, candidate_id)
        reg_date_task.cancel()
        return None

    passed, reason = candidate_passes_filters(profile, now_utc, settings)
    if not passed:
        log.debug("%s кандидат %d отклонён: %s", log_prefix, candidate_id, reason)
        reg_date_task.cancel()
        return None

    reg_date = await reg_date_task
    if reg_date is None or reg_date < MIN_REGISTRATION_DATE:
        log.debug("%s кандидат %d отклонён: registration_date=%s (< %s)",
                  log_prefix, candidate_id, reg_date, MIN_REGISTRATION_DATE)
        return None

    exch_count = await cache.get_exch_count(
        session, candidate_id, MAX_TOTAL_EXCHANGES, log_prefix=f"{log_prefix}[c={candidate_id}]"
    )
    if exch_count is None or exch_count > MAX_TOTAL_EXCHANGES:
        log.debug("%s кандидат %d отклонён: exch_count=%s (лимит %s)",
                  log_prefix, candidate_id, exch_count, MAX_TOTAL_EXCHANGES)
        return None

    if settings.min_cards > 0 or settings.max_cards > 0:
        try:
            # Ускорение: считаем total только по рангам, которые реально
            # нужны для обмена (settings.partner_reqs), а не по всем 8
            # рангам инвентаря — на порядок меньше запросов на кандидата.
            needed_slugs = [RANK_LABEL_TO_SLUG[r] for r in settings.partner_reqs if r in RANK_LABEL_TO_SLUG]
            total = await CLIENT.fetch_user_inventory_total(candidate_id, ranks_needed=needed_slugs or None)
        except Exception as exc:
            log.debug("%s кандидат %d: inventory_total исключение: %s", log_prefix, candidate_id, exc)
            return None
        if settings.min_cards > 0 and total < settings.min_cards:
            log.debug("%s кандидат %d отклонён: cards_total=%d < min=%d",
                      log_prefix, candidate_id, total, settings.min_cards)
            return None
        if settings.max_cards > 0 and total > settings.max_cards:
            log.debug("%s кандидат %d отклонён: cards_total=%d > max=%d",
                      log_prefix, candidate_id, total, settings.max_cards)
            return None

    cand_prefix = f"{log_prefix}[c={candidate_id}]"
    partner_cards = await fetch_partner_instances_for_reqs(
        session, candidate_id, settings.partner_reqs, log_prefix=cand_prefix
    )
    if not partner_cards:
        log.debug("%s кандидат %d отклонён: нет нужных карт партнёра (%s)",
                  log_prefix, candidate_id, settings.partner_reqs)
        return None

    async with blacklist_lock:
        if candidate_id in blacklist_set:
            log.debug("%s кандидат %d занят другим охотником в последний момент", log_prefix, candidate_id)
            return None
        blacklist_set.add(candidate_id)

    log.info("%s кандидат %d прошёл все проверки, карты партнёра: %s",
             log_prefix, candidate_id, partner_cards)

    return {
        "candidate_id": candidate_id,
        "partner_card_ids": partner_cards,
        "log_prefix": cand_prefix,
    }


def perform_auto_exchange(chat_id: int) -> None:
    state = get_state(chat_id)
    log_prefix = f"[exc][{chat_id}]"

    with STATE_LOCK:
        state.exchange = load_exchange_settings(chat_id)
    settings = state.exchange

    missing = []
    if not settings.remanga_token:           missing.append("токен ReManga")
    if not settings.my_user_id:              missing.append("свой user_id")
    if not settings.trade_card_type_ids:     missing.append("свои карты для обмена")
    if missing:
        log.warning("%s не хватает настроек: %s", log_prefix, missing)
        BOT.send_message(
            chat_id,
            f"❌ Заполни настройки обмена:\n— {', '.join(missing)}",
            reply_markup=main_menu_keyboard(),
        )
        with STATE_LOCK:
            state.exchange_running = False
        return

    cards_pool: List[RankCard] = []
    for rank_label in settings.partner_reqs:
        cards_pool.extend(CARD_POOLS.get(rank_label, []))
    if not cards_pool:
        log.warning("%s нет карточек для рангов %s", log_prefix, list(settings.partner_reqs.keys()))
        BOT.send_message(
            chat_id,
            f"⚠️ Нет карточек для рангов: {', '.join(settings.partner_reqs.keys())}",
            reply_markup=main_menu_keyboard(),
        )
        with STATE_LOCK:
            state.exchange_running = False
        return

    target = max(1, min(settings.max_cycles, HARD_MAX_CYCLES))
    log.info("%s Запуск автообмена: цель=%d, мои карты=%s, требования=%s, пул карт=%d",
             log_prefix, target, settings.trade_card_type_ids, settings.partner_reqs, len(cards_pool))

    status_msg = BOT.send_message(
        chat_id,
        f"🔁 <b>Автообмен запущен</b>\n\n"
        f"🎯 Цель: <b>{target}</b> обменов\n"
        f"✅ Выполнено: 0 / {target}\n"
        f"🔎 Проверено кандидатов: 0",
    )
    status_mid = status_msg.message_id

    async def run_all() -> Tuple[int, int, List[Dict[str, Any]]]:
        done_count        = 0
        checked_count     = 0
        log_entries: List[Dict[str, Any]] = []
        cache = _RunCache()

        def update_status() -> None:
            try:
                BOT.edit_message_text(
                    f"🔁 <b>Автообмен запущен</b>\n\n"
                    f"🎯 Цель: <b>{target}</b> обменов\n"
                    f"✅ Выполнено: {done_count} / {target}\n"
                    f"🔎 Проверено: {checked_count}",
                    chat_id=chat_id, message_id=status_mid, parse_mode="HTML",
                )
            except Exception:
                pass

        await CLIENT.init_session()

        headers = exchange_headers(settings.remanga_token)
        auth_connector = aiohttp.TCPConnector(limit=HTTP_CONCURRENCY, ttl_dns_cache=300)
        async with aiohttp.ClientSession(headers=headers, connector=auth_connector) as session:

            log.info("%s Получаю свои карты для обмена: %s", log_prefix, settings.trade_card_type_ids)
            my_instance_ids = await fetch_my_card_instances(
                session, settings.my_user_id, settings.trade_card_type_ids, log_prefix
            )
            if not my_instance_ids:
                log.error("%s Автообмен остановлен: свои карты не найдены в инвентаре", log_prefix)
                return done_count, checked_count, [{"ok": False, "reason": "my_card_not_found"}]

            stream     = _CandidateStream(cards_pool, settings.my_user_id)
            now_utc    = datetime.now(timezone.utc)
            stop_event = asyncio.Event()

            blacklist_lock = asyncio.Lock()
            blacklist_set: Set[int] = set(settings.blacklisted_partners)

            ready_queue: asyncio.Queue = asyncio.Queue(maxsize=HUNTER_COUNT + 1)

            async def hunter(wid: int) -> None:
                while not stop_event.is_set():
                    cid = await stream.next_candidate()
                    if cid is None:
                        log.debug("%s [w%d] кандидаты закончились, охотник завершает работу", log_prefix, wid)
                        return
                    prepared = await _check_candidate(
                        cid, settings, session, f"{log_prefix}[w{wid}]", now_utc,
                        blacklist_lock, blacklist_set, cache,
                    )
                    nonlocal checked_count
                    checked_count += 1
                    if checked_count % 5 == 0:
                        await asyncio.to_thread(update_status)
                    if prepared is None:
                        continue
                    await ready_queue.put(prepared)

            hunters = [asyncio.create_task(hunter(i)) for i in range(HUNTER_COUNT)]

            next_send_at: Optional[float] = None

            while done_count < target:
                try:
                    prepared = await asyncio.wait_for(ready_queue.get(), timeout=1.0)
                except asyncio.TimeoutError:
                    if all(h.done() for h in hunters) and ready_queue.empty():
                        log.info("%s Пул кандидатов исчерпан (проверено %d)", log_prefix, checked_count)
                        break
                    continue

                if next_send_at is not None:
                    wait = next_send_at - time.monotonic()
                    if wait > 0:
                        await asyncio.sleep(wait)

                result = await send_exchange(
                    session,
                    my_user_id=settings.my_user_id,
                    partner_id=prepared["candidate_id"],
                    my_card_instance_ids=my_instance_ids,
                    partner_card_instance_ids=prepared["partner_card_ids"],
                    log_prefix=prepared["log_prefix"],
                )

                result["candidate_id"] = prepared["candidate_id"]
                if result.get("ok"):
                    result["partner_card_ids"] = prepared["partner_card_ids"]
                    done_count += 1
                    if prepared["candidate_id"] not in settings.blacklisted_partners:
                        settings.blacklisted_partners.append(prepared["candidate_id"])
                    await asyncio.to_thread(save_exchange_settings, chat_id, settings)
                    log.info("%s ✅ Обмен #%d/%d → партнёр %d",
                             log_prefix, done_count, target, prepared["candidate_id"])
                    next_send_at = time.monotonic() + random.uniform(
                        EXCHANGE_DELAY_MIN_SEC, EXCHANGE_DELAY_MAX_SEC
                    )
                else:
                    result.setdefault("reason", "exchange_rejected")
                    async with blacklist_lock:
                        blacklist_set.discard(prepared["candidate_id"])
                    log.info("%s ❌ Отклонён партнёр %d: %s",
                             log_prefix, prepared["candidate_id"], result.get("reason"))
                    next_send_at = time.monotonic() + random.uniform(1.5, 3.0)

                log_entries.append(result)
                await asyncio.to_thread(update_status)

            stop_event.set()
            for h in hunters:
                h.cancel()
            await asyncio.gather(*hunters, return_exceptions=True)

        return done_count, checked_count, log_entries

    try:
        done_count, checked_count, log_entries = run_exchange_coro(run_all()).result()
    except Exception as exc:
        log.exception("%s Автообмен упал: %s", log_prefix, exc)
        BOT.send_message(chat_id, f"❌ Автообмен прерван: {exc}", reply_markup=main_menu_keyboard())
        with STATE_LOCK:
            state.exchange_running = False
        return

    with STATE_LOCK:
        state.exchange_running = False

    failed: Dict[str, int] = {}
    for e in log_entries:
        if not e.get("ok"):
            k = str(e.get("reason", "unknown"))
            failed[k] = failed.get(k, 0) + 1

    reqs_str = ", ".join(f"{c}x {r}" for r, c in settings.partner_reqs.items())
    lines = [
        "✅ <b>Автообмен завершён</b>" if done_count >= target else "⚠️ <b>Автообмен остановлен</b>",
        "",
        f"🎯 Выполнено обменов: <b>{done_count} / {target}</b>",
        f"🔎 Проверено: <b>{checked_count}</b>",
        f"🏅 Запрошенные карты: <b>{reqs_str}</b>",
    ]
    if failed:
        lines.append("❌ Причины пропусков: " + ", ".join(f"{k}: {v}" for k, v in failed.items()))

    summary = "\n".join(lines)
    log.info("%s Итог: %s", log_prefix, summary.replace("\n", " | "))
    try:
        BOT.edit_message_text(summary, chat_id=chat_id, message_id=status_mid, parse_mode="HTML")
    except Exception:
        BOT.send_message(chat_id, summary, parse_mode="HTML")

    send_or_edit_main_menu(chat_id)


# ──────────────────────────────────────────────────────────────────────────────
# Хендлеры
# ──────────────────────────────────────────────────────────────────────────────

@BOT.message_handler(commands=["start", "help"])
def on_start(message: types.Message) -> None:
    get_state(message.chat.id)
    send_or_edit_main_menu(message.chat.id)


@BOT.message_handler(content_types=["text"])
def on_text(message: types.Message) -> None:
    chat_id = message.chat.id
    state   = get_state(chat_id)
    text    = (message.text or "").strip()

    if state.awaiting_exchange_token:
        with STATE_LOCK:
            state.awaiting_exchange_token = False
            state.exchange.remanga_token  = text
            save_exchange_settings(chat_id, state.exchange)
        BOT.send_message(chat_id, "✅ Токен сохранён.")
        send_or_edit_main_menu(chat_id)
        return

    if state.awaiting_exchange_my_id:
        with STATE_LOCK:
            state.awaiting_exchange_my_id = False
        if not text.isdigit():
            BOT.send_message(chat_id, "❌ id должен быть числом.")
            send_or_edit_main_menu(chat_id)
            return
        with STATE_LOCK:
            state.exchange.my_user_id = int(text)
            save_exchange_settings(chat_id, state.exchange)
        BOT.send_message(chat_id, f"✅ Твой id сохранён: {html.escape(text)}")
        send_or_edit_main_menu(chat_id)
        return

    if state.awaiting_exchange_card:
        with STATE_LOCK:
            state.awaiting_exchange_card = False
        links, ids = [], []
        for line in text.splitlines():
            cid = parse_card_link_for_exchange(line.strip())
            if cid and cid not in ids:
                links.append(line.strip())
                ids.append(cid)
        if not ids:
            BOT.send_message(chat_id, "❌ Не смог распознать ID карт.")
            send_or_edit_main_menu(chat_id)
            return
        with STATE_LOCK:
            state.exchange.trade_card_links    = links
            state.exchange.trade_card_type_ids = ids
            save_exchange_settings(chat_id, state.exchange)
        BOT.send_message(chat_id, f"✅ Сохранены карты для обмена: {len(ids)} шт.")
        send_or_edit_main_menu(chat_id)
        return

    if state.awaiting_partner_count:
        with STATE_LOCK:
            state.awaiting_partner_count = False
        raw = text.upper().replace(",", "\n").replace("-", ":").replace(" ", "")
        reqs: Dict[str, int] = {}
        for line in raw.splitlines():
            if ":" in line:
                parts = line.split(":", 1)
                if len(parts) == 2 and parts[0] in RANK_ORDER and parts[1].isdigit() and int(parts[1]) > 0:
                    reqs[parts[0]] = int(parts[1])
            elif line.isdigit() and int(line) > 0:
                reqs[state.exchange.partner_rank] = int(line)
        if not reqs:
            BOT.send_message(chat_id, "❌ Неверный формат. Число или список вида S:1, A:2.")
            send_or_edit_main_menu(chat_id)
            return
        with STATE_LOCK:
            state.exchange.partner_reqs = reqs
            if len(reqs) == 1:
                r, c = list(reqs.items())[0]
                state.exchange.partner_rank  = r
                state.exchange.partner_count = c
            save_exchange_settings(chat_id, state.exchange)
        BOT.send_message(chat_id, "✅ Количество карт получателя: " + ", ".join(f"{c} {r}" for r, c in reqs.items()))
        send_or_edit_main_menu(chat_id)
        return

    if state.awaiting_max_cycles:
        with STATE_LOCK:
            state.awaiting_max_cycles = False
        if not text.isdigit() or int(text) < 1:
            BOT.send_message(chat_id, "❌ Введи целое число ≥ 1.")
            send_or_edit_main_menu(chat_id)
            return
        value = min(int(text), HARD_MAX_CYCLES)
        with STATE_LOCK:
            state.exchange.max_cycles = value
            save_exchange_settings(chat_id, state.exchange)
        BOT.send_message(chat_id, f"✅ Лимит циклов: {value}")
        send_or_edit_main_menu(chat_id)
        return

    if state.awaiting_guild_input:
        with STATE_LOCK:
            state.awaiting_guild_input = False
        parsed_slugs = parse_guild_links(text)
        if parsed_slugs:
            with STATE_LOCK:
                state.exchange.excluded_guild_slugs = parsed_slugs
                save_exchange_settings(chat_id, state.exchange)
            BOT.send_message(chat_id, f"🏰 Исключены гильдии ({len(parsed_slugs)})")
        else:
            BOT.send_message(chat_id, "❌ Не смог распознать гильдии.")
        send_or_edit_main_menu(chat_id)
        return

    if state.awaiting_cards_input:
        with STATE_LOCK:
            state.awaiting_cards_input = False
        parts = [p.strip() for p in text.replace(" ", "").split(",")]
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            mn, mx = int(parts[0]), int(parts[1])
            with STATE_LOCK:
                state.exchange.min_cards = mn
                state.exchange.max_cards = mx
                save_exchange_settings(chat_id, state.exchange)
            BOT.send_message(chat_id, f"✅ Диапазон общих карт: {mn}–{mx}")
        else:
            BOT.send_message(chat_id, "❌ Формат: <b>0, 1000</b>")
        send_or_edit_main_menu(chat_id)
        return

    send_or_edit_main_menu(chat_id)


@BOT.callback_query_handler(func=lambda c: c.data == "noop")
def on_noop(call: types.CallbackQuery) -> None:
    try:
        BOT.answer_callback_query(call.id)
    except Exception:
        pass


@BOT.callback_query_handler(func=lambda c: c.data and c.data.startswith("menu:"))
def on_menu(call: types.CallbackQuery) -> None:
    chat_id = call.message.chat.id
    state   = get_state(chat_id)
    action  = call.data.split(":", 1)[1]

    if action == "settings":
        with STATE_LOCK:
            state.exchange = load_exchange_settings(chat_id)
        try:
            BOT.edit_message_text(
                exchange_settings_text(state),
                chat_id=chat_id, message_id=call.message.message_id,
                parse_mode="HTML", reply_markup=exchange_settings_keyboard(state),
            )
        except Exception:
            pass

    elif action == "start_exchange":
        if state.exchange_running:
            try:
                BOT.answer_callback_query(call.id, "⏳ Автообмен уже запущен.")
            except Exception:
                pass
            return
        with STATE_LOCK:
            state.exchange = load_exchange_settings(chat_id)
        s = state.exchange
        if not s.remanga_token or not s.my_user_id or not s.trade_card_type_ids:
            try:
                BOT.answer_callback_query(call.id, "Заполни настройки!", show_alert=True)
            except Exception:
                pass
            return
        with STATE_LOCK:
            state.exchange_running = True
        try:
            BOT.answer_callback_query(call.id, "🚀 Запускаю автообмен…")
        except Exception:
            pass
        _run_async(perform_auto_exchange, chat_id)
        return

    try:
        BOT.answer_callback_query(call.id)
    except Exception:
        pass


@BOT.callback_query_handler(func=lambda c: c.data and c.data.startswith("exchset:"))
def on_exchange_settings_choice(call: types.CallbackQuery) -> None:
    chat_id = call.message.chat.id
    state   = get_state(chat_id)
    parts   = call.data.split(":")
    action  = parts[1]

    def _clear_awaiting() -> None:
        state.awaiting_exchange_token  = False
        state.awaiting_exchange_my_id  = False
        state.awaiting_exchange_card   = False
        state.awaiting_partner_count   = False
        state.awaiting_max_cycles      = False
        state.awaiting_guild_input     = False
        state.awaiting_cards_input     = False

    if action == "back":
        send_or_edit_main_menu(chat_id, call.message.message_id)

    elif action == "token":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_exchange_token = True
        try:
            BOT.edit_message_text(
                "🔑 <b>Токен ReManga</b>\n\nПришли свой токен.",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    elif action == "my_id":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_exchange_my_id = True
        try:
            BOT.edit_message_text(
                "🆔 <b>Твой id</b>\n\nПришли свой id.",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    elif action == "card":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_exchange_card = True
        try:
            BOT.edit_message_text(
                "🃏 <b>Мои карты для обмена</b>\n\n"
                "Пришли ссылку на карту (или несколько ссылок, каждую с новой строки), "
                "которую готов отдавать в каждом обмене.",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    elif action == "rank":
        rank = parts[2].upper().strip() if len(parts) > 2 else ""
        if rank in RANK_ORDER:
            with STATE_LOCK:
                state.exchange.partner_rank  = rank
                state.exchange.partner_reqs  = {rank: state.exchange.partner_count}
                save_exchange_settings(chat_id, state.exchange)
            redraw_settings(chat_id, call.message.message_id, state)
        try:
            BOT.answer_callback_query(call.id, f"✅ Ранг получателя {rank}")
        except Exception:
            pass
        return

    elif action == "count":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_partner_count = True
        try:
            BOT.edit_message_text(
                "📥 <b>Количество карт получателя</b>\n\n"
                "Сколько карт выбранного ранга должен отдать получатель?\n"
                "<i>Либо укажи сразу несколько рангов:</i>\n<code>S:1\nA:2</code>",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    elif action == "cycles":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_max_cycles = True
        try:
            BOT.edit_message_text(
                f"🔄 <b>Лимит обменов за запуск</b>\n\n"
                f"Сколько успешных обменов делать за один запуск (макс. {HARD_MAX_CYCLES})?",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    elif action == "guild":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_guild_input = True
        try:
            BOT.edit_message_text(
                "🏰 <b>Исключить гильдии</b>\n\nПришли ссылки на гильдию, каждую с новой строки.",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    elif action == "cards":
        with STATE_LOCK:
            _clear_awaiting()
            state.awaiting_cards_input = True
        try:
            BOT.edit_message_text(
                "🃏 <b>Диапазон общего количества карт</b>\n\n"
                "Введи диапазон в формате <code>мин, макс</code>, например <code>0, 1000</code>.",
                chat_id=chat_id, message_id=call.message.message_id, parse_mode="HTML",
            )
        except Exception:
            pass

    try:
        BOT.answer_callback_query(call.id)
    except Exception:
        pass


# ──────────────────────────────────────────────────────────────────────────────
# Запуск
# ──────────────────────────────────────────────────────────────────────────────

def main() -> None:
    log.info("Cards loaded: %s", pool_summary())
    log.info("Bot started (log level: %s)", LOG_LEVEL)
    while True:
        try:
            BOT.infinity_polling(skip_pending=True, timeout=20, long_polling_timeout=20)
            break
        except KeyboardInterrupt:
            raise
        except Exception as exc:
            log.exception("Polling crashed: %s", exc)
            time.sleep(3)


if __name__ == "__main__":
    main()
