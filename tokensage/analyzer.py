"""The analyzer entry point the worker calls per job.

Phase 3: resolve the CA on-chain, fetch metadata + image, gather database context (same-name
tokens, X link reuse, creator history, image-hash candidates), run the basic-depth engine
(guide §5), and persist a full Analysis. `full`-depth extras (OCR, X fetch, trends) are Phase 4.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import structlog

from tokensage import cpu, fulldepth, gazetteer_db, queue, recall
from tokensage import now as now_refresh
from tokensage.api.schemas import (
    Analysis,
    Category,
    CopyOf,
    Evidence,
    Flag,
    ImageInfo,
    ImageLabel,
    Lineage,
    Market,
    NearDuplicate,
    OriginalMarket,
    Pair,
    PairReferent,
    RawFields,
    Referent,
    ReferentKind,
    ReferentWave,
    Severity,
    StoryHeat,
    Versions,
    XAccount,
    XAuthor,
    XEngagement,
    XInfo,
    XLinkAccount,
    XMatchField,
    XMatchImage,
    XMatchReferent,
    XMedia,
    XQuoted,
    XRef,
)
from tokensage.api.schemas import (
    CreatorFee as CreatorFeeOut,
)
from tokensage.api.schemas import (
    Normalized as NormalizedOut,
)
from tokensage.api.schemas import (
    Trend as TrendOut,
)
from tokensage.api.schemas import (
    TrendSource as TrendSourceOut,
)
from tokensage.api.schemas import (
    TrendTerm as TrendTermOut,
)
from tokensage.api.schemas import (
    XMatch as XMatchOut,
)
from tokensage.config import Settings
from tokensage.engine import (
    embed,
    meta,
    ocr,
    pairing,
    trends,
    vision,
    wikilookup,
    xmatch,
    xsignals,
)
from tokensage.engine import image as image_stage
from tokensage.engine import lineage as lineage_stage
from tokensage.engine.context import Normalized, ReferentCandidate
from tokensage.engine.knowledge import KnownCoin, load_knowledge
from tokensage.engine.meta import MetaCounts, MetaWord, TopVolume
from tokensage.engine.pipeline import (
    RULES_VERSION,
    DbContext,
    EngineInput,
    EngineOutput,
    PriorRead,
    SameNameToken,
    run_basic,
    run_full,
)
from tokensage.engine.xref import parse_x_ref, snowflake_time
from tokensage.net import metrics
from tokensage.resolve import metadata as md
from tokensage.resolve import pair as pair_lookup
from tokensage.resolve.fees import creator_fee_to_dict
from tokensage.resolve.resolver import Resolved, ResolveError, curves_now, resolve
from tokensage.resolve.rpc import RpcError, SolanaRpc
from tokensage.sources import bluesky, gnews, lookups, wikipedia
from tokensage.sources.x import TweetData
from tokensage.versions import TREND_INPUTS_KEY

log = structlog.get_logger("analyzer")


@dataclass
class JobProgress:
    """What a running analysis is doing, for the worker that runs it: the stage it is in (named
    when the worker stops it at job_max_s) and, once done, how long each stage took (stored on
    the job, summarised by GET /admin/v1/queue). The worker creates one per job and sets it in
    job_progress before starting the job's task, so the task sees the same object."""

    stage: str = ""
    timing: dict[str, int] | None = None


job_progress: ContextVar[JobProgress | None] = ContextVar("job_progress", default=None)


def _stage(name: str) -> None:
    p = job_progress.get()
    if p is not None:
        p.stage = name


# How long a read waits for a second pool connection before running its reference queries on
# its own connection instead. The pool holds concurrency + 6; waiting with no limit held the
# job's own connection while the pool was busy (2026-10-26 slot audit).
EXTRA_CONN_WAIT_S = 5.0


_REFERENT_KINDS: dict[str, ReferentKind] = {
    "famous_animal": "famous_animal",
    "meme": "meme",
    "person": "person",
    "coin": "coin",
    "event": "event",
    "concept": "concept",
    "place": "place",
    "other": "other",
    "animal": "animal",
    "media": "media",
    "project": "project",
    "object": "object",
    "organization": "organization",
}
_SEVERITIES: dict[str, Severity] = {"info": "info", "warn": "warn", "high": "high"}

LEXICON_VERSION = load_knowledge().versions.get("lexicon", "unknown")
__all__ = [
    "RULES_VERSION",
    "LEXICON_VERSION",
    "AnalyzeFailed",
    "Context",
    "RetryRescheduled",
    "analyze",
]


class AnalyzeFailed(Exception):
    """Definitive failure with a machine-readable code (maps to an API error)."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class Context:
    """Shared clients for one worker process."""

    settings: Settings
    http: httpx.AsyncClient
    rpc: SolanaRpc | None

    @classmethod
    def create(cls, settings: Settings) -> Context:
        http = httpx.AsyncClient(
            headers={"User-Agent": settings.http_user_agent},
            # never through an env proxy: it would resolve hosts past safe_fetch's IP checks
            trust_env=False,
            timeout=httpx.Timeout(
                connect=settings.fetch_connect_timeout_s,
                read=settings.fetch_total_timeout_s,
                write=settings.fetch_connect_timeout_s,
                pool=settings.fetch_connect_timeout_s,
            ),
            follow_redirects=False,
            # the transport meters every upstream call for the admin panel; the pool limits
            # live on it, since httpx ignores `limits` when a transport is passed. Sized when
            # the worker ran 8 slots that each hedge up to 4 IPFS gateways (or fetch 4 X images)
            # plus a trend poll; WORKER_CONCURRENCY is 12 now, on the same 64, and the pool has
            # timed out twice since (audit 2026-11-28, TS-3: the leak is not found, so the size
            # is left alone). With 20, hung gateways queued the hedges behind the pool and doubled
            # fetch latency. Idle connections live 30 s, not httpx's 5 s: at ~700 analyses/h the gap
            # between calls to one host averages ~5 s, so a third of calls paid a new handshake
            transport=metrics.MeteredTransport(
                limits=httpx.Limits(
                    max_connections=64, max_keepalive_connections=32, keepalive_expiry=30.0
                )
            ),
        )
        metrics.meter.configure(
            rpc_url=settings.solana_rpc_url,
            ipfs_gateways=settings.ipfs_gateway_list,
            costs=settings.helius_credit_costs,
        )
        rpc = SolanaRpc(settings.solana_rpc_url, http) if settings.solana_rpc_url else None
        return cls(settings=settings, http=http, rpc=rpc)

    def http_pool(self) -> object | None:
        """The shared client's connection pool (httpcore's), for metrics.PoolGauge; None on a
        client built another way (a test's mock transport)."""
        transport = getattr(self.http, "_transport", None)
        return getattr(getattr(transport, "inner", None), "_pool", None)

    async def close(self) -> None:
        await self.http.aclose()


# ----------------------------------------------------------------- X link (free part)


def _x_info(twitter: str | None, token_created: datetime | None) -> XInfo | None:
    ref = parse_x_ref(twitter)
    if ref["kind"] == "empty":
        return None
    xr = XRef(
        kind=ref["kind"],
        tweet_id=ref.get("tweet_id"),
        community_id=ref.get("community_id"),
        url_handle=ref.get("url_handle"),
        handle=ref.get("handle"),
        user_id=ref.get("user_id"),
        query=ref.get("query"),
        url=ref.get("url"),
    )
    obj_time = None
    obj_id = ref.get("tweet_id") or ref.get("community_id")
    if obj_id:
        try:
            obj_time = snowflake_time(obj_id)
        except (ValueError, OverflowError, OSError):
            obj_time = None
    predates = None
    if obj_time and token_created:
        predates = int((token_created - obj_time).total_seconds())
    return XInfo(
        ref=xr,
        object_time=obj_time,
        predates_token_by_s=predates,
        relation="search_only" if ref["kind"] == "search" else None,
        status="not_fetched" if ref["kind"] in ("tweet", "profile", "community") else "none",
    )


async def _x_reuse(
    conn: asyncpg.Connection, x: XInfo, mint: str, created_at: datetime | None
) -> tuple[int, int | None, datetime | None]:
    """Other analysed tokens linking the same post/profile/community: how many, this coin's
    place among them all by launch time (1 = the first), and when the first one launched.
    Rank and first launch are None when this coin's own launch time is unknown."""
    if x.ref.kind not in ("tweet", "profile", "community"):
        return 0, None, None
    if created_at is not None and created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=UTC)
    if x.ref.tweet_id:
        where, key = "x.tweet_id=$1", x.ref.tweet_id
    elif x.ref.community_id:
        where, key = "x.community_id=$1", x.ref.community_id
    elif x.ref.handle:
        where, key = "lower(x.handle)=lower($1)", x.ref.handle
    else:
        return 0, None, None
    row = await conn.fetchrow(
        f"""select count(*) as n,
                  count(*) filter (where t.created_at < $3) as earlier,
                  min(t.created_at) as first_at
           from x_ref x left join token t on t.mint = x.mint
           where {where} and x.mint<>$2""",
        key,
        mint,
        created_at,
    )
    n = int(row["n"]) if row else 0
    if created_at is None or row is None:
        return n, None, None
    first = row["first_at"]
    return n, int(row["earlier"]) + 1, min(first, created_at) if first is not None else created_at


# ----------------------------------------------------------------- database context


EXT_LOOKUP_SKIP_DB_NAMESAKES = 50


def _ext_lookups_allowed(term: str) -> bool:
    """The breaker allows a DexScreener search, or the memo already has this term's answer:
    an open breaker gates only the network call, never a cached answer (audit 2026-10-23
    TS-4: reads during the 120 s cooldown lost their external namesakes)."""
    from tokensage.net.breaker import breaker

    return breaker.allow("dexscreener_search") or lookups.dexscreener_search_fresh(term)


async def _external_namesakes(
    http: httpx.AsyncClient, ticker: str | None, name_compact: str
) -> list[SameNameToken]:
    """Best-effort same-name coins from DexScreener search; never raises. (pump.fun's
    /coins/search was asked too until its route went away: 404 since 2026-10-17.)"""
    if not _ext_lookups_allowed(ticker or name_compact):
        return []
    try:
        # shared per term for 10 min (user ask 2026-10-23: API audit): see lookups.search_memo
        ext = await lookups.dexscreener_search_cached(http, ticker or name_compact)
        return lookups.filter_same_name(ext, ticker, name_compact)
    except Exception as e:  # noqa: BLE001 - lookups are optional
        log.info("lookups.failed", error=str(e)[:120])
        return []


async def _fetch_same_name_rows(
    conn: asyncpg.Connection,
    r: Resolved,
    ticker: str | None,
    name_compact: str,
    copycat_window_days: int,
    window_hours: int,
) -> list[asyncpg.Record]:
    return await conn.fetch(
        """select mint, name, symbol, created_at from (
             select mint, name, symbol, created_at from token
             where mint<>$1 and (($2 <> '' and upper(symbol)=$2) or ($3 <> '' and
                   regexp_replace(lower(coalesce(name,'')), '[^a-z0-9]', '', 'g') = $3))
               and created_at >= coalesce($4, now()) - make_interval(days => $5)
               and created_at <= coalesce($4, now())
             order by created_at limit 50
           ) before
           union all
           select mint, name, symbol, created_at from token
           where mint<>$1 and (($2 <> '' and upper(symbol)=$2) or ($3 <> '' and
                 regexp_replace(lower(coalesce(name,'')), '[^a-z0-9]', '', 'g') = $3))
             and created_at >= coalesce($4, now()) - make_interval(hours => $6)
             and created_at <= coalesce($4, now()) + make_interval(hours => $6)
           order by created_at limit 2000""",
        r.mint,
        (ticker or "").upper(),
        name_compact,
        r.created_at,
        copycat_window_days,
        window_hours,
    )


async def _fetch_top_volume_rows(
    conn: asyncpg.Connection, created_at: datetime | None
) -> list[asyncpg.Record]:
    return await conn.fetch(
        """select rank, mint, name, symbol, volume_usd from top_volume
           where day = (select max(day) from top_volume
                        where day between coalesce($1, now())::date - 1
                                      and coalesce($1, now())::date + 1)
           order by rank""",
        created_at,
    )


async def _awaited_namesakes(task: asyncio.Task[list[SameNameToken]]) -> list[SameNameToken]:
    """The external name search's hits; none when we cancelled it as not needed. A cancel of
    this job itself (heartbeat lost the lease, shutdown) arrives here too while it waits, and
    must go on up: swallowed, the job wrote its analysis after another worker had claimed it."""
    try:
        return await task
    except asyncio.CancelledError:
        current = asyncio.current_task()
        if current is not None and current.cancelling():
            raise
        return []


