"""Turn a CA into on-chain facts (guide §4.1) using standard RPC calls only.

resolve(conn, rpc, http, settings, ca) -> Resolved
  1. mint account -> token program (SPL / Token-2022) or not_a_token_mint
  2. bonding-curve PDA -> is it pump.fun; curve state
  3. name / symbol / uri (Token-2022 extension, Metaplex PDA, or DAS)
  4. creation time + creator (db cache, frontend-api, RPC history)
  5. persist token + token_market
"""

from __future__ import annotations

import asyncio
import base64
import struct
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import asyncpg
import httpx
import structlog

from tokensage.config import Settings
from tokensage.net.breaker import breaker
from tokensage.resolve import metaplex
from tokensage.resolve.fees import CreatorFee, resolve_creator_fee, sharing_config_pda
from tokensage.resolve.pump_ca import (
    PUMP_AMM_PROGRAM,
    PUMP_PROGRAM,
    bonding_curve_pda,
    canonical_pool_pda,
    decode_bonding_curve,
    find_program_address,
    parse_ca,
)
from tokensage.resolve.pump_event import decode_create_event
from tokensage.resolve.rpc import RpcError, SolanaRpc
from tokensage.sources.pumpfun import GONE_S as PUMP_COIN_GONE_S
from tokensage.sources.pumpfun import URL as PUMP_COIN_URL
from tokensage.sources.pumpfun import route_gone as pump_route_gone

log = structlog.get_logger("resolve")

SPL_TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
TOKEN_PROGRAMS = {SPL_TOKEN: "spl-token", TOKEN_2022: "token-2022"}
SOL_MINT = "So11111111111111111111111111111111111111112"
GLOBAL_DISC = bytes([167, 232, 232, 177, 200, 108, 114, 127])
# pump.fun's long-standing initial_real_token_reserves; used only if the Global read fails.
FALLBACK_INITIAL_REAL_TOKEN_RESERVES = 793_100_000_000_000
HISTORY_MAX_PAGES = 5


