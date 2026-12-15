"""Minimal Solana JSON-RPC client over httpx. Only the calls the resolver needs."""

from __future__ import annotations

import time
from typing import Any

import httpx

from tokensage.net import metrics

# The newest transaction format getTransaction may return; see SolanaRpc.get_transaction.
MAX_TRANSACTION_VERSION = 1


class RpcError(Exception):
    def __init__(
        self,
        message: str,
        code: int | None = None,
        retryable: bool = True,
        http_status: int | None = None,
    ):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.http_status = http_status  # None: no HTTP response (transport error)


class SolanaRpc:
    def __init__(self, url: str, client: httpx.AsyncClient, commitment: str = "confirmed"):
        if not url:
            raise RpcError("SOLANA_RPC_URL is not configured", retryable=False)
        self.url = url
        self.client = client
        self.commitment = commitment
        self._id = 0

    async def call(self, method: str, params: list[Any] | dict[str, Any]) -> Any:
        """One JSON-RPC call, metered under solana_rpc with its Helius credit cost. A call
        counts as billed when the provider answered it (a result or a JSON-RPC error); HTTP
        errors, 429s and transport errors are counted as calls but not as credits."""
        t0 = time.perf_counter()
        status: int | None = None
        ok = False
        try:
            result = await self._call(method, params)
            ok = True
            return result
        except RpcError as e:
            status = e.http_status
            raise
        finally:
            billed = ok or status == 200
            metrics.meter.record(
                "solana_rpc",
                method,
                ok=ok,
                ms=(time.perf_counter() - t0) * 1000,
                rate_limited=status == 429,
                credits=metrics.credits_for(method) if billed else 0,
            )

    async def _call(self, method: str, params: list[Any] | dict[str, Any]) -> Any:
        self._id += 1
        body = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params}
        try:
            r = await self.client.post(self.url, json=body)
        except httpx.HTTPError as e:
            raise RpcError(f"rpc transport error: {type(e).__name__}: {e}") from e
        if r.status_code == 429:
            raise RpcError("rpc rate limited (429)", http_status=429)
        if r.status_code >= 500:
            raise RpcError(f"rpc http {r.status_code}", http_status=r.status_code)
        if r.status_code != 200:
            raise RpcError(
                f"rpc http {r.status_code}: {r.text[:200]}",
                retryable=False,
                http_status=r.status_code,
            )
        try:
            data = r.json()
        except ValueError as e:  # e.g. an HTML error page from a proxy with status 200
            raise RpcError(f"rpc returned non-JSON: {r.text[:120]!r}", http_status=200) from e
        if not isinstance(data, dict):
            raise RpcError(f"rpc returned unexpected JSON: {str(data)[:120]}", http_status=200)
        if "error" in data:
            err = data["error"] or {}
            code = err.get("code")
            # -32601 method not found (e.g. no DAS on this provider): not retryable
            raise RpcError(
                f"rpc error {code}: {err.get('message')}",
                code=code,
                retryable=code != -32601,
                http_status=200,
            )
        return data.get("result")

    async def get_account_info(self, pubkey: str, encoding: str = "jsonParsed") -> dict | None:
        res = await self.call(
            "getAccountInfo", [pubkey, {"encoding": encoding, "commitment": self.commitment}]
        )
        return (res or {}).get("value")

    async def get_multiple_accounts(
        self,
        pubkeys: list[str],
        encoding: str = "base64",
        data_slice: tuple[int, int] | None = None,
    ) -> list:
        opts: dict[str, Any] = {"encoding": encoding, "commitment": self.commitment}
        if data_slice is not None:
            # (offset, length): only that window of each account's data is returned
            opts["dataSlice"] = {"offset": data_slice[0], "length": data_slice[1]}
        res = await self.call("getMultipleAccounts", [pubkeys, opts])
        value = (res or {}).get("value") or [None] * len(pubkeys)
        if len(value) != len(pubkeys):
            raise RpcError(f"getMultipleAccounts returned {len(value)} of {len(pubkeys)} accounts")
        return value

    async def get_asset(self, mint: str) -> dict | None:
        """DAS getAsset (Helius and some others). Returns None when unsupported.

        DAS takes named params (an object), not a positional list: Helius answered the list
        form with -32602 "invalid type: map, expected a string" on every call, each one billed
        and each failing its analyze job. Any JSON-RPC error is a fallback lookup's miss, not a
        reason to fail the job; transport errors and 429s still raise so the job is retried."""
        try:
            return await self.call("getAsset", {"id": mint})
        except RpcError as e:
            if e.code is not None or not e.retryable:
                return None
            raise

    async def get_signatures(
        self, address: str, before: str | None = None, limit: int = 1000
    ) -> list[dict]:
        opts: dict[str, Any] = {"limit": limit, "commitment": self.commitment}
        if before:
            opts["before"] = before
        return await self.call("getSignaturesForAddress", [address, opts]) or []

    async def get_transaction(self, signature: str) -> dict | None:
        """Version 1 transactions appear on mainnet (Helius credit audit 2026-12-15: 26 of 50
        recent Pump.fun program transactions). Asked for at most version 0, the RPC answers one
        with -32015 instead of the transaction: from 2026-12-02 that failed about half the
        creation-time walks, each billed, each repeated on the coin's next read. The fields read
        here (blockTime, meta.logMessages) are the same in every version."""
        return await self.call(
            "getTransaction",
            [
                signature,
                {
                    "encoding": "json",
                    "commitment": self.commitment,
                    "maxSupportedTransactionVersion": MAX_TRANSACTION_VERSION,
                },
            ],
        )