async def _prefetch_db_reads(
    pool: asyncpg.Pool | None,
    main: asyncpg.Connection,
    ctx: Context,
    r: Resolved,
    x: XInfo | None,
    ticker: str | None,
    name_compact: str,
    meta_words: list[str] | None,
    meta_cfg: dict[str, int],
) -> tuple[
    tuple[int, int | None, datetime | None],
    int | None,
    list[asyncpg.Record],
    MetaCounts | None,
    list[asyncpg.Record],
    Any,
    list[KnownCoin],
    list[image_stage.Candidate],
]:
    """Independent SELECTs on one or two extra pool connections when a pool is available."""

    async def names_and_market(
        c: asyncpg.Connection,
    ) -> tuple[
        tuple[int, int | None, datetime | None],
        int | None,
        list[asyncpg.Record],
        list[asyncpg.Record],
    ]:
        if x is not None:
            x_reuse = await _x_reuse(c, x, r.mint, r.created_at)
        else:
            x_reuse = (0, None, None)
        creator_count: int | None = None
        if r.creator:
            creator_count = await c.fetchval(
                "select count(*) from token where creator=$1 and mint<>$2", r.creator, r.mint
            )
        same_rows: list[asyncpg.Record] = []
        if ticker or name_compact:
            same_rows = await _fetch_same_name_rows(
                c,
                r,
                ticker,
                name_compact,
                ctx.settings.copycat_window_days,
                meta_cfg["window_hours"],
            )
        top_rows = await _fetch_top_volume_rows(c, r.created_at)
        return x_reuse, creator_count, same_rows, top_rows

    async def reference_data(
        c: asyncpg.Connection,
    ) -> tuple[
        MetaCounts | None,
        Any,
        list[KnownCoin],
        list[image_stage.Candidate],
    ]:
        meta_counts = await _meta_counts(c, r, meta_words, **meta_cfg) if meta_words else None
        gazetteer = await gazetteer_db.current(c)
        coins, logos = await _known_coins(c)
        return meta_counts, gazetteer, coins, logos

    if pool is None:
        x_reuse, creator_count, same_rows, top_rows = await names_and_market(main)
        meta_counts, gazetteer, coins, logos = await reference_data(main)
    else:
        # One extra connection only: the worker already holds `main` from the pool; two
        # workers with two extras each would exceed the default max_size and deadlock.
        # Both finish before either error is raised: `main` is the job's own connection, and
        # a query still running on it made the worker's queue.fail() hit "another operation
        # is in progress", leaving the job `running` until its lease ran out (and the pool
        # took `extra` back mid-query the other way round).
        try:
            async with pool.acquire(timeout=EXTRA_CONN_WAIT_S) as extra:
                names, refs = await asyncio.gather(
                    names_and_market(main), reference_data(extra), return_exceptions=True
                )
        except TimeoutError:
            # no second connection within the wait (gather itself returns its exceptions)
            log.info("analysis.extra_connection_unavailable", wait_s=EXTRA_CONN_WAIT_S)
            x_reuse, creator_count, same_rows, top_rows = await names_and_market(main)
            meta_counts, gazetteer, coins, logos = await reference_data(main)
            return x_reuse, creator_count, same_rows, meta_counts, top_rows, gazetteer, coins, logos
        if isinstance(names, BaseException):
            raise names
        if isinstance(refs, BaseException):
            raise refs
        x_reuse, creator_count, same_rows, top_rows = names
        meta_counts, gazetteer, coins, logos = refs
    return x_reuse, creator_count, same_rows, meta_counts, top_rows, gazetteer, coins, logos


# One gate per event loop (tests run many; the worker one). Sized by db_context_concurrency.
_db_gate: tuple[asyncio.AbstractEventLoop, int, asyncio.Semaphore] | None = None


def _db_context_gate(limit: int) -> asyncio.Semaphore:
    global _db_gate  # noqa: PLW0603 - one semaphore per loop, sized by the settings
    loop = asyncio.get_running_loop()
    if _db_gate is None or _db_gate[0] is not loop or _db_gate[1] != limit:
        _db_gate = (loop, limit, asyncio.Semaphore(max(1, limit)))
    return _db_gate[2]


async def _db_context(
    conn: asyncpg.Connection,
    ctx: Context,
    r: Resolved,
    m: md.Metadata | None,
    x: XInfo | None,
    ticker: str | None,
    name_compact: str,
    meta_words: list[str] | None = None,
    logo: image_stage.ImageFeatures | None = None,
    normalized: Normalized | None = None,
    logo_hash_task: asyncio.Task[image_stage.ImageResult] | None = None,
    pool: asyncpg.Pool | None = None,
) -> DbContext:
    # The external searches only need the name and ticker: they run while the database
    # queries below do, instead of adding their round trip after them.
    ext_task = (
        asyncio.create_task(_external_namesakes(ctx.http, ticker, name_compact))
        if (ticker or name_compact) and _ext_lookups_allowed(ticker or name_compact)
        else None
    )
    try:
        # At most db_context_concurrency analyses query the token tables at once; the rest wait
        # here, holding no extra connection, while their external searches above still run.
        queued_at = time.perf_counter()
        async with _db_context_gate(ctx.settings.db_context_concurrency):
            waited_s = time.perf_counter() - queued_at
            if waited_s >= 5:
                log.info("analysis.db_context_waited", mint=r.mint, wait_s=round(waited_s, 1))
            dbc = await _db_context_queries(
                conn,
                ctx,
                r,
                x,
                ticker,
                name_compact,
                meta_words,
                logo,
                ext_task,
                normalized,
                logo_hash_task,
                pool,
            )
            dbc.db_wait_ms = int(waited_s * 1000)
            return dbc
    finally:
        if ext_task is not None and not ext_task.done():
            ext_task.cancel()


async def _db_context_queries(
    conn: asyncpg.Connection,
    ctx: Context,
    r: Resolved,
    x: XInfo | None,
    ticker: str | None,
    name_compact: str,
    meta_words: list[str] | None,
    logo: image_stage.ImageFeatures | None,
    ext_task: asyncio.Task[list[SameNameToken]] | None,
    normalized: Normalized | None = None,
    logo_hash_task: asyncio.Task[image_stage.ImageResult] | None = None,
    pool: asyncpg.Pool | None = None,
) -> DbContext:
    dbc = DbContext()
    dbc.copycat_window_days = ctx.settings.copycat_window_days
    meta_cfg = {
        "window_hours": int(load_knowledge().meta.get("window_hours", 24)),
        "history_days": int(load_knowledge().meta.get("history_days", 90)),
    }
    (
        x_reuse,
        creator_count,
        same_rows,
        meta_counts,
        top_rows,
        gazetteer,
        coins,
        logos,
    ) = await _prefetch_db_reads(pool, conn, ctx, r, x, ticker, name_compact, meta_words, meta_cfg)
    dbc.x_reuse_count, dbc.x_reuse_rank, dbc.x_reuse_first_at = x_reuse
    if creator_count is not None:
        dbc.creator_token_count = creator_count
    if same_rows:
        dbc.same_name = list(
            {
                x_["mint"]: SameNameToken(
                    x_["mint"], x_["name"], x_["symbol"], x_["created_at"], "db"
                )
                for x_ in same_rows
            }.values()
        )
    if meta_counts is not None:
        dbc.meta_counts = meta_counts
    dbc.top_volume = [
        TopVolume(
            row["rank"],
            row["mint"],
            row["name"] or "",
            row["symbol"] or "",
            row["volume_usd"] or 0.0,
        )
        for row in top_rows
    ]
    dbc.gazetteer = gazetteer
    dbc.extra_coins = list(coins)
    dbc.image_candidates.extend(logos)
    # Logos of tokens launched before this one (within the logo scan window) that are
    # near-duplicates of its own, plain or mirrored. Postgres does the Hamming filter, so
    # only matches come back, however many coins launched. The same image file (same
    # content key) is the plainest logo reuse of all and counts too.
    if logo is None and logo_hash_task is not None:
        logo = (await logo_hash_task).features
    if logo is not None:
        k = load_knowledge()
        scan_days = min(
            ctx.settings.copycat_window_days,
            int(lineage_stage.config(k).get("logo_scan_days", 7)),
        )
        window = """t.mint <> $1
             and t.created_at >= coalesce($2, now()) - make_interval(days => $3)
             and t.created_at <= coalesce($2, now())"""
        args = (
            r.mint,
            r.created_at,
            scan_days,
            logo.phash,
            logo.phash_mirror,
            int(k.scoring.get("logo_phash_edited", 14)),
        )
        # token.logo_phash (kept by triggers) narrows the window to the near matches from
        # one index (token_logo_idx) without visiting token_metadata and image per coin;
        # the join below re-checks each against the image's own hash
        near_sql = f"""select t.mint from token t
             where t.logo_phash is not null and {window}
               and least(bit_count((t.logo_phash # $4::bigint)::bit(64)),
                         bit_count((t.logo_phash # $5::bigint)::bit(64))) <= $6"""
        # as many as the join below keeps (the newest), plus the earliest: a logo reused by
        # most of the window must not send every one of its coins to the join
        near = [
            row["mint"]
            for row in await conn.fetch(
                f"{near_sql} order by t.created_at desc limit {LOGO_ROWS}", *args
            )
        ]
        if len(near) == LOGO_ROWS:
            seen = set(near)
            near += [
                row["mint"]
                for row in await conn.fetch(f"{near_sql} order by t.created_at limit 10", *args)
                if row["mint"] not in seen
            ]
        logo_sql = f"""from token t
           join token_metadata tm on tm.mint = t.mint
           join image i on i.content_key = tm.image_content_key
           where t.mint = any($7::text[]) and i.phash is not null and {window}
             and least(bit_count((i.phash # $4::bigint)::bit(64)),
                       bit_count((i.phash # $5::bigint)::bit(64))) <= $6"""
        rows = []
        if near:
            rows = await conn.fetch(
                f"""select i.content_key, i.phash, tm.mint, t.created_at, t.name, t.symbol
                    {logo_sql} order by t.created_at desc limit {LOGO_ROWS}""",
                *args,
                near,
            )
        if len(rows) == LOGO_ROWS:
            # a logo reused thousands of times: keep the recent ones (the counts) and add
            # the earliest (the original, logo_first_seen_at)
            rows = [
                *rows,
                *await conn.fetch(
                    f"""select i.content_key, i.phash, tm.mint, t.created_at, t.name, t.symbol
                        {logo_sql} order by t.created_at limit 10""",
                    *args,
                    near,
                ),
            ]
        for row in rows:
            dbc.image_candidates.append(
                image_stage.Candidate(
                    row["content_key"],
                    row["phash"],
                    mint=row["mint"],
                    created_at=row["created_at"],
                    name=row["name"],
                    symbol=row["symbol"],
                )
            )
    if ext_task is not None:
        # nothing above reads same_name: the external namesakes join it here, after ours
        if len(dbc.same_name) >= EXT_LOOKUP_SKIP_DB_NAMESAKES and not ext_task.done():
            ext_task.cancel()
        found = await _awaited_namesakes(ext_task)
        known = {t.mint for t in dbc.same_name} | {r.mint}
        dbc.same_name += [t for t in found if t.mint not in known]
    dbc.originals = await _prior_reads(
        conn,
        lineage_stage.candidate_mints(
            r.mint,
            r.created_at,
            dbc.same_name,
            [(c.mint, c.created_at) for c in dbc.image_candidates if c.mint],
            ctx.settings.copycat_window_days,
            top_mints=[
                t.mint
                for t in dbc.top_volume
                if (ticker and t.symbol.upper() == ticker.upper())
                or (name_compact and _compact(t.name) == name_compact)
            ],
            agrees=(
                (lambda nm: lineage_stage.name_agrees(normalized, nm, load_knowledge()))
                if normalized is not None
                else None
            ),
        ),
    )
    return dbc


LOGO_ROWS = 5000


# The known_coin table, materialised once per change: the knowledge cron rewrites it about
# weekly, while every read used to fetch and rebuild all of it (~1,250 rows). A signature
# query (row count, newest update, xmin sum: any insert, update or delete changes it) runs
# on every read, so a change is seen by the next read, exactly as before.
_known_cache: tuple[tuple[Any, ...], list[KnownCoin], list[image_stage.Candidate]] | None = None


async def _known_coins(
    conn: asyncpg.Connection,
) -> tuple[list[KnownCoin], list[image_stage.Candidate]]:
    global _known_cache
    row = await conn.fetchrow(
        """select count(*) n, max(updated_at) u, sum(xmin::text::bigint) x from known_coin"""
    )
    sig = (row["n"], row["u"], row["x"])
    if _known_cache and _known_cache[0] == sig:
        return _known_cache[1], _known_cache[2]
    rows = await conn.fetch(
        """select id, symbol, name, aliases, lore, categories, mint, logo_phash, source
           from known_coin"""
    )
    coins = [
        KnownCoin(
            symbol=row["symbol"],
            name=row["name"],
            aliases=tuple(row["aliases"] or []),
            chain="solana",
            lore=row["lore"] or "",
            categories=tuple(row["categories"] or []),
            referent_label=row["name"],
            referent_kind="coin",
            referent_desc=row["lore"] or "",
            source=row["source"] or "db",
            mint=row["mint"],
            logo_phash=row["logo_phash"],
        )
        for row in rows
    ]
    logos = [
        image_stage.Candidate(f"known:{c.symbol}", c.logo_phash, known_coin=c.symbol)
        for c in coins
        if c.logo_phash is not None
    ]
    _known_cache = (sig, coins, logos)
    return coins, logos