class ResolveError(Exception):
    """A definitive answer about the CA that maps to an API error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code  # token_not_found | not_a_token_mint | not_pumpfun


@dataclass
class Resolved:
    mint: str
    token_program: str  # spl-token | token-2022
    is_pumpfun: bool
    name: str | None
    symbol: str | None
    uri: str | None
    creator: str | None
    bonding_curve: str | None
    complete: bool | None
    curve_progress: float | None
    is_mayhem: bool | None
    quote_mint: str | None
    created_at: datetime | None
    created_at_source: str | None
    onchain_metadata_source: str | None  # token2022 | metaplex | das | none
    # rules 0.19.0: `creator` is the creator *wallet*. The bonding curve's creator field
    # can be a PDA (a fee-sharing config, the holder-rewards PDA); it is kept here as is.
    creator_onchain: str | None = None
    creator_kind: str | None = None  # wallet | sharing_config | holder_rewards_pda | unknown
    creator_fee: CreatorFee | None = None
    graduated_pool: str | None = None  # the PumpSwap pool, once the curve completed


# ----------------------------------------------------------------- helpers


def _global_pda() -> str:
    return find_program_address([b"global"], PUMP_PROGRAM)[0]


_initial_real_cache: int | None = None


async def initial_real_token_reserves(rpc: SolanaRpc) -> int:
    global _initial_real_cache
    if _initial_real_cache:
        return _initial_real_cache
    try:
        acc = await rpc.get_account_info(_global_pda(), encoding="base64")
        if acc:
            data = base64.b64decode(acc["data"][0])
            if data[:8] == GLOBAL_DISC and len(data) >= 8 + 1 + 64 + 24:
                off = 8 + 1 + 32 + 32 + 8 + 8
                (val,) = struct.unpack_from("<Q", data, off)
                if val > 0:
                    _initial_real_cache = val
                    return val
    except RpcError as e:
        log.warning("resolve.global_read_failed", error=str(e))
    return FALLBACK_INITIAL_REAL_TOKEN_RESERVES


# on-chain strings are creator-controlled bytes: the same limits as the metadata JSON fields
_META_LIMITS = {"name": 256, "symbol": 64, "uri": 2048}


def _clean_onchain(meta: dict[str, str] | None) -> dict[str, str] | None:
    """NUL, lone surrogates and other control characters out, length capped, so a hostile
    name/symbol/uri cannot make persist() fail (Postgres rejects U+0000, asyncpg rejects
    surrogates) and the coin unanalysable. Applies to every source (Token-2022, Metaplex, DAS)."""
    if meta is None:
        return None
    out: dict[str, str] = {}
    for k, limit in _META_LIMITS.items():
        v = str(meta.get(k) or "").encode("utf-8", "replace").decode("utf-8")
        # other control characters become spaces (a newline in a name keeps its word
        # boundary, as it does when the same name comes from the metadata JSON)
        v = "".join(ch if ord(ch) >= 0x20 and ord(ch) != 0x7F else " " for ch in v if ch != "\x00")
        out[k] = " ".join(v.split())[:limit]
    return out


def _token2022_metadata(parsed_info: dict) -> dict[str, str] | None:
    for ext in parsed_info.get("extensions") or []:
        if ext.get("extension") == "tokenMetadata":
            st = ext.get("state") or {}
            return {
                "name": str(st.get("name") or "").strip(),
                "symbol": str(st.get("symbol") or "").strip(),
                "uri": str(st.get("uri") or "").strip(),
            }
    return None


def _quote_label(quote_mint: str | None) -> str | None:
    if quote_mint is None:
        return None
    if quote_mint == "1" * 32 or quote_mint == SOL_MINT or set(quote_mint) == {"1"}:
        return "SOL"
    return quote_mint


def _raw_bytes(acc: dict) -> bytes:
    """Account data as bytes. Accounts with no jsonParsed parser (the bonding curve, Metaplex
    metadata) come back as ["<base64>", "base64"] whichever encoding was asked."""
    data = acc.get("data")
    if not isinstance(data, list) or not data:
        raise ValueError("account data is not base64-encoded")
    return base64.b64decode(data[0])


async def _onchain_metadata(
    rpc: SolanaRpc,
    mint: str,
    token_program: str,
    info: dict,
    metaplex_acc: dict | None = None,
    metaplex_read: bool = False,
) -> tuple[dict[str, str] | None, str]:
    """name / symbol / uri from the Token-2022 extension, the Metaplex PDA, or DAS.
    metaplex_read: the caller already read the Metaplex PDA into metaplex_acc (None when the
    account does not exist); otherwise it is read here if needed."""
    meta: dict[str, str] | None = None
    meta_source = "none"
    if token_program == "token-2022":
        meta = _token2022_metadata(info)
        meta_source = "token2022" if meta else "none"
    if meta is None:
        # a Token-2022 mint without the metadata extension can still carry a Metaplex PDA
        # (non-pump T22 tokens, pair tokens); it came back in the same batched read
        md_acc = (
            await rpc.get_account_info(metaplex.metadata_pda(mint), encoding="base64")
            if not metaplex_read
            else metaplex_acc
        )
        if md_acc:
            try:
                meta = metaplex.decode_metadata(_raw_bytes(md_acc))
                meta_source = "metaplex"
            except (ValueError, struct.error):
                meta = None
    if meta is None or not meta.get("uri"):
        asset = await rpc.get_asset(mint)
        content = (asset or {}).get("content") or {}
        if content.get("json_uri") or content.get("metadata"):
            md = content.get("metadata") or {}
            meta = {
                "name": str(md.get("name") or (meta or {}).get("name") or "").strip(),
                "symbol": str(md.get("symbol") or (meta or {}).get("symbol") or "").strip(),
                "uri": str(content.get("json_uri") or (meta or {}).get("uri") or "").strip(),
            }
            meta_source = "das"
    return _clean_onchain(meta), meta_source


async def read_mint_metadata(rpc: SolanaRpc, mint: str) -> dict[str, str] | None:
    """Name / symbol / uri of any SPL or Token-2022 mint (e.g. a pair token), or None when
    the address is not a mint or carries no metadata."""
    return (await read_pair_mint(rpc, mint))[0]


async def read_pair_mint(rpc: SolanaRpc, mint: str) -> tuple[dict[str, str] | None, bool]:
    """read_mint_metadata, and whether the mint is a pump.fun coin (it has a pump.fun
    bonding curve, graduated or not; many have no "pump" suffix)."""
    # one call for the mint, its Metaplex PDA and its bonding curve (1 credit instead of 3)
    acc, md_acc, curve_acc = await rpc.get_multiple_accounts(
        [mint, metaplex.metadata_pda(mint), bonding_curve_pda(mint)], encoding="jsonParsed"
    )
    pumpfun = bool(curve_acc and curve_acc.get("owner") == PUMP_PROGRAM)
    if acc is None:
        return None, False
    token_program = TOKEN_PROGRAMS.get(acc.get("owner") or "")
    parsed = acc.get("data") if isinstance(acc.get("data"), dict) else None
    if token_program is None or not parsed or parsed.get("parsed", {}).get("type") != "mint":
        return None, False
    try:
        meta, _ = await _onchain_metadata(
            rpc,
            mint,
            token_program,
            parsed["parsed"]["info"],
            metaplex_acc=md_acc,
            metaplex_read=True,
        )
    except RpcError as e:
        # the curve answer is already paid for: keep it when only the DAS read failed
        log.info("resolve.pair_metadata_failed", mint=mint, error=str(e)[:120])
        return None, pumpfun
    return meta, pumpfun


# ----------------------------------------------------------------- creation time


PUMP_COINS_SOURCE = "pumpfun_coins"
PUMP_COINS_TIMEOUT_S = 6.0
# A 403 is Cloudflare refusing this egress, not the coin: every analysis would ask again and
# get the same refusal, so the route stays off this long before one probe is let through.
PUMP_COINS_BLOCKED_S = 60.0
PUMP_COINS_GONE_S = PUMP_COIN_GONE_S


async def _created_from_frontend_api(
    http: httpx.AsyncClient, mint: str
) -> tuple[datetime | None, str | None]:
    """pump.fun's creation time (and creator) for the coin; (None, None) when it does not
    answer, or while its breaker is open (the answer a failed call gives)."""
    src = PUMP_COINS_SOURCE
    if not breaker.allow_probe(src, PUMP_COINS_TIMEOUT_S):
        return None, None
    try:
        r = await http.get(
            PUMP_COIN_URL.format(mint=mint),
            headers={"Origin": "https://pump.fun"},
            timeout=PUMP_COINS_TIMEOUT_S,
        )
    except httpx.HTTPError:
        breaker.failure(src)
        return None, None
    if r.status_code == 403:
        breaker.open_for(src, PUMP_COINS_BLOCKED_S)
        return None, None
    if r.status_code == 429 or r.status_code >= 500:
        breaker.failure(src)
        return None, None
    if pump_route_gone(r):
        # pump.fun removed the route (coins-v2 went this way on 2026-11-16): the answer is not
        # about this coin, and asking again for every analysis only repeats it
        breaker.open_for(src, PUMP_COINS_GONE_S)
        log.error("resolve.pump_coins_route_gone", status=r.status_code)
        return None, None
    breaker.success(src)  # the API answered; a 404 is about this coin
    if r.status_code != 200:
        return None, None
    try:
        j = r.json()
    except ValueError:
        return None, None
    if not isinstance(j, dict):
        return None, None
    if isinstance(j.get("mint"), str) and j["mint"] != mint:
        return None, None  # someone else's coin
    ts = j.get("created_timestamp")
    created = None
    if isinstance(ts, int | float) and ts > 0:
        try:
            created = datetime.fromtimestamp(ts / 1000, tz=UTC)
        except (OverflowError, ValueError, OSError):  # out of range for a datetime
            created = None
    creator = j.get("creator") if isinstance(j.get("creator"), str) else None
    return created, creator


async def _created_from_history(
    rpc: SolanaRpc, bonding_curve: str, mint: str
) -> tuple[datetime | None, str | None, dict | None]:
    """Walk the bonding curve's signatures back to the oldest and decode its CreateEvent."""
    before: str | None = None
    oldest: dict | None = None
    for _ in range(HISTORY_MAX_PAGES):
        page = await rpc.get_signatures(bonding_curve, before=before)
        if not page:
            break
        oldest = page[-1]
        before = oldest["signature"]
        if len(page) < 1000:
            break
    else:
        return None, None, None  # too much history; give up (caller reports null)
    if not oldest:
        return None, None, None
    tx = await rpc.get_transaction(oldest["signature"])
    event = None
    meta = (tx or {}).get("meta") or {}  # "meta": null happens on some providers
    for line in meta.get("logMessages") or []:
        if line.startswith("Program data: "):
            try:
                ev = decode_create_event(line[len("Program data: ") :])
            except Exception:  # noqa: BLE001
                ev = None
            if ev and ev.get("mint") == mint:
                event = ev
                break
    bt = (tx or {}).get("blockTime") or oldest.get("blockTime")
    if event:
        # early CreateEvent layouts have no timestamp field: fall back to the block time
        ts = event.get("timestamp") or bt
        return (datetime.fromtimestamp(ts, tz=UTC) if ts else None), event.get("creator"), event
    return (datetime.fromtimestamp(bt, tz=UTC) if bt else None), None, None


