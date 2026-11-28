"""Audit 2026-11-28, TS-9: the key panel shows the `now` refresh jobs a key's reads start.

They are counted on their own `_now:<key>` usage row, which only `/admin/v1/status` listed, so
the panel showed a key's reads and not the refresh jobs behind them (4.3 to 1 on the audit day).
"""

from __future__ import annotations

import asyncpg
import httpx

from tests.conftest import ADMIN_KEY
from tokensage.api import usage
from tokensage.versions import NOW_USAGE_KEY

ADMIN = {"Authorization": f"Bearer {ADMIN_KEY}"}


async def test_a_keys_row_carries_the_now_jobs_its_reads_started(
    client: httpx.AsyncClient, migrated_db: str
) -> None:
    conn = await asyncpg.connect(migrated_db)
    try:
        await usage.bump(conn, "tester", requests=3)
        await usage.bump(conn, NOW_USAGE_KEY + "tester", requests=13)
        # a key with refresh jobs and no read of its own today
        await usage.bump(conn, NOW_USAGE_KEY + "quiet-key", requests=2)
    finally:
        await conn.close()

    keys = (await client.get("/admin/v1/keys", headers=ADMIN)).json()["keys"]
    by_name = {k["name"]: k for k in keys}
    assert by_name["tester"]["usage_today"]["requests"] == 3
    assert by_name["tester"]["usage_today"]["now_jobs"] == 13
    # the `_now:` rows are folded in, never listed as keys of their own
    assert not any(name.startswith(NOW_USAGE_KEY) for name in by_name)

    # /status still lists the raw rows, as before
    status = (await client.get("/admin/v1/status", headers=ADMIN)).json()
    assert NOW_USAGE_KEY + "tester" in {u["key_name"] for u in status["usage_today"]}