def _compact(s: str) -> str:
    return "".join(ch for ch in s.lower() if ch.isalnum())


async def _prior_reads(conn: asyncpg.Connection, mints: list[str]) -> dict[str, PriorRead]:
    """The latest stored read of each mint: what a copy of it inherits."""
    if not mints:
        return {}
    rows = await conn.fetch(
        """select distinct on (mint) mint, doc->'categories' as cats, doc->'referent' as ref
           from analysis where mint = any($1::text[]) order by mint, version desc""",
        mints,
    )
    out: dict[str, PriorRead] = {}
    for row in rows:
        cats = row["cats"] if isinstance(row["cats"], list) else []
        prior = PriorRead(
            categories=[
                (str(c["label"]), float(c["confidence"]))
                for c in cats
                if isinstance(c, dict) and "label" in c and "confidence" in c
            ]
        )
        ref = row["ref"]
        if isinstance(ref, dict) and ref.get("label"):
            prior.referent = ReferentCandidate(
                label=str(ref["label"]),
                kind=str(ref.get("kind") or "other"),
                desc=ref.get("desc"),
                source=str(ref.get("source") or "analysis"),
                score=float(ref.get("confidence") or 0.0),
                generic=bool(ref.get("generic")),
            )
        out[row["mint"]] = prior
    return out


# The current-meta counts scan every token of the last `history_days` (90 days, data/meta.yaml),
# which is most of the token table: too many pages to stay cached while the analysis table is
# written to all day, so each scan reads them from disk again (2026-10-26: the database stage
# took 30 s a read, every worker running the same count at once). The counts do not depend on
# the token, only on its launch time and the words of its name, so they are kept in process
# for a while, keyed by the launch time rounded down to a slot. Within one slot the same
# totals and the same word counts serve every token, and only one scan runs per miss. Each
# entry keeps the database time of its scan: a token whose row came after it was never counted,
# so its own row is taken off only the counts that saw it.
META_COUNTS_SLOT_S = 600
_META_COUNTS_MAX_WORDS = 20_000
_META_WORD_SCAN_LIMIT = 50  # words per scan: more than any one name has (meta max_words 6)
MetaScan = tuple[int, int, datetime]  # recent, total, the database time of the scan
_meta_cache: dict[tuple[Any, ...], tuple[float, MetaScan]] = {}
_meta_inflight: dict[tuple[Any, ...], asyncio.Future[MetaScan]] = {}


def reset_meta_counts_cache() -> None:
    _meta_cache.clear()
    _meta_inflight.clear()


def _meta_slot(created_at: datetime | None) -> datetime:
    """The launch time rounded down to a META_COUNTS_SLOT_S slot: the moment the windows are
    measured from, so tokens launched within the same slot share one set of counts."""
    at = created_at or datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    secs = int(at.timestamp()) // META_COUNTS_SLOT_S * META_COUNTS_SLOT_S
    return datetime.fromtimestamp(secs, UTC)


def _meta_cached(key: tuple[Any, ...]) -> MetaScan | None:
    hit = _meta_cache.get(key)
    if hit is None:
        return None
    if time.monotonic() - hit[0] > META_COUNTS_SLOT_S:
        _meta_cache.pop(key, None)
        return None
    return hit[1]


def _meta_store(key: tuple[Any, ...], scan: MetaScan) -> None:
    if len(_meta_cache) >= _META_COUNTS_MAX_WORDS:
        now = time.monotonic()
        for k in [k for k, v in _meta_cache.items() if now - v[0] > META_COUNTS_SLOT_S]:
            _meta_cache.pop(k, None)
        if len(_meta_cache) >= _META_COUNTS_MAX_WORDS:
            _meta_cache.clear()
    _meta_cache[key] = (time.monotonic(), scan)


async def _meta_shared(
    key: tuple[Any, ...], scan: Callable[[], Coroutine[Any, Any, MetaScan]]
) -> MetaScan:
    """The cached counts under `key`, else one `scan` shared by every caller that misses while
    it runs (the scan is the expensive part; eight copies of it at once each take longer)."""
    hit = _meta_cached(key)
    if hit is not None:
        return hit
    fut = _meta_inflight.get(key)
    if fut is not None and fut.get_loop() is asyncio.get_running_loop():
        return await asyncio.shield(fut)
    fut = asyncio.get_running_loop().create_future()
    _meta_inflight[key] = fut
    try:
        out = await scan()
    except BaseException as e:
        if not fut.done():
            fut.set_exception(e)
        raise
    finally:
        _meta_inflight.pop(key, None)
    if not fut.done():
        fut.set_result(out)
    _meta_store(key, out)
    return out


_META_BOUNDS = """t.created_at > $1::timestamptz - make_interval(days => $3)
                  and t.created_at <= $1::timestamptz + make_interval(hours => $2)"""
_META_RECENT = """t.created_at >= $1::timestamptz - make_interval(hours => $2)"""


async def _meta_counts(
    conn: asyncpg.Connection,
    r: Resolved,
    words: list[str],
    window_hours: int,
    history_days: int,
) -> MetaCounts:
    """How many token names carry each word within `window_hours` of this launch, and over
    the `history_days` before it, plus the totals: the current-meta signal's inputs. The
    counts come from the process cache when a token of the same launch slot (or carrying the
    same word) was read in the last META_COUNTS_SLOT_S; this token's own row is taken off
    afterwards, from one primary-key lookup, from each count whose scan saw it."""
    slot = _meta_slot(r.created_at)
    cfg = (slot, window_hours, history_days)

    async def scan_totals() -> MetaScan:
        started = time.monotonic()
        row = await conn.fetchrow(
            f"""select count(*) filter (where {_META_RECENT}) as recent, count(*) as total,
                       statement_timestamp() as scan_at
                from token t where {_META_BOUNDS}""",
            slot,
            window_hours,
            history_days,
        )
        log.info("meta_counts.totals_scanned", ms=int((time.monotonic() - started) * 1000))
        return int(row["recent"] or 0), int(row["total"] or 0), row["scan_at"]

    recent_total, history_total, totals_at = await _meta_shared(("meta_totals", *cfg), scan_totals)

    # the words are lowercase [a-z0-9]+ (meta.candidate_words), safe inside the regex
    counts: dict[str, MetaScan] = {}
    missing: list[str] = []
    for w in words:
        hit = _meta_cached(("meta_word", w, *cfg))
        if hit is None:
            missing.append(w)
        else:
            counts[w] = hit
    if missing:
        batch = missing[:_META_WORD_SCAN_LIMIT]
        started = time.monotonic()
        rows = await conn.fetch(
            f"""select w, count(*) filter (where {_META_RECENT}) as recent, count(*) as total,
                       statement_timestamp() as scan_at
                from unnest($4::text[]) as w
                left join token t on lower(coalesce(t.name, '')) ~ ('\\m' || w || '\\M')
                  and {_META_BOUNDS}
                group by w""",
            slot,
            window_hours,
            history_days,
            batch,
        )
        log.info(
            "meta_counts.words_scanned",
            words=len(batch),
            ms=int((time.monotonic() - started) * 1000),
        )
        found = {
            row["w"]: (int(row["recent"] or 0), int(row["total"] or 0), row["scan_at"])
            for row in rows
        }
        scanned_at = rows[0]["scan_at"] if rows else datetime.now(UTC)
        for w in batch:
            counts[w] = found.get(w, (0, 0, scanned_at))
            _meta_store(("meta_word", w, *cfg), counts[w])

    # this token's own row, when it lies inside the window: off the totals, and off each word
    # its name carries (the regex above, in Python: the words are plain [a-z0-9]+), but only
    # from the counts whose scan ran after the row was inserted (a cached scan from before it
    # never counted it)
    mine = await conn.fetchrow(
        f"""select ({_META_RECENT}) as recent, lower(coalesce(t.name, '')) as name,
                   t.first_seen_at
            from token t where t.mint = $4 and {_META_BOUNDS}""",
        slot,
        window_hours,
        history_days,
        r.mint,
    )
    if mine is not None:
        in_recent = bool(mine["recent"])
        seen = mine["first_seen_at"]
        if seen <= totals_at:
            recent_total -= in_recent
            history_total -= 1
        for w in list(counts):
            rc, tot, at = counts[w]
            if seen <= at and re.search(rf"\b{w}\b", mine["name"]):
                counts[w] = (max(0, rc - in_recent), max(0, tot - 1), at)
    return MetaCounts(
        recent_total=max(0, recent_total),
        history_total=max(0, history_total),
        words=[MetaWord(w, *counts[w][:2]) for w in words if w in counts],
    )


async def _vision_labels(
    conn: asyncpg.Connection, ctx: Context, m: md.Metadata | None, image_bytes: bytes | None
) -> vision.VisionResult | None:
    """The logo's labels (ENABLE_CLIP, full depth): cached per image and model, else run.
    A logo whose hashes and OCR came from cache has no bytes here; it is fetched once more
    so the labels can be computed and cached. None when the model or the logo is missing."""
    if m is None or not m.image_url:
        return None
    # first call loads the ONNX model from disk: keep that off the event loop
    enc = await cpu.run(vision.default_encoder, ctx.settings)
    if enc is None:
        return None
    key = m.image_content_key
    if not key:
        # the logo was never downloaded (or failed just now): nothing to label, and no image
        # row to cache labels on, so fetching it here would repeat on every read
        return None
    cached = await fulldepth.vision_cached(conn, key, vision.load_config().model)
    if cached is not None:
        return cached
    data = image_bytes
    if data is None:
        # hashes and OCR came from cache: fetch the logo once more for its labels, which are
        # cached under the coin's known content key (that image row exists)
        tmp = md.Metadata(status="ok", image_url=m.image_url)
        await md.attach_image(ctx.http, tmp, ctx.settings)
        data = tmp.image_bytes
    if not data:
        return None
    res = await vision.label_async(enc, data)
    if res.error:
        log.info("vision.failed", key=key, error=res.error)
    if not (res.error or "").startswith(vision.MODEL_ERROR):
        # an unreadable image is cached as such (no labels): the same bytes fail the same way
        await fulldepth.persist_vision(conn, key, res)
    return res


async def _persist_image(conn: asyncpg.Connection, key: str, out: EngineOutput) -> None:
    f = out.image.features
    if not f:
        return
    await conn.execute(
        """update image set phash=$2, dhash=$3, phash_mirror=$4, palette=$5, width=$6,
             height=$7, animated=$8, analyzed_at=now() where content_key=$1""",
        key,
        f.phash,
        f.dhash,
        f.phash_mirror,
        f.palette_hex,
        f.width,
        f.height,
        f.animated,
    )


async def _cached_image_features(
    conn: asyncpg.Connection, key: str
) -> image_stage.ImageFeatures | None:
    row = await conn.fetchrow("select * from image where content_key=$1 and phash is not null", key)
    if not row:
        return None
    return image_stage.ImageFeatures(
        phash=row["phash"],
        dhash=row["dhash"] or 0,
        phash_mirror=row["phash_mirror"] or row["phash"],
        width=row["width"] or 0,
        height=row["height"] or 0,
        animated=bool(row["animated"]),
        frames=1,
        palette_hex=list(row["palette"] or []),
        palette_names=[],
        format=None,
    )


# ----------------------------------------------------------------- document


def _match_out(m: xmatch.XMatch) -> XMatchOut:
    return XMatchOut(
        name=XMatchField(score=m.name.score, how=m.name.how, detail=m.name.detail),
        ticker=XMatchField(score=m.ticker.score, how=m.ticker.how, detail=m.ticker.detail),
        image=XMatchImage(
            score=m.image.score,
            best_distance=m.image.best_distance,
            media_checked=m.image.media_checked,
            detail=m.image.detail,
        ),
        referent=XMatchReferent(
            x_label=m.referent.x_label,
            x_kind=m.referent.x_kind,
            agrees=m.referent.agrees,
            confidence=m.referent.confidence,
        ),
        x_categories=[Category(label=lbl, confidence=c) for lbl, c in m.x_categories],
        fit=m.fit,
        verdict=m.verdict,  # type: ignore[arg-type]
        basis=m.basis,  # type: ignore[arg-type]
    )


def _quoted_out(q: xsignals.QuotedAssessment, token_created: datetime | None) -> XQuoted:
    status = q.status if q.status in ("ok", "deleted") else "failed"
    author = None
    if q.author_handle or q.followers is not None:
        author = XAuthor(
            handle=q.author_handle,
            user_id=q.author_id,
            name=q.author_name,
            verified_type=q.verified_type,
            followers=q.followers,
            joined=q.joined,
        )
    predates = None
    if token_created and q.created_at:
        predates = int((token_created - q.created_at).total_seconds())
    handle = q.author_handle or "i"
    return XQuoted(
        id=q.id,
        url=f"https://x.com/{handle}/status/{q.id}" if q.id else None,
        status=status,  # type: ignore[arg-type]
        author=author,
        text=q.text[:1000] if q.text else None,
        created_at=q.created_at,
        predates_token_by_s=predates,
    )


