"""GeckoTerminal (free, no key): the day's most-traded pump.fun tokens, for the current-meta
signal (engine/meta.py). Pools on the pump.fun bonding curve and on PumpSwap, sorted by 24 h
volume; a token with several pools counts once, with their volumes summed."""

from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass

import httpx
import structlog

from tokensage.net.breaker import breaker

log = structlog.get_logger("geckoterminal")
BASE = "https://api.geckoterminal.com/api/v2"
# Quote and base-side majors that are never a meme's subject (a SOL/USDC pool on a pump dex)
_SKIP_MINTS = {
    "So11111111111111111111111111111111111111112",  # wrapped SOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
}


@dataclass
class TopToken:
    mint: str
    name: str
    symbol: str
    volume_usd: float  # 24 h, summed over its pools
    dex: str  # the dex of its busiest pool


async def top_pools(http: httpx.AsyncClient, dex: str, page: int = 1) -> list[TopToken] | None:
    """One page (20 pools) of a dex's pools by 24 h volume, as base tokens. None on failure."""
    src = "geckoterminal"
    if not breaker.allow(src):
        return None
    try:
        r = await http.get(
            f"{BASE}/networks/solana/dexes/{dex}/pools",
            params={"sort": "h24_volume_usd_desc", "page": page, "include": "base_token"},
            headers={"Accept": "application/json"},
            timeout=20.0,
        )
    except httpx.HTTPError as e:
        breaker.failure(src)
        log.info("geckoterminal.error", error=str(e)[:120])
        return None
    if r.status_code != 200:
        if r.status_code != 429:  # rate limited: back off, but the source is fine
            breaker.failure(src)
        log.info("geckoterminal.status", status=r.status_code, dex=dex)
        return None
    breaker.success(src)
    try:
        doc = r.json()
    except ValueError:
        return None
    if not isinstance(doc, dict):
        log.info("geckoterminal.bad_body", dex=dex, type=type(doc).__name__)
        return None
    included = doc.get("included")
    tokens: dict[str, dict] = {}
    for i in included if isinstance(included, list) else []:
        if isinstance(i, dict) and i.get("type") == "token":
            attrs = i.get("attributes")
            tokens[str(i.get("id"))] = attrs if isinstance(attrs, dict) else {}
    out: list[TopToken] = []
    pools = doc.get("data")
    for pool in pools if isinstance(pools, list) else []:
        try:
            base_id = pool["relationships"]["base_token"]["data"]["id"]
            vol = float(pool["attributes"]["volume_usd"]["h24"] or 0)
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        t = tokens.get(str(base_id)) or {}
        mint = str(t.get("address") or str(base_id).removeprefix("solana_"))
        if not mint or mint in _SKIP_MINTS:
            continue
        out.append(
            TopToken(
                mint=mint,
                name=str(t.get("name") or "")[:120],
                symbol=str(t.get("symbol") or "").upper()[:20],
                volume_usd=vol,
                dex=dex,
            )
        )
    return out


def merge_top(pages: list[list[TopToken]], count: int) -> list[TopToken]:
    """One row per token (volumes of its pools summed), the `count` busiest first."""
    by_mint: dict[str, TopToken] = {}
    best: dict[str, float] = {}
    for page in pages:
        for t in page:
            cur = by_mint.get(t.mint)
            if cur is None:
                by_mint[t.mint] = TopToken(t.mint, t.name, t.symbol, t.volume_usd, t.dex)
                best[t.mint] = t.volume_usd
                continue
            cur.volume_usd += t.volume_usd
            if t.volume_usd > best[t.mint]:
                best[t.mint], cur.dex = t.volume_usd, t.dex
            cur.name = cur.name or t.name
            cur.symbol = cur.symbol or t.symbol
    return sorted(by_mint.values(), key=lambda t: -t.volume_usd)[:count]


async def top_tokens(
    http: httpx.AsyncClient, dexes: list[str], pages: int, count: int, pause_s: float = 6.0
) -> list[TopToken] | None:
    """The `count` most-traded tokens over the given dexes. None when no page came back
    (so the caller keeps yesterday's list instead of storing an empty day)."""
    got: list[list[TopToken]] = []
    for dex in dexes:
        for page in range(1, pages + 1):
            res = await top_pools(http, dex, page)
            if res is not None:
                got.append(res)
            await asyncio.sleep(pause_s)  # free tier: a few requests per minute
    if not got:
        return None
    return merge_top(got, count)


# ----------------------------------------------------------------- story heat (rules 0.34.0)


