"""Helius credit audit 2026-12-15: the creation-time walk reads version 1 transactions.

Asked for at most version 0, the RPC answers a version 1 transaction with -32015 rather than the
transaction. From 2026-12-02 about half the walks failed that way (860 of 1,605 getTransaction
calls in a day, each billed), and each failure left the coin's created_at null for the next read
to walk again."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tokensage.resolve import resolver
from tokensage.resolve.rpc import SolanaRpc

RPC_URL = "https://rpc.test/"
CURVE = "Curve111111111111111111111111111111111111111"
MINT = "Mint1111111111111111111111111111111111111pump"
BLOCK_TIME = 1_765_000_000


def _chain(asked_versions: list[Any]) -> httpx.MockTransport:
    """A chain whose curve has one signature, the creation, in a version 1 transaction."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        method, params = body["method"], body["params"]
        if method == "getSignaturesForAddress":
            result: Any = [{"signature": "create-sig", "blockTime": BLOCK_TIME, "err": None}]
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": result})
        assert method == "getTransaction"
        asked = params[1].get("maxSupportedTransactionVersion")
        asked_versions.append(asked)
        if asked is None or asked < 1:
            err = {
                "code": -32015,
                "message": "Transaction version (1) is not supported by the requesting client.",
            }
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "error": err})
        tx = {
            "version": 1,
            "blockTime": BLOCK_TIME,
            "slot": 1,
            "meta": {"err": None, "logMessages": ["Program log: Instruction: Create"]},
            "transaction": {"message": {"accountKeys": [], "instructions": []}, "signatures": []},
        }
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body["id"], "result": tx})

    return httpx.MockTransport(handler)


@pytest.mark.asyncio
async def test_creation_walk_reads_a_version_1_transaction() -> None:
    asked: list[Any] = []
    async with httpx.AsyncClient(transport=_chain(asked)) as http:
        rpc = SolanaRpc(RPC_URL, http)
        created, creator, event = await resolver._created_from_history(rpc, CURVE, MINT)
    assert asked == [1]
    # No CreateEvent in the logs: the creation transaction's block time stands in, as before.
    assert created == datetime.fromtimestamp(BLOCK_TIME, tz=UTC)
    assert creator is None and event is None