def build_document(
    r: Resolved,
    m: md.Metadata | None,
    depth: str,
    out: EngineOutput | None,
    x: XInfo | None,
    hint_use: HintUse | None = None,
    extras: ReadExtras | None = None,
) -> Analysis:
    now = datetime.now(UTC)
    ex = extras or ReadExtras()
    flags: list[Flag] = []
    caveats: list[str] = []
    evidence: list[Evidence] = []

    if not r.is_pumpfun:
        flags.append(
            Flag(
                code="non_pumpfun",
                severity="info",
                detail="no pump.fun bonding-curve account for this mint; analysed best-effort",
            )
        )
    raw = RawFields(name=r.name, symbol=r.symbol)
    image = ImageInfo(status="missing")
    meta_ok = bool(m and m.status == "ok")
    if m and meta_ok:
        raw.name = m.name or r.name
        raw.symbol = m.symbol or r.symbol
        raw.description = m.description
        raw.image_url = m.image_url
        raw.twitter = m.twitter
        raw.telegram = m.telegram
        raw.website = m.website
        if m.image_url:
            image = ImageInfo(
                status="ok" if m.image_content_key else "failed", source_url=m.image_url
            )
            if not m.image_content_key and m.image_error:
                caveats.append(f"image could not be fetched: {m.image_error}")
    else:
        reason = (m.error if m else "no uri on-chain") or "unknown"
        flags.append(
            Flag(
                code="metadata_unresolved",
                severity="info",
                detail=f"off-chain metadata unavailable ({reason}); using on-chain name/symbol",
            )
        )
        caveats.append("off-chain metadata (description, image, socials) was not available")
    if r.created_at is None:
        caveats.append("token creation time could not be determined")

    if hint_use is None or hint_use.onchain_visible:
        evidence.append(
            Evidence(
                kind="onchain",
                label="source",
                weight=0.0,
                detail=(
                    f"{r.token_program} mint; pump.fun={r.is_pumpfun}; "
                    f"on-chain metadata via {r.onchain_metadata_source}; "
                    f"created_at via {r.created_at_source or 'unknown'}"
                ),
                source="solana-rpc",
            )
        )
    if hint_use is not None:
        used = ", ".join(hint_use.fields) or "none"
        evidence.append(
            Evidence(
                kind="provenance",
                label="hints",
                weight=0.0,
                detail=(
                    f"caller-supplied hints used for: {used}"
                    + (
                        "; chain not read (RPC unavailable)"
                        if hint_use.chain_unread
                        else ""
                        if hint_use.onchain_visible
                        else "; mint not yet visible on-chain"
                    )
                ),
                source="hints:caller",
            )
        )
        if m is not None and m.origin == "hints":
            caveats.append("hints: metadata supplied by caller")
        elif "created_at" in hint_use.fields:
            caveats.append("hints: creation time supplied by caller")
        if hint_use.chain_unread:
            caveats.append(
                "partial: the chain could not be read (RPC unavailable); analysed from caller "
                "hints (market data missing)"
            )
        elif not hint_use.onchain_visible:
            caveats.append(
                "partial: mint not yet visible on-chain; analysed from caller hints "
                "(market data missing)"
            )
        caveats.extend(hint_use.notes)

    referent = None
    categories: list[Category] = []
    main_category: Category | None = None
    copy_of: list[CopyOf] = []
    lineage: Lineage | None = None
    ticker_explanation = None
    doc_trend = TrendOut()
    summary = f"{raw.name or '?'} (${raw.symbol or '?'}): resolved, but the engine did not run."
    if out is not None:
        agg = out.agg
        rr = out.referent_read
        if rr is not None:
            referent = Referent(
                label=rr.label,
                kind=_REFERENT_KINDS.get(rr.kind, "other"),
                desc=rr.desc,
                source=rr.source,
                confidence=rr.confidence,
                supported_by=rr.supported_by,
                generic=rr.generic,
                post_id=rr.post_id,
                wave=None if rr.generic else ex.wave,
            )
        categories = [
            Category(
                label=lbl,
                confidence=s,
                inputs=agg.inputs.get(lbl),
                wave_1h=ex.category_waves.get(lbl),
            )
            for lbl, s in agg.categories
        ]
        main = agg.main
        main_category = next((c for c in categories if main and c.label == main[0]), None)
        copy_of = [
            CopyOf(
                ticker=c.get("ticker"),
                name=c.get("name"),
                mint=c.get("mint"),
                signals=c["signals"],
                created_at=c.get("created_at"),
                recent=c.get("recent"),
                rank=c.get("rank"),
                rank_of=c.get("rank_of"),
                rank_window_hours=c.get("rank_window_hours"),
                original_age_s=c.get("original_age_s"),
                original_market=ex.markets.get(c.get("mint") or "") if c.get("recent") else None,
                match=c.get("match") or [],
                image_distance=c.get("image_distance"),
            )
            for c in out.copy_of
        ]
        lineage = _lineage_out(out.lineage)
        ticker_explanation = out.ticker_explanation
        for ev in out.evidence:
            evidence.append(
                Evidence(
                    kind=ev.kind,
                    label=ev.label,
                    weight=round(ev.weight, 3),
                    detail=ev.detail,
                    source=ev.source,
                    url=ev.url,
                    where=ev.where,
                )
            )
        for f in out.flags:
            flags.append(
                Flag(code=f.code, severity=_SEVERITIES.get(f.severity, "info"), detail=f.detail)
            )
        caveats.extend(out.caveats)
        summary = out.summary
        if out.ocr_lines:
            image.ocr = [ln.text for ln in out.ocr_lines]
        if out.vision is not None and out.vision.top:
            image.labels = [
                ImageLabel(label=c, score=s, model=out.vision.model) for c, s in out.vision.top
            ]
        if out.x is not None and x is not None:
            xa = out.x
            x.status = xa.status  # type: ignore[assignment]
            x.relation = xa.relation  # type: ignore[assignment]
            x.fetch_source = xa.fetch_source
            x.text = xa.text[:1000] if xa.text else None
            if xa.author_handle or xa.followers is not None:
                x.author = XAuthor(
                    handle=xa.author_handle,
                    user_id=xa.author_id,
                    name=xa.author_name,
                    verified_type=xa.verified_type,
                    followers=xa.followers,
                    joined=xa.joined,
                    username_changes=xa.username_changes,
                    as_of=xa.author_as_of,
                )
            if xa.quoted is not None:
                x.quoted = _quoted_out(xa.quoted, r.created_at)
            if xa.replied_to is not None:
                x.replied_to = _quoted_out(xa.replied_to, r.created_at)
            x.accounts = [
                XAccount(
                    role=acc.role,  # type: ignore[arg-type]
                    handle=acc.handle,
                    name=acc.name,
                    followers=acc.followers,
                    verified_type=acc.verified_type,
                )
                for acc in xa.accounts
            ]
        if out.x_match is not None and x is not None:
            x.match = _match_out(out.x_match)
        if x is not None and out.x_account is not None:
            acc = out.x_account
            x.account = XLinkAccount(
                handle=acc.handle,
                created_at=acc.created_at,
                age_at_launch_s=acc.age_at_launch_s,
                posts_total=acc.posts_total,
                posts_about_coin=acc.posts_about_coin,
                name_changes=acc.name_changes,
                verified_type=acc.verified_type,
                made_for_coin=acc.made_for_coin,
            )
        if x is not None:
            x.credibility = out.x_credibility
        if out.depth == "full":
            doc_trend = _trend_out(out)
        feats = out.image.features
        if feats:
            image.phash = f"{feats.phash & ((1 << 64) - 1):016x}"
            image.palette = feats.palette_hex
            image.animated = feats.animated
            image.near_duplicates = [
                NearDuplicate(
                    mint=nd.candidate.mint,
                    known_coin=nd.candidate.known_coin,
                    template=nd.candidate.template,
                    distance=nd.distance,
                )
                for nd in out.image.near
            ]
            image.status = "ok"
        elif out.image.error and image.status == "ok":
            image.status = "failed"

    # where the creator fee goes (rules 0.19.0): a flag per redirect, a summary clause
    fee_out: CreatorFeeOut | None = None
    if r.creator_fee is not None:
        cf = r.creator_fee
        fee_out = CreatorFeeOut.model_validate(creator_fee_to_dict(cf))
        code = _FEE_FLAGS.get(cf.destination)
        if code:
            flags.append(Flag(code=code, severity="info", detail=cf.describe()))
        if cf.destination not in ("creator", "unknown"):
            sentence = cf.describe()
            summary = f"{summary.rstrip()} {sentence[0].upper()}{sentence[1:]}."
        caveats.extend(f"creator fee: {c}" for c in cf.caveats)

    # "partial" promises a better result later: only when the metadata may still resolve
    # (invalid metadata is final and is reported via the metadata_unresolved flag instead)
    partial = (m is None or m.status in ("unresolved", "pending")) and bool(r.uri)
    doc = Analysis(
        mint=r.mint,
        created_at=r.created_at,
        launchpad="pump.fun" if r.is_pumpfun else "unknown",
        market=Market(
            complete=r.complete,
            curve_progress=r.curve_progress,
            graduated_pool=r.graduated_pool,
            creator=r.creator,
            creator_onchain=r.creator_onchain,
            creator_kind=r.creator_kind,  # type: ignore[arg-type]
            creator_fee=fee_out,
            is_mayhem_mode=r.is_mayhem,
            quote_mint=r.quote_mint,
            pair=_pair_out(out.pair) if out is not None else None,
        ),
        raw=raw,
        normalized=_normalized_view(out),
        referent=referent,
        categories=categories,
        main_category=main_category,
        ticker_explanation=ticker_explanation,
        copy_of=copy_of,
        lineage=lineage,
        image=image,
        x=x,
        trend=doc_trend,
        flags=flags,
        summary=summary,
        evidence=evidence,
        caveats=list(dict.fromkeys(caveats)),
        depth=depth,  # type: ignore[arg-type]
        analyzed_at=now,
        versions=Versions(
            rules=RULES_VERSION,
            lexicon=LEXICON_VERSION,
            known_coins=load_knowledge().versions.get("known_coins"),
            # the models whose output is in this document (the logo labels carry it too)
            models={"vision": image.labels[0].model} if image.labels else {},
        ),
    )
    if partial:
        doc.caveats.append("partial: metadata pending; the next request may be more complete")
    return doc


_FEE_FLAGS = {
    "holder_rewards": "creator_fee_holders",
    "charity": "creator_fee_charity",
    "github": "creator_fee_github",
    "wallet": "creator_fee_wallet",
    "split": "creator_fee_split",
    "social": "creator_fee_social",
    "other": "creator_fee_other",
    "cashback": "creator_fee_cashback",
}


def _lineage_out(lin: lineage_stage.Lineage | None) -> Lineage | None:
    if lin is None:
        return None
    ref = lin.reference
    # a reference names the established coin it builds on, when it has one, before the
    # earlier namesake (since rules 0.31.0 a reference can have both)
    o = None if lin.kind == "reference" and ref is not None else lin.original
    return Lineage(
        kind=lin.kind,  # type: ignore[arg-type]
        of_mint=o.mint if o else (ref.mint if ref else None),
        of_name=o.name if o else (ref.name if ref else None),
        of_ticker=o.ticker if o else (ref.symbol if ref else None),
        of_created_at=o.created_at if o else None,
        match=list(o.match) if o else [],  # type: ignore[arg-type]
        rank=lin.rank,
        rank_of=lin.rank_of,
        window_hours=lin.window_hours,
        siblings_1h=lin.siblings_1h,
        siblings_6h=lin.siblings_6h,
        siblings_24h=lin.siblings_24h,
        logo_reuse_24h=lin.logo_reuse_24h,
        logo_first_seen_at=lin.logo_first_seen_at,
        same_ticker=lin.same_ticker,
    )


def _pair_out(p: pairing.PairAssessment | None) -> Pair | None:
    if p is None:
        return None
    ref = None
    if p.referent is not None:
        ref = PairReferent(
            label=p.referent.label,
            kind=_REFERENT_KINDS.get(p.referent.kind, "other"),
            desc=p.referent.desc,
            confidence=round(max(0.0, min(1.0, p.referent.score)), 3),
        )
    return Pair(
        mint=p.mint,
        symbol=p.symbol,
        name=p.name,
        kind=p.kind,  # type: ignore[arg-type]
        source=p.source,
        pumpfun=p.pumpfun,
        underlying=p.underlying,
        builds_on=p.builds_on,
        builds_on_detail=p.builds_on_detail,
        referent=ref,
        categories=[
            Category(label=lbl, confidence=round(max(0.0, min(1.0, c)), 3))
            for lbl, c in p.categories
        ],
    )


def _normalized_view(out: EngineOutput | None) -> NormalizedOut:
    if out is None:
        return NormalizedOut()
    n = out.normalized
    return NormalizedOut(
        name_tokens=n.name_tokens,
        ticker=n.ticker or None,
        ticker_base=n.ticker_base or None,
        markers=[m.code for m in n.markers],
        emoji_keywords=list(dict.fromkeys([*n.emoji_keywords, *n.desc_emoji_keywords])),
        obfuscation=n.obfuscation,
    )


# ----------------------------------------------------------------- persistence


