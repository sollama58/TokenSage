"""Program audit 2026-11-28 (TrenchScanner project thread), TS-4: production alternates one
answered GeckoTerminal call and one 429. An answer used to clear the count of refusals, so the
doubling pause never grew past 60-120 s and a third of the calls were spent on refusals."""

from __future__ import annotations

import httpx
import pytest
import respx

from tokensage.sources import geckoterminal


@respx.mock
async def test_alternating_answers_and_refusals_still_lengthen_the_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(geckoterminal.time, "monotonic", lambda: clock["now"])
    answers = [
        httpx.Response(429),
        httpx.Response(200, json={"data": []}),
        httpx.Response(429),
        httpx.Response(200, json={"data": []}),
        httpx.Response(429),
        httpx.Response(200, json={"data": []}),
        httpx.Response(429),
    ]
    respx.get(url__startswith=geckoterminal.BASE).mock(side_effect=answers)
    pauses: list[float] = []
    async with httpx.AsyncClient() as http:
        for answer in answers:
            try:
                await geckoterminal._get(http, "/networks/solana/pools", {})
            except geckoterminal.RateLimited:
                pauses.append(geckoterminal._cooldown_until - clock["now"])
            assert (answer.status_code == 429) == (geckoterminal._cooldown_until > clock["now"])
            # the next call goes out once the pause and the minute's budget have both passed
            clock["now"] = max(clock["now"], geckoterminal._cooldown_until) + 61.0
    # 429, answer, 429, answer, ...: an answer pays back a quarter of a refusal, so each refusal
    # lands higher than the last. It used to stay at 60 s for ever.
    assert pauses == sorted(pauses) and len(set(pauses)) == 4, pauses
    assert pauses[0] == 60.0 and pauses[-1] > 120.0, pauses


async def test_answers_walk_the_pause_back_down_and_never_below_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(geckoterminal.time, "monotonic", lambda: 1000.0)
    geckoterminal._refusals = 1
    with respx.mock:
        respx.get(url__startswith=geckoterminal.BASE).mock(
            return_value=httpx.Response(200, json={"data": []})
        )
        async with httpx.AsyncClient() as http:
            for expected in (0.75, 0.5, 0.25, 0.0, 0.0):
                geckoterminal._calls.clear()
                await geckoterminal._get(http, "/networks/solana/pools", {})
                assert geckoterminal._refusals == expected