@dataclass
class PoolQuote:
    """A pool's base token and how it trades now (search results)."""

    pool: str
    mint: str
    name: str
    symbol: str
    mcap_usd: float | None  # market cap, else fully diluted value
    change_5m_pct: float | None
    change_1h_pct: float | None
    volume_5m_usd: float
    volume_1h_usd: float
    created_at: str | None
    dex: str | None = None  # GeckoTerminal's dex id ("pump-fun", "pumpswap", "raydium", ...)


class RateLimited(Exception):
    """GeckoTerminal said 429, or this process already spent its share of the minute."""


# The free tier allows about 30 calls a minute per IP; the story-heat lookups keep under
# this many in any 60 s so the daily top-volume pull still gets through. From Render's egress
# the real allowance is far lower: at 20 a minute 58% of calls came back 429 (audit 2026-10-17).
# 5 since 2026-10-29 (was 10): see now.py HEAT_TTL. The egress's allowance is shared with every
# other Render service in the region, so what is left for us moves without notice.
HEAT_CALLS_PER_MIN = 5
# After a 429 no call goes out until this passes (Retry-After, else COOLDOWN_S): the next lookup
# used to call again at once and draw another 429. Each 429 in a row doubles it, up to
# COOLDOWN_MAX_S: at a flat 60 s, 85% of calls still came back 429 on 2026-10-29. An answered
# call takes ANSWER_STEP of one refusal back off, not the whole count: production alternates one
# answer and one refusal, so clearing the count on any answer kept the pause at 60-120 s and 559
# of 1,548 calls a day were still 429s (program audit 2026-11-28, TS-4). At a quarter, the pause
# keeps growing until fewer than one call in five is refused.
COOLDOWN_S = 60.0
COOLDOWN_MAX_S = 600.0
ANSWER_STEP = 0.25
# Inside that minute the calls are spaced, not sent in a burst: ten at once drew 429s together
# from the shared egress, and each 429 then paused every lookup for COOLDOWN_S (2026-10-27
# audit TS-5: 40.8% of 9,542 calls failed). A cell-rate gate: one call per MIN_GAP_S, with
# HEAT_BURST let through back to back so a search and its leader's peak still pair up. A call
# whose turn is under MAX_WAIT_S away waits for it; a later one is RateLimited, as when over
# the minute's budget.
MIN_GAP_S = 60.0 / HEAT_CALLS_PER_MIN
HEAT_BURST = 2
MAX_WAIT_S = 2.0
_calls: list[float] = []
_cooldown_until = 0.0
_next_at = 0.0  # when the gate's schedule is next free (monotonic)
_refusals = 0.0  # 429s met, less ANSWER_STEP for each answered call since (never under 0)


def _start_cooldown(retry_after: str | None) -> None:
    global _cooldown_until, _refusals
    _refusals += 1
    try:
        wait = float(retry_after) if retry_after else COOLDOWN_S
    except ValueError:
        wait = COOLDOWN_S
    wait = max(wait, COOLDOWN_S * 2 ** min(_refusals - 1, 10))
    _cooldown_until = time.monotonic() + min(max(wait, 1.0), COOLDOWN_MAX_S)


async def _spend() -> None:
    global _next_at
    now = time.monotonic()
    if now < _cooldown_until:
        raise RateLimited("cooling down after a 429")
    while _calls and now - _calls[0] >= 60:
        _calls.pop(0)
    if len(_calls) >= HEAT_CALLS_PER_MIN:
        raise RateLimited("story-heat budget spent for this minute")
    # the gate: this call's turn comes once the schedule, less the burst allowance, has passed
    turn = max(now, _next_at - (HEAT_BURST - 1) * MIN_GAP_S)
    wait = turn - now
    if wait > MAX_WAIT_S:
        raise RateLimited("story-heat calls are spaced out; none free in time")
    _next_at = max(_next_at, now) + MIN_GAP_S
    _calls.append(turn)
    if wait > 0:
        await asyncio.sleep(wait)