async def _store_analysis(
    conn: asyncpg.Connection, doc: Analysis, *, store_read: bool = True
) -> int:
    async with conn.transaction():
        # basic and full jobs for one mint can finish together: serialise max(version)+1
        await conn.execute("select pg_advisory_xact_lock(hashtext('analysis:' || $1))", doc.mint)
        version = await _insert_analysis(conn, doc)
        if store_read:
            await _store_read(conn, doc)
        return version


def _hint_private_to_caller(
    hint_use: HintUse | None,
    m: md.Metadata | None,
    requested_by: str | None = None,
    trusted: frozenset[str] = frozenset(),
) -> bool:
    """Caller hints must not become another key's cache hit or shared x_ref / wave counts.
    A key in TRUSTED_HINT_KEYS sends first-party data (TrenchScanner forwards pump.fun's own
    fields): its reads are stored like fetched ones, or X-reuse counts and launch waves would
    miss nearly every coin, since that key hints every read it makes."""
    if hint_use is None:
        return False
    if requested_by is not None and requested_by in trusted:
        return False
    if not hint_use.onchain_visible:
        return True
    return m is not None and m.origin == "hints"


# the most referents trends.referent_hits matches, with room for the ones it skips
TREND_INPUT_REFERENTS = 12


async def _store_trend_inputs(conn: asyncpg.Connection, mint: str, out: EngineOutput) -> None:
    """The referents the full read matched against the trends, for the `now` refresh
    (tokensage.now.fresh_trend): the document keeps only the chosen referent."""
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for ev in sorted(out.trend_referents, key=lambda e: -(e.referent.score if e.referent else 0)):
        ref = ev.referent
        if ref is None or ref.label in seen or ref.source.startswith(trends.TREND_REF_SOURCES):
            continue
        seen.add(ref.label)
        refs.append(
            {
                "label": ref.label,
                "kind": ref.kind,
                "desc": (ref.desc or "")[:200] or None,
                "source": ref.source,
                "score": round(ref.score, 3),
                "where": ev.where,
            }
        )
        if len(refs) >= TREND_INPUT_REFERENTS:
            break
    await conn.execute(
        """insert into lookup_cache (key, value, fetched_at) values ($1, $2, now())
           on conflict (key) do update set value=excluded.value, fetched_at=now()""",
        TREND_INPUTS_KEY + mint,
        {"rules": RULES_VERSION, "referents": refs},
    )


async def _store_read(conn: asyncpg.Connection, doc: Analysis) -> None:
    """The coin's latest read by launch time: what the referent and category waves count.
    A coin with no known launch time is not counted (it would look new on every re-read)."""
    if doc.created_at is None:
        return
    await conn.execute(
        """insert into token_read (mint, launched_at, referent_key, referent_label, categories,
                                   updated_at)
           values ($1, $2, $3, $4, $5, now())
           on conflict (mint) do update set launched_at=excluded.launched_at,
             referent_key=excluded.referent_key, referent_label=excluded.referent_label,
             categories=excluded.categories, updated_at=now()""",
        doc.mint,
        doc.created_at,
        # a generic referent ("frog") is a kind, not one idea coins pile onto
        wave_key(doc.referent.label, doc.referent.post_id)
        if doc.referent and not doc.referent.generic
        else None,
        doc.referent.label if doc.referent and not doc.referent.generic else None,
        [c.label for c in doc.categories],
    )


async def _insert_analysis(conn: asyncpg.Connection, doc: Analysis) -> int:
    version = await conn.fetchval(
        """insert into analysis (mint, version, depth, doc, referent, referent_score,
                                 categories, flags)
           values ($1, coalesce((select max(version) from analysis where mint=$1), 0) + 1,
                   $2, $3, $4, $5, $6, $7)
           returning version""",
        doc.mint,
        doc.depth,
        doc.model_dump(mode="json"),
        doc.referent.label if doc.referent else None,
        doc.referent.confidence if doc.referent else None,
        [c.label for c in doc.categories],
        [f.code for f in doc.flags],
    )
    return int(version)


async def _store_xref(conn: asyncpg.Connection, mint: str, x: XInfo | None) -> None:
    if x is None:
        await conn.execute("delete from x_ref where mint=$1", mint)
        return
    await conn.execute(
        """insert into x_ref (mint, kind, tweet_id, community_id, handle, user_id, object_time)
           values ($1,$2,$3,$4,$5,$6,$7)
           on conflict (mint) do update set kind=excluded.kind, tweet_id=excluded.tweet_id,
             community_id=excluded.community_id, handle=excluded.handle,
             user_id=excluded.user_id, object_time=excluded.object_time""",
        mint,
        x.ref.kind,
        x.ref.tweet_id,
        x.ref.community_id,
        x.ref.handle or x.ref.url_handle,
        x.ref.user_id,
        x.object_time,
    )


async def _metadata_attempts(conn: asyncpg.Connection, mint: str) -> int:
    return await conn.fetchval("select attempts from token_metadata where mint=$1", mint) or 0


async def _finalize_metadata(
    conn: asyncpg.Connection, mint: str, m: md.Metadata, attempts: int
) -> bool:
    """Once the retry schedule is spent, unresolved metadata is final: the row (and the
    document) say `invalid`, so the analysis is no longer `partial` (re-read every 60 s by
    the API) and the normal max_age applies. The next analysis still tries the URI once.
    Returns True when the state was made final."""
    if m.status != "unresolved" or attempts <= len(md.RETRY_SCHEDULE_S):
        return False
    m.status = "invalid"
    m.error = f"retries exhausted: {m.error or 'metadata could not be fetched'}"
    await conn.execute(
        "update token_metadata set status='invalid', next_retry_at=null where mint=$1", mint
    )
    log.info("metadata.exhausted", mint=mint, attempts=attempts)
    return True


# When the metadata is fine but its logo could not be fetched (a cold IPFS pin seconds after
# launch, a gateway hiccup), the image is tried again on later analyses on this backoff: it
# was not re-fetched at all before, which left the coin without hashes, OCR and labels for
# good. The last interval repeats, so a dead logo costs one fetch a day, not one per read.
IMAGE_RETRY_S = [60, 300, 1800, 3 * 3600, 24 * 3600]


async def _note_image_failure(
    conn: asyncpg.Connection, mint: str, m: md.Metadata, attempts: int
) -> None:
    """Record why the logo is missing (so the caveat is repeated until it arrives) and when
    to try again."""
    delay = IMAGE_RETRY_S[min(attempts, len(IMAGE_RETRY_S) - 1)]
    await conn.execute(
        """update token_metadata set image_error=$2, image_attempts=$3,
             image_retry_at = now() + make_interval(secs => $4)
           where mint=$1""",
        mint,
        (m.image_error or "image could not be fetched")[:300],
        attempts + 1,
        delay,
    )


async def _retry_cached_image(
    conn: asyncpg.Connection, ctx: Context, mint: str, m: md.Metadata
) -> bytes | None:
    """A cached metadata row with an image_url but no image: fetch the logo again when its
    retry is due (see IMAGE_RETRY_S), persist it, and keep the caveat while it is missing.
    Returns the image bytes when the fetch succeeded."""
    row = await conn.fetchrow(
        "select image_error, image_attempts, image_retry_at from token_metadata where mint=$1",
        mint,
    )
    m.image_error = (row["image_error"] if row else None) or "not fetched yet"
    attempts = int(row["image_attempts"]) if row else 0
    if row and row["image_retry_at"] is not None and row["image_retry_at"] > datetime.now(UTC):
        return None
    await md.attach_image(ctx.http, m, ctx.settings, retry_failure=True)
    if not m.image_content_key:
        await _note_image_failure(conn, mint, m, attempts)
        log.info("image.retry_failed", mint=mint, attempts=attempts + 1, error=m.image_error)
        return None
    await md.persist_image_row(conn, m)
    await conn.execute(
        """update token_metadata set image_content_key=$2, image_error=null,
             image_attempts=0, image_retry_at=null where mint=$1""",
        mint,
        m.image_content_key,
    )
    m.image_error = None
    log.info("image.retry_ok", mint=mint, attempts=attempts + 1)
    return m.image_bytes


async def _onchain_logo_fallback(ctx: Context, uri: str, m: md.Metadata) -> None:
    """The caller's logo URL could not be fetched: try the one the coin's own metadata names,
    when it is a different file. Leaves m as it was when that fails too."""
    onchain = await md.fetch_metadata(ctx.http, uri, ctx.settings)
    if onchain.status != "ok" or not onchain.image_url:
        return
    if md.image_memo_key(onchain.image_url) == md.image_memo_key(m.image_url or ""):
        return  # the same file: fetch_metadata already tried it (and shared the failure)
    if onchain.image_content_key:
        log.info("image.hint_fallback", hinted=m.image_url, onchain=onchain.image_url)
        m.image_url = onchain.image_url
        m.image_mime = onchain.image_mime
        m.image_size = onchain.image_size
        m.image_bytes = onchain.image_bytes
        m.image_content_key = onchain.image_content_key
        m.image_error = None


async def _schedule_retry(
    conn: asyncpg.Connection,
    mint: str,
    depth: str,
    own_job_id: int | None = None,
    lease_token: str | None = None,
) -> bool:
    """Queue the next metadata retry at token_metadata.next_retry_at. Called from inside a
    retry_metadata job (own_job_id), the job re-queues itself: inserting a new row would hit
    the single-flight index on the very job that is running, and the chain would stop."""
    from tokensage import queue

    row = await conn.fetchrow(
        "select next_retry_at from token_metadata where mint=$1 and status='unresolved'", mint
    )
    if not row or row["next_retry_at"] is None:
        return False
    if own_job_id is not None:
        tag = await conn.execute(
            """update job set status='pending', locked_until=null, lease_token=null,
                 run_after=$2, attempts = greatest(attempts - 1, 0)
               where id=$1 and status='running'
                 and ($3::text is null or lease_token = $3)""",
            own_job_id,
            row["next_retry_at"],
            lease_token,
        )
        if tag != "UPDATE 1":
            return False
        log.info("metadata.retry_scheduled", mint=mint, run_after=str(row["next_retry_at"]))
        return True
    job = await conn.fetchrow(
        """insert into job (kind, mint, depth, priority, run_after)
           values ('retry_metadata', $1, $2, $3, $4)
           on conflict (kind, mint, depth) where status in ('pending','running') do nothing
           returning id""",
        mint,
        depth,
        queue.PRIORITY_BACKGROUND,
        row["next_retry_at"],
    )
    if job:
        log.info("metadata.retry_scheduled", mint=mint, run_after=str(row["next_retry_at"]))
    return job is not None


# ----------------------------------------------------------------- entry points


@dataclass
class HintUse:
    """How caller-supplied hints were used for this analysis (surfaced in caveats/evidence)."""

    fields: list[str]
    onchain_visible: bool = True
    # The chain was not read because the RPC refused or broke (a 429, a 5xx, no answer), not
    # because the mint is too new: the hints stand in until it answers again.
    chain_unread: bool = False
    notes: list[str] = field(default_factory=list)


def _hint_created_at(hints: dict[str, Any] | None) -> datetime | None:
    raw = (hints or {}).get("created_at")
    if not raw:
        return None
    try:
        dt = raw if isinstance(raw, datetime) else datetime.fromisoformat(str(raw))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    # pump.fun launched in 2024; anything else (or from the future) is not a creation time
    if dt < datetime(2023, 1, 1, tzinfo=UTC) or dt > datetime.now(UTC) + timedelta(minutes=5):
        return None
    return dt


def _resolved_from_hints(mint: str, hints: dict[str, Any]) -> Resolved:
    """The mint is not visible on-chain yet (seconds-old coin): analyse from the hints."""
    return Resolved(
        mint=mint,
        token_program="unknown",
        is_pumpfun=mint.endswith("pump"),
        name=md._clean_str(hints.get("name"), 256),
        symbol=md._clean_str(hints.get("symbol"), 64),
        uri=None,
        creator=None,
        bonding_curve=None,
        complete=None,
        curve_progress=None,
        is_mayhem=None,
        quote_mint=None,
        created_at=_hint_created_at(hints),
        created_at_source="hints" if _hint_created_at(hints) else None,
        onchain_metadata_source="none",
    )


async def _persist_stub_token(conn: asyncpg.Connection, r: Resolved) -> None:
    """analysis rows reference token; keep only what is known so a later on-chain resolve
    fills everything else (persist() only overwrites nulls)."""
    await conn.execute(
        """insert into token (mint, created_at, created_at_source, seen_by)
           values ($1, $2, $3, '{request}') on conflict (mint) do nothing""",
        r.mint,
        r.created_at,
        r.created_at_source,
    )


