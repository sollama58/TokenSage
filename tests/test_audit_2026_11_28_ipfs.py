"""Audit 2026-11-28, TS-7: IPFS calls are counted under the gateway that answered.

A quarter of IPFS calls failed and the meter had one row for all of them, so nothing could say
which gateway was refusing. The fix order (which gateway goes first) waits on these counts.
"""

from __future__ import annotations

import httpx
import pytest

from tokensage.net import metrics


@pytest.fixture(autouse=True)
def _fresh_meter() -> None:
    metrics.meter.rows.clear()
    metrics.meter._sec.clear()
    metrics.meter.configure(
        rpc_url="", ipfs_gateways=["https://gw1.test", "https://gw2.test"], costs=""
    )


def _rows() -> dict[tuple[str, str], metrics.Counter]:
    return {(s, m): c for (_, s, m), c in metrics.meter.rows.items()}


@pytest.mark.asyncio
async def test_each_ipfs_gateway_has_its_own_row() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # the first gateway refuses a CID it did not pin; the second serves it
        return httpx.Response(403 if request.url.host == "gw1.test" else 200, json={})

    transport = metrics.MeteredTransport(httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport) as http:
        await http.get("https://gw1.test/ipfs/a")
        await http.get("https://GW1.test/ipfs/b")
        await http.get("https://gw2.test/ipfs/a")
        # a host a token names is not a gateway: it stays under "other", by HTTP method
        await http.get("https://ipfs.attacker.example/ipfs/a")
    rows = _rows()
    assert set(rows) == {("ipfs", "gw1.test"), ("ipfs", "gw2.test"), ("other", "GET")}
    assert (rows[("ipfs", "gw1.test")].calls, rows[("ipfs", "gw1.test")].errors) == (2, 2)
    assert (rows[("ipfs", "gw2.test")].calls, rows[("ipfs", "gw2.test")].errors) == (1, 0)


@pytest.mark.asyncio
async def test_a_gateway_that_cannot_be_reached_counts_against_itself() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    transport = metrics.MeteredTransport(httpx.MockTransport(handler))
    async with httpx.AsyncClient(transport=transport) as http:
        with pytest.raises(httpx.ConnectError):
            await http.get("https://gw2.test/ipfs/a")
    assert _rows()[("ipfs", "gw2.test")].errors == 1