async def _all(*tasks: asyncio.Future[Any]) -> None:
    """Wait for every task; on the first failure cancel and wait out the rest (one of them may
    be using the job's connection), then raise it."""
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


# ----------------------------------------------------------------- main


async def resolve(
    conn: asyncpg.Connection,
    rpc: SolanaRpc,
    http: httpx.AsyncClient,
    settings: Settings,
    raw_ca: str,
    created_hint: datetime | None = None,
) -> Resolved:
    """created_hint: a creation time the API caller supplied. Used instead of the frontend
    API and the (RPC-expensive) signature-history lookup when nothing better is stored."""
    mint = parse_ca(raw_ca)

    # 1. mint, bonding curve, Metaplex PDA, the pump-fees sharing config and the SOL
    # PumpSwap pool a completed curve migrates into, in one call (1 RPC credit instead of
    # 2-5). Accounts with no jsonParsed parser come back base64.
    curve_addr = bonding_curve_pda(mint)
    sol_pool = canonical_pool_pda(mint)
    acc, curve_acc, md_acc, sharing_acc, pool_acc = await rpc.get_multiple_accounts(
        [mint, curve_addr, metaplex.metadata_pda(mint), sharing_config_pda(mint), sol_pool],
        encoding="jsonParsed",
    )
    if acc is None:
        raise ResolveError("token_not_found", "no account found on-chain for this address")
    owner = acc.get("owner")
    token_program = TOKEN_PROGRAMS.get(owner or "")
    parsed = acc.get("data") if isinstance(acc.get("data"), dict) else None
    ptype = (parsed or {}).get("parsed", {}).get("type") if parsed else None
    if token_program is None or ptype != "mint":
        raise ResolveError(
            "not_a_token_mint",
            f"account is not an SPL/Token-2022 mint (owner={owner}, type={ptype})",
        )
    info = parsed["parsed"]["info"]  # type: ignore[index]

    # 2. bonding curve
    curve: dict | None = None
    if curve_acc and curve_acc.get("owner") == PUMP_PROGRAM:
        try:
            curve = decode_bonding_curve(_raw_bytes(curve_acc))
        except ValueError:
            curve = None
    is_pumpfun = curve is not None
    if not is_pumpfun and not settings.accept_non_pump:
        raise ResolveError("not_pumpfun", "mint has no pump.fun bonding curve")

    complete = curve_progress = creator = quote_mint = is_mayhem = None
    graduated_pool: str | None = None
    creator_onchain = creator_kind = None
    creator_fee: CreatorFee | None = None

    # The stored row first (one indexed read): it says whether the creation time still has
    # to be looked up. The steps after it don't depend on each other and ran one after another,
    # each an RPC or HTTP round trip: the curve's state (and graduated pool), the creator fee,
    # the on-chain metadata and the frontend API's creation time now run together. Only the
    # fee lookup uses `conn`, so the connection is never shared between them.
    row = await conn.fetchrow(
        "select created_at, created_at_source, creator from token where mint=$1", mint
    )
    need_created = not (row and row["created_at"] and row["created_at_source"] != "hints")

    async def curve_part() -> tuple[bool | None, float | None, str | None]:
        assert curve is not None
        done, progress = await _curve_state(rpc, curve)
        pool = await _graduated_pool(rpc, mint, curve, sol_pool, pool_acc) if done else None
        return done, progress, pool

    async def fee_part() -> CreatorFee:
        assert curve is not None
        return await resolve_creator_fee(
            mint,
            curve,
            sharing_acc if sharing_acc and sharing_acc.get("owner") else None,
            rpc=rpc,
            conn=conn,
            cache_max_age=timedelta(days=settings.fee_recipient_cache_days),
        )

    async def frontend_part() -> tuple[datetime | None, str | None]:
        if not (need_created and is_pumpfun):
            return None, None
        return await _created_from_frontend_api(http, mint)

    meta_task = _onchain_metadata(
        rpc, mint, token_program, info, metaplex_acc=md_acc, metaplex_read=True
    )
    if curve:
        curve_t = asyncio.ensure_future(curve_part())
        fee_t = asyncio.ensure_future(fee_part())
        meta_t = asyncio.ensure_future(meta_task)
        fe_t = asyncio.ensure_future(frontend_part())
        await _all(curve_t, fee_t, meta_t, fe_t)
        complete, curve_progress, graduated_pool = curve_t.result()
        creator_fee = fee_t.result()
        meta, meta_source = meta_t.result()
        fe = fe_t.result()
        creator = curve.get("creator")
        if creator and set(creator) == {"1"}:
            creator = None
        creator_onchain = creator
        is_mayhem = curve.get("is_mayhem_mode")
        quote_mint = _quote_label(curve.get("quote_mint")) or "SOL"
        # where the creator fee goes; the curve's creator may be a PDA rather than a wallet
        if creator_fee.mechanism == "sharing_config":
            creator_kind = "sharing_config"
            creator = creator_fee.admin  # the wallet that opted the coin into fee sharing
        elif creator_fee.mechanism == "holder_rewards":
            creator_kind = "holder_rewards_pda"
            creator = None  # a pump.fun-controlled PDA; the launch wallet is found below
        else:
            creator_kind = "wallet" if creator else "unknown"
    else:
        meta_t = asyncio.ensure_future(meta_task)
        fe_t = asyncio.ensure_future(frontend_part())
        await _all(meta_t, fe_t)
        meta, meta_source = meta_t.result()
        fe = fe_t.result()

    # creation time + creator
    created: datetime | None = None
    created_src: str | None = None
    if row and row["creator"] and row["creator"] != creator_onchain:
        # a row stored by older rules may hold the curve's PDA as creator: never reuse that
        creator = creator or row["creator"]
    if row and row["created_at"] and row["created_at_source"] != "hints":
        created, created_src = row["created_at"], row["created_at_source"]
    if created is None and is_pumpfun:
        c, cr = fe
        if c:
            created, created_src = c, "frontend_api"
            creator = creator or cr
    # A caller's hint (now or stored earlier) only stands in for the expensive signature
    # history, and is replaced as soon as a real source answers (see persist()).
    if created is None and created_hint is not None:
        created, created_src = created_hint, "hints"
    if created is None and row and row["created_at"]:
        created, created_src = row["created_at"], row["created_at_source"]
    if created is None and is_pumpfun:
        try:
            c, cr, _ev = await _created_from_history(rpc, curve_addr, mint)
        except RpcError as e:
            log.warning("resolve.history_failed", mint=mint, error=str(e))
            c, cr = None, None
        if c:
            created, created_src = c, "rpc_history"
            creator = creator or cr

    res = Resolved(
        mint=mint,
        token_program=token_program,
        is_pumpfun=is_pumpfun,
        name=(meta or {}).get("name") or None,
        symbol=(meta or {}).get("symbol") or None,
        uri=(meta or {}).get("uri") or None,
        creator=creator,
        bonding_curve=curve_addr if is_pumpfun else None,
        complete=complete,
        curve_progress=curve_progress,
        graduated_pool=graduated_pool,
        is_mayhem=is_mayhem,
        quote_mint=quote_mint,
        created_at=created,
        created_at_source=created_src,
        onchain_metadata_source=meta_source,
        creator_onchain=creator_onchain,
        creator_kind=creator_kind,
        creator_fee=creator_fee,
    )
    await persist(conn, res)
    return res