async def analyze(
    conn: asyncpg.Connection,
    ctx: Context,
    mint: str,
    depth: str,
    hints: dict[str, Any] | None = None,
    requested_by: str | None = None,
    pool: asyncpg.Pool | None = None,
    fetched: md.Metadata | None = None,
) -> int:
    """Resolve + fetch + engine + persist. Returns the new analysis.version.
    Raises AnalyzeFailed for definitive per-CA failures (404/422 at the API).

    hints: metadata the caller already has (name, symbol, description, image_url, twitter,
    telegram, website, created_at). They replace the metadata fetch and, for a mint not yet
    visible on-chain, the on-chain read; they never turn into a 404.

    fetched: the metadata (with its logo bytes) the caller fetched and persisted moments ago
    (retry_metadata), so the logo is not fetched again with its JSON just to be hashed."""
    if ctx.rpc is None:
        raise RuntimeError("SOLANA_RPC_URL is not configured; the analyzer cannot resolve CAs")
    t0 = time.perf_counter()
    phase = t0
    hints = {k: v for k, v in (hints or {}).items() if v not in (None, "")}
    hint_meta_fields = [k for k in md.HINT_FIELDS if k in hints]
    hint_use: HintUse | None = (
        HintUse(fields=[*hint_meta_fields, *(["created_at"] if "created_at" in hints else [])])
        if hints
        else None
    )
    _stage("resolve")
    try:
        r = await resolve(
            conn, ctx.rpc, ctx.http, ctx.settings, mint, created_hint=_hint_created_at(hints)
        )
    except ResolveError as e:
        if not (hint_meta_fields and e.code == "token_not_found"):
            raise AnalyzeFailed(e.code, str(e)) from e
        assert hint_use is not None
        r = _resolved_from_hints(mint, hints)
        hint_use.onchain_visible = False
        await _persist_stub_token(conn, r)
        log.info("analyze.from_hints", mint=mint, reason=e.code)
    except RpcError as e:
        # The RPC refused or broke (a 429, a 5xx, no answer at all). Without hints the job
        # fails and is retried, as before. With metadata hints the read goes ahead from them:
        # name, description, links, X, lineage and trend need no chain read, and the result is
        # "partial", so it is redone once the RPC answers (service.PARTIAL_MAX_AGE_S). Before,
        # every read failed for as long as the RPC did: six whole days and five part days of
        # November 2026 had no read at all (program audit 2026-11-28, TS-1; owner decision
        # "Answer from hints").
        if not (hint_meta_fields and e.retryable):
            raise
        assert hint_use is not None
        r = _resolved_from_hints(mint, hints)
        hint_use.onchain_visible = False
        hint_use.chain_unread = True
        await _persist_stub_token(conn, r)
        log.info("analyze.from_hints", mint=mint, reason="rpc_unavailable", error=str(e)[:120])
    resolve_ms = int((time.perf_counter() - phase) * 1000)
    phase = time.perf_counter()

    _stage("metadata")
    m: md.Metadata | None = None
    image_bytes: bytes | None = None
    cached_feats: image_stage.ImageFeatures | None = None
    cached = await md.load_cached(conn, r.mint) if r.uri else None
    if cached is None and hint_meta_fields:
        # The caller already has the metadata: skip the IPFS round trip, still fetch the
        # image (guarded) so the logo can be hashed and compared.
        m = md.from_hints(hints)
        # An IPFS logo already hashed (and, at full depth with OCR on, already OCR'd) needs no
        # download: its content key comes from the CID, and the bytes would only be hashed
        # again. With OCR off, read_ocr never looks at the bytes, so none are fetched for it.
        ipfs_key = md.ipfs_content_key(m.image_url)
        if ipfs_key:
            cached_feats = await _cached_image_features(conn, ipfs_key)
            if cached_feats is not None and depth == "full" and ctx.settings.enable_ocr:
                if await fulldepth.ocr_cached(conn, ipfs_key) is None:
                    cached_feats = None  # OCR has not run on it yet: it needs the bytes
        if cached_feats is not None:
            m.image_content_key = ipfs_key
        else:
            await md.attach_image(ctx.http, m, ctx.settings)
            if not m.image_content_key and r.uri:
                await _onchain_logo_fallback(ctx, r.uri, m)
            image_bytes = m.image_bytes
            if m.image_content_key:
                # register the hinted logo so its hashes are cached and it can be matched
                await md.persist_image_row(conn, m)
                cached_feats = await _cached_image_features(conn, m.image_content_key)
        assert hint_use is not None
        for f, chain_v in (("name", r.name), ("symbol", r.symbol)):
            hv = getattr(m, f)
            if chain_v and hv and hv.strip().casefold() != chain_v.strip().casefold():
                hint_use.notes.append(
                    f"hints: caller-supplied {f} '{hv[:40]}' differs from on-chain "
                    f"'{chain_v[:40]}'; using on-chain"
                )
                setattr(m, f, chain_v)
    elif r.uri:
        m = cached
        if m is not None and hint_use is not None:
            # stored (fetched) metadata wins over hints; only a creation-time hint still counts
            hint_use.fields = [f for f in hint_use.fields if f == "created_at"]
        if m is None:
            # The attempt counter belongs to the background retry chain (retry_metadata,
            # RETRY_SCHEDULE_S): a consumer-driven re-analysis fetches again but does not
            # spend one of its slots (six polls a minute apart would end the chain); only
            # the first failure counts, so the first retry is scheduled.
            attempts = await _metadata_attempts(conn, r.mint)
            m = await md.fetch_metadata(ctx.http, r.uri, ctx.settings)
            if m.status != "ok":
                attempts = max(attempts, 1)  # the first failure is this one
            await md.persist(conn, r.mint, m, attempts)
            if m.status == "unresolved" and not await _finalize_metadata(conn, r.mint, m, attempts):
                await _schedule_retry(conn, r.mint, depth)
            elif m.status == "ok" and m.image_url and not m.image_content_key:
                await _note_image_failure(conn, r.mint, m, 0)
            log.info("metadata.fetched", mint=r.mint, status=m.status, error=m.error)
            image_bytes = m.image_bytes
        elif m.image_url and not m.image_content_key:
            # the metadata was fine but the logo fetch failed on an earlier read (cold
            # pins): try again on a backoff, so the coin is not logo-blind for good
            image_bytes = await _retry_cached_image(conn, ctx, r.mint, m)
            if m.image_content_key:
                cached_feats = await _cached_image_features(conn, m.image_content_key)
        elif m.image_content_key:
            cached_feats = await _cached_image_features(conn, m.image_content_key)
            if (
                cached_feats is None
                and fetched is not None
                and fetched.image_bytes
                and fetched.image_content_key == m.image_content_key
            ):
                image_bytes = fetched.image_bytes  # stored just now: the bytes are in hand
            elif cached_feats is None and m.image_url:
                # older row without hashes: fetch the image again (cached by CID upstream)
                refetched = await md.fetch_metadata(ctx.http, r.uri, ctx.settings)
                image_bytes = refetched.image_bytes
                if (
                    refetched.image_content_key
                    and refetched.image_content_key != m.image_content_key
                ):
                    # the logo changed: keep hashes under the new image's own key
                    await md.persist_image_row(conn, refetched)
                    await conn.execute(
                        "update token_metadata set image_content_key=$2 where mint=$1",
                        r.mint,
                        refetched.image_content_key,
                    )
                    m.image_content_key = refetched.image_content_key
    metadata_ms = int((time.perf_counter() - phase) * 1000)
    phase = time.perf_counter()

    name = (m.name if m and m.status == "ok" and m.name else None) or r.name
    symbol = (m.symbol if m and m.status == "ok" and m.symbol else None) or r.symbol
    desc = m.description if m and m.status == "ok" else None
    x = _x_info(m.twitter if m and m.status == "ok" else None, r.created_at)

    from tokensage.engine.normalize import clean_ticker, normalize

    n0 = normalize(name, symbol, None)
    logo_feats = cached_feats
    logo_hash_task: asyncio.Task[image_stage.ImageResult] | None = None
    if logo_feats is None and image_bytes:
        # Hash while _db_context runs its non-logo queries (and external name searches).
        logo_hash_task = asyncio.create_task(cpu.run(image_stage.analyze, image_bytes, [], 0))
    _stage("db_context")
    dbc = await _db_context(
        conn,
        ctx,
        r,
        m,
        x,
        clean_ticker(symbol or ""),
        n0.name_compact,
        meta.candidate_words(n0, load_knowledge()),
        logo=logo_feats,
        normalized=n0,
        logo_hash_task=logo_hash_task,
        pool=pool,
    )
    # the stage without its wait at the gate: what the queries took (2026-10-27 audit TS-2: the
    # tail mixed the two, so it could not say whether the gate or the database was slow)
    db_wait_ms = dbc.db_wait_ms
    db_context_ms = max(0, int((time.perf_counter() - phase) * 1000) - db_wait_ms)
    phase = time.perf_counter()
    if logo_feats is None and logo_hash_task is not None:
        logo_feats = logo_hash_task.result().features
    _stage("pair")
    pair_task = asyncio.create_task(pair_lookup.lookup(conn, ctx.rpc, r.quote_mint))
    embed_task = (
        asyncio.create_task(cpu.run(embed.default_encoder, ctx.settings))
        if ctx.settings.enable_embed
        else None
    )
    pair = await pair_task
    inp = EngineInput(
        mint=r.mint,
        name=name,
        symbol=symbol,
        description=desc,
        image_bytes=image_bytes,
        created_at=r.created_at,
        x_kind=x.ref.kind if x else None,
        x_object_time=x.object_time if x else None,
        ctx=dbc,
        pair=pair,
    )
    inp.logo_features = logo_feats  # hashed above or cached: compared with other logos
    if embed_task is not None:
        inp.encoder = await embed_task
    await _queue_pair_analysis(conn, inp.pair)
    pair_ms = int((time.perf_counter() - phase) * 1000)
    phase = time.perf_counter()
    timed_out: list[str] = []
    full_depth_ms = 0
    basic_x_ms = 0
    if depth == "full":
        _stage("full_depth")
        out, timed_out = await _full_depth(conn, ctx, r, m, x, inp, image_bytes)
        full_depth_ms = int((time.perf_counter() - phase) * 1000)
        phase = time.perf_counter()
    else:
        basic_x_caveats: list[str] = []
        if ctx.settings.enable_basic_x and x is not None:
            _stage("basic_x")
            inp.x_url_handle = x.ref.url_handle
            phase_x = time.perf_counter()
            bx = await fulldepth.basic_x_load(conn, ctx.http, ctx.settings, x, pool=pool)
            basic_x_ms = int((time.perf_counter() - phase_x) * 1000)
            inp.tweet, inp.profile = bx.tweet, bx.profile
            basic_x_caveats = bx.caveats
        _stage("engine")
        out = await cpu.run(run_basic, inp)
        if basic_x_caveats:
            out.caveats.extend(basic_x_caveats)
    engine_ms = int((time.perf_counter() - phase) * 1000)
    phase = time.perf_counter()
    if x is not None:
        x.reuse_count = dbc.x_reuse_count
        x.reuse_rank = dbc.x_reuse_rank
        x.reuse_first_at = dbc.x_reuse_first_at
    if cached_feats is not None and out.image.features is None:
        out.image = image_stage.ImageResult(
            features=cached_feats,
            near=image_stage.near_duplicates(
                cached_feats,
                dbc.image_candidates,
                int(load_knowledge().scoring.get("logo_phash_edited", 14)),
            ),
        )
    if m and m.image_content_key and out.image.features and image_bytes:
        await _persist_image(conn, m.image_content_key, out)

    _stage("extras")
    extras = await _read_extras(conn, ctx, r, out)
    doc = build_document(r, m, depth, out, x, hint_use, extras)
    hint_private = _hint_private_to_caller(
        hint_use, m, requested_by, ctx.settings.trusted_hint_key_set
    )
    if hint_private:
        doc.cacheable = False
        doc.analysis_requested_by = requested_by
    if inp.tweet is not None and inp.tweet.status == "ok":
        _attach_post_details(doc.x, inp.tweet)
    extras_ms = int((time.perf_counter() - phase) * 1000)
    phase = time.perf_counter()
    heat_done = False
    story_heat_ms = 0
    if depth == "full":
        _stage("story_heat")
        doc.story_heat, heat_done = await _read_story_heat(conn, ctx, doc)
        story_heat_ms = int((time.perf_counter() - phase) * 1000)
        phase = time.perf_counter()
    if timed_out:
        doc.timed_out = timed_out
        doc.caveats.append(
            f"partial: full-depth deadline ({ctx.settings.full_depth_deadline_s:g} s) reached "
            f"before {', '.join(timed_out)} answered; the next request may be more complete"
        )
    score = doc.referent.confidence if doc.referent else None
    log.info(
        "analysis.referent",
        mint=r.mint,
        depth=depth,
        status=recall.status(score),
        score=score,
        label=doc.referent.label if doc.referent else None,
    )
    _stage("persist")
    if not hint_private:
        await _store_xref(conn, r.mint, doc.x)
    version = await _store_analysis(conn, doc, store_read=not hint_private)
    if depth == "full":
        await _store_trend_inputs(conn, r.mint, out)
        # The read's own trend and heat stand as the refresh for NOW_MAX_AGE_S: a tokens:now
        # call that follows the read is answered from it. Not when the heat lookup gave up
        # (the refresh would say "no story" for 5 minutes), the trend index was not read in
        # time (the match is not the moment's) or the read is private to a caller.
        if heat_done and not hint_private and "trends" not in timed_out:
            await now_refresh.store_from_read(conn, doc)
    persist_ms = int((time.perf_counter() - phase) * 1000)
    timing = {
        "resolve_ms": resolve_ms,
        "metadata_ms": metadata_ms,
        "db_wait_ms": db_wait_ms,
        "db_context_ms": db_context_ms,
        "pair_ms": pair_ms,
        "engine_ms": engine_ms,
        "full_depth_ms": full_depth_ms,
        "story_heat_ms": story_heat_ms,
        "basic_x_ms": basic_x_ms,
        "extras_ms": extras_ms,
        "persist_ms": persist_ms,
        "total_ms": int((time.perf_counter() - t0) * 1000),
    }
    log.info("analysis.timing", mint=mint, depth=depth, **timing)
    progress = job_progress.get()
    if progress is not None:
        progress.timing = timing
    return version


