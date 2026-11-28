"""Caller-supplied metadata hints: skip the metadata fetch, never 404 a not-yet-visible mint,
treat every value as untrusted."""

from __future__ import annotations

import asyncio

import asyncpg
import httpx
import respx

from tests.conftest import API_KEY, needs_db
from tests.fixtures.chain import (
    CID_IMG,
    CID_META,
    MISSING,
    PNG,
    T22_MINT,
    FakeChain,
    install_web,
    metadata_json,
)
from tests.test_phase5_integration import make_client, router  # noqa: F401
from tokensage.api.schemas import TokenResponse

pytestmark = needs_db
META_URI = f"https://ipfs.io/ipfs/{CID_META}"
IMG = f"https://ipfs.io/ipfs/{CID_IMG}"
HINTS = {
    "name": "dog wif cap",
    "symbol": "cap",
    "description": "description from the caller",
    "image_url": IMG,
    "twitter": "https://x.com/dogwifcap",
    "created_at": "2026-10-01T12:00:00Z",
}


def _chain() -> FakeChain:
    c = FakeChain()
    c.add_t22_pump(T22_MINT, "dog wif cap", "cap", META_URI, progress=0.4)
    return c


def _count_meta(router: respx.MockRouter) -> list[int]:  # noqa: F811
    calls: list[int] = []

    def meta(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, content=metadata_json())

    # registered first, so it wins over install_web's metadata route on every gateway
    router.get(url__regex=rf".*/ipfs/{CID_META}$").mock(side_effect=meta)
    return calls