async def _get(http: httpx.AsyncClient, path: str, params: dict) -> dict | None:
    """One budgeted GET. None on failure; RateLimited when over budget or on 429."""
    src = "geckoterminal"
    if not breaker.allow(src):
        return None
    await _spend()
    try:
        r = await http.get(
            f"{BASE}{path}", params=params, headers={"Accept": "application/json"}, timeout=10.0
        )
    except httpx.HTTPError as e:
        breaker.failure(src)
        log.info("geckoterminal.error", error=str(e)[:120])
        return None
    if r.status_code == 429:
        _start_cooldown(r.headers.get("retry-after"))
        raise RateLimited("429")
    if r.status_code != 200:
        if r.status_code != 404:
            breaker.failure(src)
        log.info("geckoterminal.status", status=r.status_code, path=path[:60])
        return None
    global _refusals
    _refusals = max(0.0, _refusals - ANSWER_STEP)
    breaker.success(src)
    try:
        doc = r.json()
    except ValueError:
        return None
    return doc if isinstance(doc, dict) else None


def _num(v: object) -> float | None:
    try:
        f = float(v)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def parse_pools(doc: dict) -> list[PoolQuote]:
    tokens: dict[str, dict] = {}
    included = doc.get("included")
    for i in included if isinstance(included, list) else []:
        if isinstance(i, dict) and i.get("type") == "token":
            attrs = i.get("attributes")
            tokens[str(i.get("id"))] = attrs if isinstance(attrs, dict) else {}
    out: list[PoolQuote] = []
    data = doc.get("data")
    for pool in data if isinstance(data, list) else []:
        try:
            a = pool["attributes"]
            base_id = str(pool["relationships"]["base_token"]["data"]["id"])
        except (KeyError, TypeError):
            continue
        try:
            dex = str(pool["relationships"]["dex"]["data"]["id"])
        except (KeyError, TypeError):
            dex = None
        if not isinstance(a, dict):
            continue
        t = tokens.get(base_id) or {}
        mint = str(t.get("address") or base_id.removeprefix("solana_"))
        if not mint or mint in _SKIP_MINTS:
            continue
        raw_chg, raw_vol = a.get("price_change_percentage"), a.get("volume_usd")
        chg: dict = raw_chg if isinstance(raw_chg, dict) else {}
        vol: dict = raw_vol if isinstance(raw_vol, dict) else {}
        created = a.get("pool_created_at")
        out.append(
            PoolQuote(
                pool=str(a.get("address") or ""),
                mint=mint,
                name=str(t.get("name") or a.get("name") or "")[:120],
                symbol=str(t.get("symbol") or "").upper()[:20],
                mcap_usd=_num(a.get("market_cap_usd")) or _num(a.get("fdv_usd")),
                change_5m_pct=_num(chg.get("m5")),
                change_1h_pct=_num(chg.get("h1")),
                volume_5m_usd=_num(vol.get("m5")) or 0.0,
                volume_1h_usd=_num(vol.get("h1")) or 0.0,
                created_at=created if isinstance(created, str) else None,
                dex=dex,
            )
        )
    return out


async def search_pools(http: httpx.AsyncClient, query: str) -> list[PoolQuote] | None:
    """Solana pools whose token matches the query, as GeckoTerminal ranks them (one page,
    20 pools). None on failure; raises RateLimited."""
    doc = await _get(
        http,
        "/search/pools",
        {"query": query[:80], "network": "solana", "include": "base_token", "page": 1},
    )
    return None if doc is None else parse_pools(doc)


@dataclass
class Peak:
    minutes_ago: int  # since the highest 15-minute high of the last 24 h
    from_peak_pct: float  # the latest close against that high, <= 0


def parse_peak(doc: dict, now_s: float) -> Peak | None:
    try:
        rows = doc["data"]["attributes"]["ohlcv_list"]
    except (KeyError, TypeError):
        return None
    best: tuple[float, float] | None = None  # (high, ts)
    last: tuple[float, float] | None = None  # (ts, close)
    for r in rows if isinstance(rows, list) else []:
        try:
            ts, high, close = float(r[0]), float(r[2]), float(r[4])
        except (TypeError, ValueError, IndexError):
            continue
        if best is None or high > best[0]:
            best = (high, ts)
        if last is None or ts > last[0]:
            last = (ts, close)
    if best is None or last is None or best[0] <= 0:
        return None
    return Peak(
        minutes_ago=max(int((now_s - best[1]) / 60), 0),
        from_peak_pct=round((last[1] / best[0] - 1) * 100, 1),
    )


async def pool_peak(http: httpx.AsyncClient, pool: str) -> Peak | None:
    """When the pool's price peaked in the last 24 h (15-minute candles). None on failure;
    raises RateLimited."""
    doc = await _get(
        http,
        f"/networks/solana/pools/{pool}/ohlcv/minute",
        {"aggregate": 15, "limit": 96, "currency": "usd", "token": "base"},
    )
    return None if doc is None else parse_peak(doc, time.time())