# ----------------------------------------------------------------- full depth


TIMED_OUT = "timed out (full-depth deadline)"


async def _read_story_heat(
    conn: asyncpg.Connection, ctx: Context, doc: Analysis
) -> tuple[StoryHeat | None, bool]:
    """A full read's story heat (since rules 0.37.0): the block POST /v1/tokens:now refreshes,
    looked up once here so the read carries it (model audit 2026-10-26 §16: a consumer's first
    decision saw the read and never the refresh it asked for afterwards). It needs the read's
    lineage and referent, so it runs after the engine, under STORY_HEAT_TIMEOUT_S of its own;
    the GeckoTerminal search and peak are shared by every coin on the story for 5 minutes
    (now.story_heat), so a wave pays them once. Returns (heat, done): done is False when the
    lookup gave up (timed out or failed), in which case the read says so in a caveat and the
    refresh is left to tokens:now; a coin with no story to search is done with None."""
    body = {
        "lineage": doc.lineage.model_dump(mode="json") if doc.lineage else None,
        "referent": doc.referent.model_dump(mode="json") if doc.referent else None,
    }
    if now_refresh.story_of(body) is None:
        return None, True
    try:
        async with asyncio.timeout(ctx.settings.story_heat_timeout_s):
            heat = await now_refresh.story_heat(conn, ctx.http, body)
        # a GeckoTerminal failure or 429 comes back as a heat with that status, not a raise:
        # the read keeps it, but it is not done, so it is not stored as the mint's refresh
        # (2026-10-27 audit TS-4: a failed heat stood as "the moment's" for NOW_MAX_AGE_S)
        if heat is None or heat.status == "ok":
            return heat, True
        log.info("analysis.story_heat_failed", mint=doc.mint, error=heat.status)
        detail = "rate limited" if heat.status == "rate_limited" else "lookup failed"
        doc.caveats.append(f"story heat: {detail}; POST /v1/tokens:now refreshes it")
        return heat, False
    except TimeoutError:
        log.info("analysis.story_heat_timeout", mint=doc.mint)
        detail = f"did not answer within {ctx.settings.story_heat_timeout_s:g} s"
    except Exception as e:  # noqa: BLE001 - an optional enrichment
        log.info("analysis.story_heat_failed", mint=doc.mint, error=str(e)[:120])
        detail = "lookup failed"
    doc.caveats.append(f"story heat: {detail}; POST /v1/tokens:now refreshes it")
    return None, False


class _Steps:
    """The full-depth fetches running right now, by source name: what the deadline names."""

    def __init__(self) -> None:
        self.running: dict[str, int] = {}

    @asynccontextmanager
    async def run(self, name: str) -> AsyncIterator[None]:
        self.running[name] = self.running.get(name, 0) + 1
        try:
            yield
        finally:
            self.running[name] -= 1
            if self.running[name] <= 0:
                del self.running[name]


async def _until_deadline(
    coros: list[Coroutine[Any, Any, None]], steps: _Steps, deadline: float
) -> list[str]:
    """Run the coroutines concurrently until they finish or the loop clock passes
    `deadline`; then cancel what is left. Returns the sources still running then (sorted).
    The first error of any of them is raised (the others are cancelled), as when they ran
    one after the other."""
    loop = asyncio.get_running_loop()
    pending: set[asyncio.Task[None]] = {asyncio.ensure_future(c) for c in coros}
    late: list[str] = []
    try:
        while pending:
            remaining = deadline - loop.time()
            if remaining <= 0:
                late = sorted(steps.running)
                break
            done, pending = await asyncio.wait(
                pending, timeout=remaining, return_when=asyncio.FIRST_EXCEPTION
            )
            for t in done:
                err = None if t.cancelled() else t.exception()
                if err is not None:
                    raise err
    finally:
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    if late:
        log.info("analysis.full_depth_deadline", timed_out=late)
    return late


def engagement_young(created_at: datetime | None, settings: Settings) -> bool:
    """A coin young enough for its post's counts to be kept fresh (X_ENGAGEMENT_YOUNG_S)."""
    if created_at is None:
        return False
    return (datetime.now(UTC) - created_at).total_seconds() < settings.x_engagement_young_s


async def _full_depth(
    conn: asyncpg.Connection,
    ctx: Context,
    r: Resolved,
    m: md.Metadata | None,
    x: XInfo | None,
    inp: EngineInput,
    image_bytes: bytes | None,
) -> tuple[EngineOutput, list[str]]:
    """The full-depth fetches, then the engine. Independent sources run concurrently (the
    X post first, then its media and the Wikipedia lookups, which read it; OCR; logo
    labels; the trend index; news; Bluesky), all sharing this job's connection through
    fulldepth.serial(). What is unfinished at FULL_DEPTH_DEADLINE_S is cancelled and left
    out; its names are returned so the read can say it is partial (since rules 0.30.0)."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + ctx.settings.full_depth_deadline_s
    sconn = fulldepth.serial(conn)
    steps = _Steps()
    inp.x_url_handle = x.ref.url_handle if x else None
    fresh = engagement_young(r.created_at, ctx.settings)
    ran_ocr = False
    ocr_error: str | None = None
    news: tuple[list[trends.TrendHit], trends.SourceStatus] = (
        [],
        trends.SourceStatus("news", "failed", detail=TIMED_OUT),
    )
    bsky: tuple[list[trends.TrendHit], trends.SourceStatus] = (
        [],
        trends.SourceStatus("bluesky", "failed", detail=TIMED_OUT),
    )

    async def x_and_after() -> None:
        async with steps.run("x"):
            tweet, profile = await fulldepth.x_content(
                sconn, ctx.http, ctx.settings, x, fresh_engagement=fresh
            )
        inp.tweet, inp.profile = tweet, profile

        async def media() -> None:
            async with steps.run("x_media"):
                inp.x_media = await fulldepth.media_hashes(
                    sconn, ctx.http, ctx.settings, fulldepth.media_urls(tweet, profile)
                )

        async def wiki() -> None:
            async with steps.run("wikipedia"):
                inp.wiki_refs = await _wiki_refs(sconn, ctx, inp)

        await fulldepth.run_all([media(), wiki()])

    async def read_ocr() -> None:
        nonlocal ran_ocr, ocr_error
        async with steps.run("ocr"):
            lines = await fulldepth.ocr_cached(sconn, m.image_content_key if m else None)
            if lines is None and not ctx.settings.enable_ocr:
                lines = []  # not None: the engine must not run OCR itself either
            elif lines is None and image_bytes:
                # OCR here rather than inside run_full: waiting for the single OCR slot then
                # happens on the event loop, not on a blocked executor thread
                ran_ocr = True
                lines, ocr_error = await ocr.read_async(image_bytes)
                inp.ocr_error = ocr_error  # keeps the 'OCR unavailable' caveat
            inp.ocr_lines = lines

    async def labels() -> None:
        async with steps.run("vision"):
            inp.vision = await _vision_labels(sconn, ctx, m, image_bytes)

    async def trend_index() -> None:
        async with steps.run("trends"):
            inp.trend_index = await fulldepth.trend_index(sconn, ctx.http)

    async def name_news() -> None:
        nonlocal news
        async with steps.run("news"):
            news = await _name_news(sconn, ctx, inp)

    async def name_bluesky() -> None:
        nonlocal bsky
        async with steps.run("bluesky"):
            bsky = await _name_bluesky(sconn, ctx, inp)

    jobs = [x_and_after(), read_ocr(), trend_index(), name_news(), name_bluesky()]
    if ctx.settings.enable_clip:
        jobs.append(labels())
    timed_out = await _until_deadline(jobs, steps, deadline)
    if "ocr" in timed_out:
        ran_ocr, inp.ocr_lines, inp.ocr_error = False, None, TIMED_OUT
    inp.news_hits = news[0] + bsky[0]
    # CPU-bound (normalisation, image hashing): keep it off the event loop so the
    # worker's other concurrent jobs keep making network progress meanwhile.
    out = await cpu.run(run_full, inp)
    if ran_ocr and m and m.image_content_key and not ocr_error:
        await fulldepth.persist_ocr(conn, m.image_content_key, out.ocr_lines)
    # the Google News check of the Wikipedia hits needs the engine's hits: it gets what is
    # left of the deadline (usually cached lookups)
    try:
        async with asyncio.timeout(max(0.0, deadline - loop.time())):
            await _attach_news(sconn, ctx, out)
    except TimeoutError:
        timed_out.append("news_check")
    if inp.trend_index is not None:
        index_sources = list(inp.trend_index.sources)
    else:
        index_sources = [
            trends.SourceStatus(src, "failed", detail=TIMED_OUT)
            for src in ("wikipedia", "google_trends", "x_trends")
        ]
    out.trend_sources = [*index_sources, news[1], bsky[1]]
    return out, timed_out


def _engagement_out(t: TweetData) -> XEngagement:
    return XEngagement(
        likes=t.likes,
        reposts=t.reposts,
        replies=t.replies,
        quotes=t.quotes,
        bookmarks=t.bookmarks,
        views=t.views,
        as_of=t.fetched_at,
    )


_MEDIA_KINDS = ("photo", "video", "gif")


def _media_out(t: TweetData) -> list[XMedia]:
    """The post's media, re-checked through the URL sanitiser (cached copies included). A
    copy cached before rules 0.30.0 has only the image URLs: type unknown."""
    out: list[XMedia] = []
    items = t.media or [{"type": "unknown", "url": u, "thumbnail_url": None} for u in t.media_urls]
    for it in items:
        if not isinstance(it, dict):
            continue
        url, thumb = md.clean_url(it.get("url")), md.clean_url(it.get("thumbnail_url"))
        if not (url or thumb):
            continue
        kind = it.get("type")
        out.append(
            XMedia(
                type=kind if kind in _MEDIA_KINDS else "unknown",  # type: ignore[arg-type]
                url=url,
                thumbnail_url=thumb,
            )
        )
    return out[:4]


def _attach_post_details(x: XInfo | None, tweet: TweetData | None) -> None:
    """Engagement, exact time and media of the linked post and of its quoted / replied-to
    posts (since rules 0.30.0)."""
    if x is None or tweet is None or tweet.status != "ok":
        return
    x.created_at = tweet.created_at
    x.engagement = _engagement_out(tweet)
    x.media = _media_out(tweet)
    for shown, src in ((x.quoted, tweet.quoted), (x.replied_to, tweet.replied_to)):
        if shown is not None and src is not None and src.status == "ok" and shown.id == src.id:
            shown.engagement = _engagement_out(src)
            shown.media = _media_out(src)


@dataclass
class ReadExtras:
    """Facts gathered after the engine ran: the copied coins' curves now, and the waves."""

    markets: dict[str, OriginalMarket] = field(default_factory=dict)
    wave: ReferentWave | None = None
    category_waves: dict[str, int] = field(default_factory=dict)


CURVE_TIMEOUT_S = 3.0


def referent_key(label: str) -> str:
    """TokenSage's normalised referent: the resolved label, case and punctuation folded. Every
    alias resolves to one entity label first ("Elon", "Musk", "elonmusk" -> "Elon Musk")."""
    return " ".join("".join(ch if ch.isalnum() else " " for ch in label.casefold()).split())


def wave_key(label: str, post_id: str | None = None) -> str:
    """What a referent wave counts by: the referent_key of its label, or, for the subject of
    an X post (since rules 0.30.0), the post itself ("x:<post id>"): every coin launched on
    one post rides the same wave, whatever phrase each one's read took from it."""
    return f"x:{post_id}" if post_id else referent_key(label)