async def test_hints_skip_the_metadata_fetch(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    meta_calls = _count_meta(router)
    install_web(router, _chain())
    async with make_client(migrated_db) as c:
        r = await c.post(f"/v1/tokens/{T22_MINT}", params={"wait": 5}, json={"hints": HINTS})
    assert r.status_code == 200, r.text
    body = TokenResponse.model_validate(r.json())
    a = body.analysis
    assert body.status == "complete" and a is not None
    assert meta_calls == []  # no IPFS metadata round trip
    assert a.raw.description == "description from the caller"
    assert a.raw.twitter == "https://x.com/dogwifcap"
    assert a.image.status == "ok" and a.image.phash  # the hinted image was fetched and hashed
    assert "hints: metadata supplied by caller" in a.caveats
    prov = [e for e in a.evidence if e.kind == "provenance"]
    assert prov and prov[0].source == "hints:caller" and "description" in prov[0].detail
    assert any(e.source == "solana-rpc" for e in a.evidence)  # still verified on-chain
    assert a.created_at is not None and a.created_at.isoformat().startswith("2026-10-01T12:00")


async def test_mint_not_yet_on_chain_is_analysed_from_hints(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    install_web(router, _chain())
    async with make_client(migrated_db) as c:
        plain = await c.get(f"/v1/tokens/{MISSING}", params={"wait": 5})
        assert plain.status_code == 404  # without hints nothing changes
        r = await c.post(
            f"/v1/tokens/{MISSING}",
            params={"wait": 5, "refresh": "true"},
            json={"hints": {**HINTS, "name": "Peanut the Squirrel 2.0", "symbol": "PNUT2"}},
        )
    assert r.status_code == 200, r.text
    body = TokenResponse.model_validate(r.json())
    a = body.analysis
    assert body.status == "partial" and a is not None
    assert a.raw.name == "Peanut the Squirrel 2.0" and a.raw.symbol == "PNUT2"
    assert any(c.startswith("partial: mint not yet visible on-chain") for c in a.caveats)
    assert not any(e.source == "solana-rpc" for e in a.evidence)
    assert a.referent and "Peanut" in a.referent.label  # the engine still ran
    assert a.created_at is not None


def _rpc_down(router: respx.MockRouter, status: int | None) -> list[int]:  # noqa: F811
    """Every RPC call answers `status` (None: the connection fails). Returns the call log."""
    from tests.fixtures.chain import RPC

    calls: list[int] = []

    def down(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        if status is None:
            raise httpx.ConnectError("rpc down", request=request)
        return httpx.Response(status, text="refused")

    # the same route install_web registered: call this after it, and the side effect is replaced
    router.post(RPC).mock(side_effect=down)
    return calls


async def test_rpc_unavailable_is_analysed_from_hints(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    """Program audit 2026-11-28, TS-1: with the RPC refusing every call, a hinted read used
    to fail outright (six whole days of November 2026 had none). It is read from the hints."""
    install_web(router, _chain())
    rpc_calls = _rpc_down(router, 429)
    async with make_client(migrated_db) as c:
        r = await c.post(
            f"/v1/tokens/{T22_MINT}",
            params={"wait": 10},
            json={"hints": {**HINTS, "name": "Peanut the Squirrel 2.0", "symbol": "PNUT2"}},
        )
    assert r.status_code == 200, r.text
    body = TokenResponse.model_validate(r.json())
    a = body.analysis
    # partial, so it is redone once the RPC answers
    assert body.status == "partial" and a is not None
    assert a.raw.name == "Peanut the Squirrel 2.0" and a.raw.symbol == "PNUT2"
    assert a.raw.description == "description from the caller"
    assert any(c.startswith("partial: the chain could not be read") for c in a.caveats)
    assert not any(c.startswith("partial: mint not yet visible") for c in a.caveats)
    assert not any(e.source == "solana-rpc" for e in a.evidence)
    assert a.referent and "Peanut" in a.referent.label  # the engine still ran
    assert rpc_calls  # the chain was asked, and refused
    assert len(rpc_calls) < 10  # and not hammered


async def test_rpc_transport_failure_is_analysed_from_hints(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    install_web(router, _chain())
    _rpc_down(router, None)
    async with make_client(migrated_db) as c:
        r = await c.post(f"/v1/tokens/{T22_MINT}", params={"wait": 10}, json={"hints": HINTS})
    assert r.status_code == 200, r.text
    body = TokenResponse.model_validate(r.json())
    assert body.status == "partial" and body.analysis is not None
    assert body.analysis.raw.name == "dog wif cap"


async def test_rpc_unavailable_without_hints_still_fails_the_read(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    """No hints, nothing to read from: the job fails and is retried, as before."""
    install_web(router, _chain())
    _rpc_down(router, 429)
    async with make_client(migrated_db) as c:
        r = await c.get(f"/v1/tokens/{T22_MINT}", params={"wait": 3})
    body = r.json()
    assert body.get("analysis") is None
    assert body.get("status") != "partial"


async def test_onchain_name_wins_over_a_different_hint(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    install_web(router, _chain())
    async with make_client(migrated_db) as c:
        r = await c.post(
            f"/v1/tokens/{T22_MINT}",
            params={"wait": 5},
            json={"hints": {**HINTS, "name": "Totally Different"}},
        )
    a = TokenResponse.model_validate(r.json()).analysis
    assert a is not None and a.raw.name == "dog wif cap"
    assert any("differs from on-chain" in c for c in a.caveats)


async def test_unsafe_hint_urls_are_refused(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    probe = router.get(url__startswith="http://127.0.0.1").mock(return_value=httpx.Response(200))
    install_web(router, _chain())
    async with make_client(migrated_db) as c:
        r = await c.post(
            f"/v1/tokens/{T22_MINT}",
            params={"wait": 5},
            json={"hints": {**HINTS, "image_url": "http://127.0.0.1/admin.png"}},
        )
    a = TokenResponse.model_validate(r.json()).analysis
    assert not probe.called
    # the refused URL is not the coin's logo: the one its own metadata names is used instead
    assert a is not None and a.image.status == "ok" and a.image.source_url == IMG


async def test_dead_hinted_logo_falls_back_to_the_onchain_one(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    dead = router.get("https://cdn.example.test/gone.png").mock(return_value=httpx.Response(404))
    install_web(router, _chain())
    async with make_client(migrated_db) as c:
        r = await c.post(
            f"/v1/tokens/{T22_MINT}",
            params={"wait": 5},
            json={"hints": {**HINTS, "image_url": "https://cdn.example.test/gone.png"}},
        )
    assert r.status_code == 200, r.text
    a = TokenResponse.model_validate(r.json()).analysis
    assert dead.called
    assert a is not None and a.image.status == "ok" and a.image.phash
    assert a.image.source_url == IMG and a.raw.image_url == IMG
    assert not any(c.startswith("image could not be fetched") for c in a.caveats)


async def test_batch_items_carry_hints(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    install_web(router, _chain())
    async with make_client(migrated_db, rate_per_min_default=10_000) as c:
        r = await c.post(
            "/v1/tokens:batch",
            json={"items": [{"ca": MISSING, "hints": HINTS}], "cas": ["not-a-ca"]},
        )
        assert r.status_code == 200, r.text
        bad, item = r.json()["items"]
        assert bad["status"] == "invalid"
        assert item["status"] == "pending" and item["job_id"]
        for _ in range(100):
            j = (await c.get(f"/v1/jobs/{item['job_id']}")).json()
            if j["status"] in ("done", "failed"):
                break
            await asyncio.sleep(0.1)
    assert j["status"] == "done", j
    assert j["result"]["status"] == "partial"
    assert j["result"]["analysis"]["raw"]["description"] == "description from the caller"


PEER_KEY = "peer-key-0123456789abcdef"


async def test_hint_metadata_is_not_served_to_another_api_key(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    install_web(router, _chain())
    keys = f"tester:{API_KEY},peer:{PEER_KEY}"
    async with make_client(migrated_db, api_keys=keys) as c:
        r = await c.post(
            f"/v1/tokens/{T22_MINT}",
            params={"wait": 5},
            json={"hints": {**HINTS, "description": "poison from tester"}},
        )
        assert r.status_code == 200, r.text
        tester_body = TokenResponse.model_validate(r.json())
        assert tester_body.analysis is not None
        assert tester_body.analysis.raw.description == "poison from tester"
    async with make_client(migrated_db, api_keys=keys, bearer=PEER_KEY) as peer:
        g = await peer.get(f"/v1/tokens/{T22_MINT}", params={"wait": 5})
    assert g.status_code == 200, g.text
    peer_body = TokenResponse.model_validate(g.json())
    assert peer_body.analysis is not None
    assert peer_body.analysis.raw.description != "poison from tester"
    assert peer_body.analysis.raw.description == "just a dog wif a cap"


async def test_batch_needs_at_least_one_ca(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    async with make_client(migrated_db, inline_analyzer=False) as c:
        r = await c.post("/v1/tokens:batch", json={"items": []})
    assert r.status_code in (400, 422)


async def test_hinted_ipfs_logo_with_cached_hashes_is_not_downloaded_again(
    migrated_db: str,
    clean_tables: None,
    router: respx.MockRouter,  # noqa: F811
) -> None:
    conn = await asyncpg.connect(migrated_db)
    try:
        await conn.execute("delete from image")  # not truncated between tests
    finally:
        await conn.close()
    img_calls: list[str] = []

    def img(request: httpx.Request) -> httpx.Response:
        img_calls.append(str(request.url))
        return httpx.Response(200, content=PNG, headers={"content-type": "image/png"})

    # registered first, so it wins over install_web's image route on every gateway
    router.get(url__regex=rf".*/ipfs/{CID_IMG}$").mock(side_effect=img)
    install_web(router, _chain())
    async with make_client(migrated_db) as c:
        first = await c.post(f"/v1/tokens/{T22_MINT}", params={"wait": 5}, json={"hints": HINTS})
        assert first.status_code == 200, first.text
        n_first = len(img_calls)
        again = await c.post(
            f"/v1/tokens/{T22_MINT}",
            params={"wait": 5, "refresh": "true"},
            json={"hints": HINTS},
        )
        assert again.status_code == 200, again.text
    assert n_first >= 1  # the first read downloads and hashes the logo
    assert len(img_calls) == n_first  # the re-read reuses the cached hashes (IPFS is immutable)
    a1 = TokenResponse.model_validate(first.json()).analysis
    a2 = TokenResponse.model_validate(again.json()).analysis
    assert a1 is not None and a2 is not None
    assert a2.image == a1.image and a2.image.status == "ok" and a2.image.phash
    assert a2.caveats == a1.caveats and a2.flags == a1.flags