async def _graduated_pool(
    rpc: SolanaRpc, mint: str, curve: dict, sol_pool: str, sol_pool_acc: dict | None
) -> str | None:
    """The canonical PumpSwap pool of a completed curve, when it exists on-chain. Coins that
    graduated before PumpSwap (to Raydium) have none. A SOL pair was read in the batch; a coin
    quoted in another token costs one more read."""
    quote = _quote_label(curve.get("quote_mint"))
    if quote is None or quote == "SOL":
        pool, acc = sol_pool, sol_pool_acc
    else:
        pool = canonical_pool_pda(mint, quote)
        try:
            acc = await rpc.get_account_info(pool, encoding="base64")
        except RpcError as e:
            log.info("resolve.pool_failed", mint=mint, error=str(e)[:120])
            return None
    return pool if acc and acc.get("owner") == PUMP_AMM_PROGRAM else None


async def _curve_state(rpc: SolanaRpc, curve: dict) -> tuple[bool, float | None]:
    complete = bool(curve.get("complete"))
    progress: float | None = None
    real = curve.get("real_token_reserves")
    if real is not None:
        init = await initial_real_token_reserves(rpc)
        progress = max(0.0, min(1.0, 1 - real / init)) if init else None
        if complete:
            progress = 1.0
    return complete, progress


