"""Audit 2026-11-28, TS-3: the shared HTTP pool's own counts are read and logged.

The pool filled again on 11-27 and nothing recorded which connections were held, or for which
hosts, so the leak is still not found. These pin what a reading says, and that it reads the real
httpcore pool the worker's client sits on.
"""

from __future__ import annotations

import httpcore
import pytest

from tokensage.analyzer import Context
from tokensage.config import Settings
from tokensage.net import metrics


class _Conn:
    def __init__(self, host: bytes, *, idle: bool = False, closed: bool = False) -> None:
        self._origin = httpcore.Origin(b"https", host, 443)
        self.idle = idle
        self.closed = closed

    def is_idle(self) -> bool:
        return self.idle

    def is_closed(self) -> bool:
        return self.closed


class _Request:
    def __init__(self, queued: bool) -> None:
        self.queued = queued

    def is_queued(self) -> bool:
        return self.queued


class _Pool:
    def __init__(self, connections: list[_Conn], requests: list[_Request]) -> None:
        self.connections = connections
        self._requests = requests


def test_a_reading_counts_the_pool_and_names_the_hosts_held_past_a_jobs_allowance() -> None:
    stuck = _Conn(b"slow-gateway.example")
    also_stuck = _Conn(b"slow-gateway.example")
    working = _Conn(b"mainnet.helius-rpc.com")
    resting = _Conn(b"api.dexscreener.com", idle=True)
    gone = _Conn(b"old.example", closed=True)
    pool = _Pool(
        [stuck, also_stuck, working, resting, gone],
        [_Request(True), _Request(True), _Request(False)],
    )
    gauge = metrics.PoolGauge()

    first = gauge.read(pool, held_s=300, now=0.0)
    assert first == {
        "connections": 5,
        "in_use": 3,
        "idle": 1,
        "waiting": 2,
        "held": 0,
        "held_hosts": {},
    }
    # the RPC connection is handed back and taken again; the other two never come back
    working.idle = True
    assert gauge.read(pool, held_s=300, now=120.0)["held"] == 0  # type: ignore[index]
    working.idle = False
    late = gauge.read(pool, held_s=300, now=300.0)
    assert late is not None
    assert late["held"] == 2
    assert late["held_hosts"] == {"slow-gateway.example": 2}
    # a connection that went idle in between starts its count again
    assert gauge.read(pool, held_s=300, now=599.0)["held_hosts"] == {  # type: ignore[index]
        "slow-gateway.example": 2
    }
    assert gauge.read(pool, held_s=300, now=600.0)["held_hosts"] == {  # type: ignore[index]
        "slow-gateway.example": 2,
        "mainnet.helius-rpc.com": 1,
    }


def test_a_host_is_made_safe_for_the_log_and_the_list_is_capped() -> None:
    hostile = _Conn(b"evil\n\x1b[31m.example" + b"a" * 200)
    pool = _Pool([hostile] + [_Conn(f"h{i}.example".encode()) for i in range(20)], [])
    gauge = metrics.PoolGauge()
    gauge.read(pool, held_s=10, now=0.0)
    reading = gauge.read(pool, held_s=10, now=10.0)
    assert reading is not None
    assert reading["held"] == 21
    hosts = reading["held_hosts"]
    assert isinstance(hosts, dict)
    assert len(hosts) == metrics.POOL_HELD_HOSTS
    for host in hosts:
        assert len(host) <= metrics.POOL_HOST_CHARS
        assert "\n" not in host and "\x1b" not in host


def test_a_pool_it_cannot_read_gives_nothing_and_never_raises() -> None:
    gauge = metrics.PoolGauge()
    assert gauge.read(None, held_s=300) is None
    assert gauge.read(object(), held_s=300) is None


@pytest.mark.asyncio
async def test_it_reads_the_real_pool_under_the_workers_client() -> None:
    ctx = Context.create(Settings())
    try:
        pool = ctx.http_pool()
        # httpcore's pool, with the two things a reading uses: a rename in an upgrade fails here
        assert isinstance(pool, httpcore.AsyncConnectionPool)
        assert hasattr(pool, "_requests")
        assert metrics.PoolGauge().read(pool, held_s=300) == {
            "connections": 0,
            "in_use": 0,
            "idle": 0,
            "waiting": 0,
            "held": 0,
            "held_hosts": {},
        }
    finally:
        await ctx.close()


@pytest.mark.asyncio
async def test_a_real_connection_reads_in_use_while_its_response_is_open_then_idle() -> None:
    backend = httpcore.AsyncMockBackend(
        [b"HTTP/1.1 200 OK\r\n", b"Content-Length: 2\r\n", b"\r\n", b"ok"]
    )
    gauge = metrics.PoolGauge()
    async with httpcore.AsyncConnectionPool(network_backend=backend) as pool:
        async with pool.stream("GET", "https://gateway.example/ipfs/a") as response:
            open_ = gauge.read(pool, held_s=300, now=0.0)
            assert open_ is not None
            assert (open_["connections"], open_["in_use"], open_["idle"]) == (1, 1, 0)
            held = gauge.read(pool, held_s=300, now=300.0)
            assert held is not None and held["held_hosts"] == {"gateway.example": 1}
            await response.aread()
        closed = gauge.read(pool, held_s=300, now=301.0)
        assert closed is not None
        assert (closed["in_use"], closed["idle"], closed["held"]) == (0, 1, 0)