async def _read_extras(
    conn: asyncpg.Connection, ctx: Context, r: Resolved, out: EngineOutput
) -> ReadExtras:
    ex = ReadExtras()
    now = datetime.now(UTC)
    mints = [c["mint"] for c in out.copy_of if c.get("recent") and c.get("mint")]
    if out.lineage is not None and out.lineage.original is not None:
        mints.append(out.lineage.original.mint)

    # the copied coins' curves: stored when fresh, else one batched read (1 credit for all)
    try:
        states = await curves_now(
            conn, ctx.rpc, list(dict.fromkeys(mints))[:3], rpc_timeout_s=CURVE_TIMEOUT_S
        )
    except Exception as e:  # noqa: BLE001 - an optional enrichment
        log.info("lineage.curve_failed", mints=mints, error=str(e)[:120])
        states = {}
    for mint, (complete, progress, as_of) in states.items():
        ex.markets[mint] = OriginalMarket(
            complete=complete, curve_progress=progress, graduated_pool=None, as_of=as_of
        )
    launched = r.created_at

    def within(hours: int) -> int:
        return int(launched is not None and now - timedelta(hours=hours) < launched <= now)

    ref = out.referent_read
    if ref is not None and not ref.generic:
        row = await conn.fetchrow(
            """with p as (select $3::timestamptz as now, coalesce($4::timestamptz, $3) as me)
               select count(*) filter (where launched_at > p.now - interval '1 hour') as h1,
                      count(*) filter (where launched_at > p.now - interval '6 hours') as h6,
                      count(*) filter (where launched_at > p.now - interval '24 hours') as h24,
                      count(*) filter (where launched_at > p.now - interval '24 hours'
                                         and launched_at < p.me) as before24,
                      min(launched_at) as first
               from token_read, p
               where referent_key = $1 and mint <> $2
                 and launched_at > p.now - interval '7 days' and launched_at <= p.now""",
            wave_key(ref.label, ref.post_id),
            r.mint,
            now,
            launched,
        )
        first = row["first"]
        if launched is not None and within(24 * 7) and (first is None or launched < first):
            first = launched
        ex.wave = ReferentWave(
            launches_1h=int(row["h1"]) + within(1),
            launches_6h=int(row["h6"]) + within(6),
            launches_24h=int(row["h24"]) + within(24),
            first_seen_at=first,
            rank_24h=int(row["before24"]) + 1 if within(24) else None,
        )
    labels = [lbl for lbl, _ in out.agg.categories]
    if labels:
        rows = await conn.fetch(
            """select l, count(*) as n from token_read, unnest(categories) as l
               where launched_at > $1::timestamptz - interval '1 hour'
                 and launched_at <= $1::timestamptz
                 and mint <> $2 and l = any($3::text[])
               group by l""",
            now,
            r.mint,
            labels,
        )
        found = {row["l"]: int(row["n"]) for row in rows}
        ex.category_waves = {lbl: found.get(lbl, 0) + within(1) for lbl in labels}
    return ex


def _trend_out(out: EngineOutput, now: datetime | None = None) -> TrendOut:
    return trend_block(out.trend_hits, out.trend_sources, now)


def trend_block(
    hits: list[trends.TrendHit],
    sources: list[trends.SourceStatus],
    now: datetime | None = None,
) -> TrendOut:
    terms = [
        TrendTermOut(
            term=h.term.term,
            spike=h.term.spike if h.term.source == "wikipedia" else None,
            source=h.term.source,
            headline=h.headline or h.term.headline,
            score=h.score if h.score is not None else trends.score(h),
            seen_at=h.term.seen_at,
            matched_on=h.matched_on,
            searches=h.term.views if h.term.source == "google_trends" else None,
            rank=h.term.rank if h.term.source == "x_trends" else None,
            hours=h.term.views if h.term.source == "x_trends" else None,
            posts=h.term.views if h.term.source == "bluesky" else None,
            partial=True if h.partial else None,
            days_listed=h.term.days_listed,
            direction=h.term.direction,  # type: ignore[arg-type]
            novelty=trends.novelty(h.term, now),
        )
        for h in hits
    ]
    return TrendOut(
        matched=bool(terms),
        score=max((t.score or 0.0 for t in terms), default=0.0),
        novelty=max((t.novelty or 0.0 for t in terms), default=0.0),
        terms=terms,
        sources=[
            TrendSourceOut(
                source=s.source,
                status=s.status,
                as_of=s.as_of,
                terms=s.terms,
                detail=s.detail,
                history_days=s.history_days,
            )
            for s in sources
        ],
    )


async def _queue_pair_analysis(conn: asyncpg.Connection, pair: pairing.PairInput | None) -> None:
    """A pair token we have never analysed but that is itself a pump.fun coin: analyse it in
    the background (basic depth, lowest priority) so the next coin paired with it gets the
    pair token's full meaning (its referent and categories) instead of a read of its name."""
    if pair is None or pair.kind != "token" or pair.source not in ("db", "onchain", "none"):
        return
    if not pair.pumpfun or pairing.xstock_ticker(pair.symbol, pair.name, pair.mint):
        return
    try:
        await queue.enqueue(conn, "analyze", pair.mint, "basic", requested_by="pair_lookup")
    except Exception as e:  # noqa: BLE001 - only a prefetch
        log.info("pair.queue_failed", mint=pair.mint, error=str(e)[:120])


# Post text handed to wikilookup.spans is capped: its capitalised-span regex is quadratic in
# a long run of word characters, and the text comes from third-party mirrors (an X long
# post is 4,000 characters; the names worth looking up are in the first lines anyway).
WIKI_TEXT_MAX_CHARS = 4000


async def _wiki_refs(
    conn: asyncpg.Connection, ctx: Context, inp: EngineInput
) -> list[wikilookup.WikiRef]:
    """Look up on Wikipedia the names in the coin's name and post that the gazetteer does
    not know (cached; at most wikilookup.MAX_LOOKUPS searches)."""
    from tokensage.engine.normalize import normalize

    texts: list[str] = []
    t = inp.tweet
    if t is not None and t.status == "ok":
        texts.append((t.text or "")[:WIKI_TEXT_MAX_CHARS])
        for other in (t.quoted, t.replied_to):
            if other is not None and other.status == "ok":
                texts.append((other.text or "")[:WIKI_TEXT_MAX_CHARS])
    try:
        n = normalize(inp.name, inp.symbol, None)
        spans = await cpu.run(wikilookup.spans, n, texts, load_knowledge(), inp.ctx.gazetteer)
    except Exception as e:  # noqa: BLE001 - an optional enrichment
        log.info("wiki.spans_failed", error=str(e)[:120])
        return []

    # all searches at once (cached ones answer from the db; wikipedia.py caps the live
    # ones): then pick in span order, as a sequential walk would
    async def search(text: str) -> list[wikipedia.WikiPage] | None:
        try:
            return await fulldepth.wiki_search(conn, ctx.http, text)
        except Exception as e:  # noqa: BLE001 - an optional enrichment
            log.info("wiki.search_failed", error=str(e)[:120])
            return None

    results = await asyncio.gather(*(search(span.text) for span in spans))
    refs: list[wikilookup.WikiRef] = []
    titles: set[str] = set()
    found_in_name: set[str] = set()
    for span, pages in zip(spans, results, strict=True):
        if any(span.text in f for f in found_in_name):
            continue  # "sydney sweeney" found: its sub-spans are not separate names
        if pages is None:
            continue
        ref = wikilookup.pick(span, pages)
        if ref is None or ref.title in titles:
            continue
        titles.add(ref.title)
        refs.append(ref)
        found_in_name.add(span.text)
    return refs


async def _name_news(
    conn: asyncpg.Connection, ctx: Context, inp: EngineInput
) -> tuple[list[trends.TrendHit], trends.SourceStatus]:
    """Search Google News for the coin's name (when it is specific enough to search): a coin
    named after a story that broke today is "in the news" long before, or without ever, its
    subject reaching Wikipedia's daily top 1000. Also returns the search's status."""
    phrase = gnews.name_query(inp.name)
    one_word = None
    if phrase is None:
        phrase = one_word = trends.news_word(inp.name, load_knowledge())
    if phrase is None:
        return [], trends.SourceStatus(
            "news",
            "skipped",
            detail="name not specific enough to search (needs two words, or one uncommon word)",
        )
    if not one_word and trends.ordinary(phrase, load_knowledge()):
        return [], trends.SourceStatus(
            "news",
            "skipped",
            detail=f"'{phrase}' is everyday words: some headline has it whatever is trending",
        )
    try:
        found = await fulldepth.news_lookup(conn, ctx.http, phrase, exact=True)
    except Exception as e:  # noqa: BLE001 - an optional enrichment
        log.info("news.lookup_failed", error=str(e)[:120])
        return [], trends.SourceStatus("news", "failed", detail=f"{type(e).__name__}")
    if found is None:
        return [], trends.SourceStatus("news", "failed", detail="Google News unavailable")
    try:
        rel = gnews.relevant(found.headlines, phrase, inp.symbol)
        hit = trends.news_hit(
            phrase,
            rel,
            min_outlets=trends.MIN_ONE_WORD_OUTLETS if one_word else trends.MIN_NEWS_HEADLINES,
        )
    except Exception as e:  # noqa: BLE001 - headlines are third-party data; never fail the coin
        log.info("news.parse_failed", error=f"{type(e).__name__}: {e}"[:120])
        return [], trends.SourceStatus("news", "failed", detail=f"{type(e).__name__}")
    st = trends.SourceStatus(
        "news",
        "stale" if found.stale else "ok",
        as_of=found.as_of,
        terms=len(rel),
        detail=f"searched '{phrase}'"
        + (f"; one word, needs {trends.MIN_ONE_WORD_OUTLETS} outlets" if one_word else "")
        + ("; Google News unavailable, older cached headlines" if found.stale else ""),
    )
    return ([hit] if hit else []), st


async def _name_bluesky(
    conn: asyncpg.Connection, ctx: Context, inp: EngineInput
) -> tuple[list[trends.TrendHit], trends.SourceStatus]:
    """Search Bluesky for the coin's name (the same names Google News is searched for): a
    subject people are posting about today, before or without any headline. Posts about a
    coin (cashtags, prices, pump.fun) do not count."""
    phrase = gnews.name_query(inp.name)
    if phrase is None:
        return [], trends.SourceStatus(
            "bluesky",
            "skipped",
            detail="name not specific enough to search (needs two words; one-word names are "
            "not searched on Bluesky)",
        )
    if trends.ordinary(phrase, load_knowledge()):
        return [], trends.SourceStatus(
            "bluesky",
            "skipped",
            detail=f"'{phrase}' is everyday words: people post it whatever is trending",
        )
    try:
        found = await fulldepth.bsky_for(conn, ctx.http, phrase)
    except Exception as e:  # noqa: BLE001 - an optional enrichment
        log.info("bluesky.lookup_failed", error=str(e)[:120])
        return [], trends.SourceStatus("bluesky", "failed", detail=f"{type(e).__name__}")
    if found is None:
        return [], trends.SourceStatus("bluesky", "failed", detail="Bluesky unavailable")
    try:
        rel = bluesky.relevant(found.posts, phrase, inp.symbol)
        hit = trends.bluesky_hit(phrase, rel)
    except Exception as e:  # noqa: BLE001 - posts are third-party JSON; never fail the coin
        log.info("bluesky.parse_failed", error=f"{type(e).__name__}: {e}"[:120])
        return [], trends.SourceStatus("bluesky", "failed", detail=f"{type(e).__name__}")
    st = trends.SourceStatus(
        "bluesky",
        "stale" if found.stale else "ok",
        as_of=found.as_of,
        terms=hit.term.views if hit else 0,
        detail=f"searched '{phrase}'"
        + ("; Bluesky unavailable, older cached posts" if found.stale else ""),
    )
    return ([hit] if hit else []), st


async def _attach_news(conn: asyncpg.Connection, ctx: Context, out: EngineOutput) -> None:
    """Confirm the top Wikipedia trend hits against Google News: a caveat with the headline
    count, and the first headline on the hit (trend.terms[].headline)."""
    wiki = [h for h in out.trend_hits if h.term.source not in ("news", "bluesky")]
    hits = sorted(wiki, key=lambda h: -h.term.spike)[: fulldepth.MAX_NEWS_LOOKUPS]
    found = await asyncio.gather(*(fulldepth.news_for(conn, ctx.http, h.term.term) for h in hits))
    for h, heads in zip(hits, found, strict=True):
        if heads is None:
            continue
        if heads:
            h.headline = str(heads[0]["title"])[:200]
            out.caveats.append(
                f"news check: {len(heads)} recent headline(s) for '{h.term.term}', e.g. "
                f'"{heads[0]["title"][:90]}"'
            )
        else:
            out.caveats.append(f"news check: no recent headlines found for '{h.term.term}'")


class RetryRescheduled(Exception):
    """The retry_metadata job put itself back in the queue for its next attempt."""


async def retry_metadata(
    conn: asyncpg.Connection,
    ctx: Context,
    mint: str,
    depth: str,
    job_id: int | None = None,
    lease_token: str | None = None,
) -> int | None:
    """Background job: try the metadata again; on success re-run the analysis. If it is
    still unresolved and more retries are due, raises RetryRescheduled (job re-queued)."""
    row = await conn.fetchrow("select uri from token where mint=$1", mint)
    if not row or not row["uri"]:
        return None
    attempts = await _metadata_attempts(conn, mint)
    m = await md.fetch_metadata(ctx.http, row["uri"], ctx.settings)
    attempts += 1 if m.status != "ok" else 0
    await md.persist(conn, mint, m, attempts)
    if m.status == "ok":
        return await analyze(conn, ctx, mint, depth, fetched=m)
    if await _finalize_metadata(conn, mint, m, attempts):
        # the state is final; the stored analysis says partial, so re-run it once to clear
        # that (the API would otherwise keep re-analysing it every 60 s)
        return await analyze(conn, ctx, mint, depth)
    if m.status == "unresolved" and await _schedule_retry(
        conn, mint, depth, own_job_id=job_id, lease_token=lease_token
    ):
        raise RetryRescheduled
    return None