async def curves_now(
    conn: asyncpg.Connection,
    rpc: SolanaRpc | None,
    mints: list[str],
    max_age_s: int = 300,
    rpc_timeout_s: float | None = None,
) -> dict[str, tuple[bool | None, float | None, datetime | None]]:
    """Other coins' bonding curves, mint -> (complete, curve_progress, as_of): the stored
    state when fresher than max_age_s, else read on-chain (and stored back), all the stale
    ones in one getMultipleAccounts (1 RPC credit for up to 100 instead of one each). A
    failed read falls back to the stored state; one that times out (rpc_timeout_s) leaves
    the coins it was for out. Coins with no answer are absent."""
    mints = list(dict.fromkeys(mints))
    if not mints:
        return {}
    rows = {
        r["mint"]: r
        for r in await conn.fetch(
            "select mint, complete, curve_progress, updated_at from token_market"
            " where mint = any($1::text[])",
            mints,
        )
    }
    now = datetime.now(UTC)
    out: dict[str, tuple[bool | None, float | None, datetime | None]] = {}
    stale: list[str] = []
    for mint in mints:
        row = rows.get(mint)
        if row and row["updated_at"] and (now - row["updated_at"]).total_seconds() <= max_age_s:
            out[mint] = (row["complete"], row["curve_progress"], row["updated_at"])
        else:
            stale.append(mint)
    if not stale:
        return out
    fresh: dict[str, tuple[bool, float | None]] = {}

    async def read(rpc: SolanaRpc) -> None:
        accs: list = []
        try:
            accs = await rpc.get_multiple_accounts([bonding_curve_pda(m) for m in stale])
        except (RpcError, ValueError) as e:
            log.info("curve_now.failed", mints=stale, error=str(e)[:120])
        for mint, acc in zip(stale, accs, strict=False):
            try:
                if acc and acc.get("owner") == PUMP_PROGRAM:
                    curve = decode_bonding_curve(base64.b64decode(acc["data"][0]))
                    # may read pump.fun's Global account: inside the same time bound
                    fresh[mint] = await _curve_state(rpc, curve)
            except (RpcError, ValueError, KeyError, IndexError, TypeError) as e:
                log.info("curve_now.failed", mint=mint, error=str(e)[:120])

    if rpc is not None:
        try:
            await (asyncio.wait_for(read(rpc), rpc_timeout_s) if rpc_timeout_s else read(rpc))
        except TimeoutError:
            log.info("curve_now.timeout", mints=stale)
            return out
    if fresh:
        # store back only coins TokenSage knows (token_market rows reference token)
        unknown = [m for m in fresh if m not in rows]
        known = set(rows)
        if unknown:
            known |= {
                r["mint"]
                for r in await conn.fetch(
                    "select mint from token where mint = any($1::text[])", unknown
                )
            }
        keep = [m for m in fresh if m in known]
        if keep:
            await conn.execute(
                """insert into token_market (mint, complete, curve_progress, updated_at)
                   select m, c, p, $4 from unnest($1::text[], $2::bool[], $3::float8[])
                     as u(m, c, p)
                   on conflict (mint) do update set complete=excluded.complete,
                     curve_progress=excluded.curve_progress,
                     updated_at=excluded.updated_at""",
                keep,
                [fresh[m][0] for m in keep],
                [fresh[m][1] for m in keep],
                now,
            )
    for mint in stale:
        if mint in fresh:
            out[mint] = (fresh[mint][0], fresh[mint][1], now)
        elif (row := rows.get(mint)) is not None:
            out[mint] = (row["complete"], row["curve_progress"], row["updated_at"])
    return out


async def persist(conn: asyncpg.Connection, r: Resolved) -> None:
    await conn.execute(
        """
        insert into token (mint, name, symbol, uri, creator, bonding_curve, token_program,
                           quote_mint, is_pumpfun, is_mayhem, created_at,
                           created_at_source, seen_by)
        values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,'{request}')
        on conflict (mint) do update set
          name = coalesce(token.name, excluded.name),
          symbol = coalesce(token.symbol, excluded.symbol),
          uri = coalesce(token.uri, excluded.uri),
          creator = coalesce(excluded.creator,
                             case when token.creator = $13 then null else token.creator end),
          bonding_curve = coalesce(token.bonding_curve, excluded.bonding_curve),
          token_program = excluded.token_program,
          quote_mint = coalesce(excluded.quote_mint, token.quote_mint),
          is_pumpfun = excluded.is_pumpfun,
          is_mayhem = coalesce(excluded.is_mayhem, token.is_mayhem),
          created_at = case
            when token.created_at is null
              or (token.created_at_source = 'hints'
                  and coalesce(excluded.created_at_source, 'hints') <> 'hints')
            then excluded.created_at else token.created_at end,
          created_at_source = case
            when token.created_at is null
              or (token.created_at_source = 'hints'
                  and coalesce(excluded.created_at_source, 'hints') <> 'hints')
            then excluded.created_at_source else token.created_at_source end,
          seen_by = case when 'request' = any(token.seen_by) then token.seen_by
                         else token.seen_by || '{request}' end
        """,
        r.mint,
        r.name,
        r.symbol,
        r.uri,
        r.creator,
        r.bonding_curve,
        r.token_program,
        r.quote_mint,
        r.is_pumpfun,
        r.is_mayhem,
        r.created_at,
        r.created_at_source,
        r.creator_onchain,
    )
    await conn.execute(
        """
        insert into token_market (mint, complete, curve_progress, updated_at)
        values ($1,$2,$3, now())
        on conflict (mint) do update set complete=excluded.complete,
          curve_progress=excluded.curve_progress, updated_at=now()
        """,
        r.mint,
        r.complete,
        r.curve_progress,
    )
