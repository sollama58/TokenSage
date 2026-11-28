# TokenSage API (v1) — integration guide

For the developer of the application that calls TokenSage. The machine-readable contract is
`openapi.v1.json` in the repo root, also served live at `GET /openapi.json`; generate a typed
client from it.

> **Status:** the contract is final for v1 and every field is now populated. `depth=basic`
> gives on-chain/metadata facts plus the meaning analysis (`referent`, `categories`,
> `ticker_explanation`, `copy_of`, `normalized`, `image` hashes/near-duplicates, `flags`,
> `summary`, `evidence`). Since rules **0.36.0**, basic also interprets the **linked tweet or
> profile text** when it is already in the service cache or can be fetched within
> `BASIC_X_TIMEOUT_S` (primary post only; no quoted/replied chain, `x.match`, or trends): then
> `x.text`, `x.relation`, and post-derived `referent` / `summary` match what full depth would
> produce from that text alone. Controlled by `ENABLE_BASIC_X` and `ENABLE_BASIC_X_FETCH`
> (cache-only when fetch is off). `depth=full` additionally runs the full X chain (quoted and
> replied posts, author profile, media hash match, engagement refresh), `image.ocr`,
> `image.labels` (local vision model when `ENABLE_CLIP`), `trend`, and richer account signals.
> `versions.rules` tells you which build produced a document.

## Try it in a browser

`GET /` on the service serves a test console: paste your API key, enter a CA, and see the request
flow and the rendered result. Useful for checking what a given CA returns before wiring code.

## Base URL and auth

- Base URL: `https://<tokensage-api host>` (Render: `https://tokensage-api.onrender.com`).
- Every `/v1` call needs `Authorization: Bearer <api key>`. Keys are issued by the TokenSage
  owner. Missing or unknown key → `401`.
- Each key has a per-minute rate limit (300/min on the deployed service; code default 60). Exceeding it → `429 rate_limited` with
  `Retry-After` (seconds).
- Each key also has **daily quotas** (UTC day) for the expensive calls: `depth=full` analyses
  (20,000/day on the deployed service; code default 2000) and `refresh=true` (or `max_age=0`) re-analyses (default 200/day). Cached reads and
  `depth=basic` work are not quota-limited. A unit is charged only when a request creates a
  new analysis job: re-requesting a pending analysis (the 202 → retry loop), polling
  `GET /v1/jobs/{id}`, or a batch item that joins an already-open job costs nothing, even after
  the quota is used up. Exceeding a quota → `429 quota_exceeded` with `Retry-After` set to the
  seconds until UTC midnight. The owner can see today's counters per key.
- `GET /v1/tokens/{ca}` and `POST /v1/tokens:batch` responses carry today's remaining quota in
  `X-Quota-Full-Remaining` and `X-Quota-Refresh-Remaining`, so you can back off before a `429`.
- Send an `X-Request-Id` header if you want to correlate logs; otherwise one is generated.
  The response echoes it in `X-Request-Id` and in every body's `request_id`.

## The main call

```
GET /v1/tokens/{ca}?depth=full&wait=10
```

`{ca}` is the token's mint address as bare base58. A pump.fun/explorer URL is accepted in the batch body (`cas`, `items[].ca`) only: in the path its slashes change the route and the request answers `404 not_found`.

| Query param | Default | Meaning |
|---|---|---|
| `depth` | `full` | `basic` (fast, text + image hashes, no X fetch) or `full` (adds OCR, X content, trends) |
| `wait` | `10` | Seconds to wait for a fresh analysis before answering `202` (0–25) |
| `max_age` | by token age | Accept a cached analysis up to this many seconds old. Defaults: 5 min for tokens < 1 h old, 1 h up to 7 days, 24 h after that. `max_age=0` accepts no cached copy and counts as `refresh=true` (same daily refresh quota) |
| `refresh` | `false` | Force a new analysis (rate-limited more strictly) |
| `include` | all parts | Comma list of optional parts to keep: `evidence`, `raw`. Omit it to get everything; a part you leave out is emptied (`evidence: []`, `raw` fields null). `include=evidence` drops `raw`; `include=raw` drops `evidence` |

### Status codes

| HTTP | Meaning | What to do |
|---|---|---|
| `200` | Analysis in body. `status` is `complete`, `partial` (the metadata is not available yet: analysed from caller hints before the mint was visible on-chain, or the metadata JSON is still being retried; or, since rules 0.30.0, a full-depth source did not answer within the job deadline, see `analysis.timed_out`; cached for 60 s only, so the next request may be more complete) or `failed` (the analysis job failed; `errors[0].detail` says why, `job_id` names the job, `stale_analysis` carries the previous analysis if there is one). An upstream source that failed does not make the result `partial`: it is reported in `analysis.caveats` and in the per-source fields (`x.status`, `trend.sources[].status`, `image.status`); `errors` is filled on `failed`, and since rules 0.30.0 on a `partial` read cut short by the full-depth deadline: one `{source, code: "timeout", detail}` per source left out. A failure is reported as `failed` for 10 minutes without starting a new job or spending quota; pass `refresh=true` to retry at once. The same applies per item in a batch | Use it; for `failed`, retry later or with `refresh=true` |
| `202` | Not ready yet. Body has `status: "pending"`, a `job_id`, and `stale_analysis` if an older result exists | Retry the same URL after `Retry-After` seconds (≈3 s), or poll `GET /v1/jobs/{job_id}`. Give up after ~60 s total |
| `400` | `invalid_ca`: not a Solana address; `invalid_callback_url` (batch only) | Don't retry |
| `401` | `unauthorized` | Fix the key |
| `404` | `token_not_found`: no account on-chain (very new tokens may appear after a few seconds). The answer is held for 20 s only, so a retry after that reads the chain again; a request with metadata hints is never answered from an earlier hint-less 404 | Retry once after a few seconds, then treat as unknown |
| `422` | `not_a_token_mint` (e.g. a wallet address) or `not_pumpfun` (only if the service is configured to reject non-pump.fun mints) | Don't retry |
| `429` | `rate_limited` (per-minute) or `quota_exceeded` (daily full/refresh quota) | Back off per `Retry-After`; for `quota_exceeded`, fall back to `depth=basic` or a cached read |
| `503` | `overloaded`: queue full or RPC down | Back off per `Retry-After` |

Every error has one shape:

```json
{ "error": { "code": "invalid_ca", "message": "not a Solana address (base58)", "request_id": "…" } }
```

### Response envelope

```jsonc
{
  "ca": "3arUrpH3nzaRJbbpVgY42dcqSq9A5BFgUxKozZ4npump",
  "status": "complete",                 // complete | partial | pending | failed
  "depth": "full",
  "analysis": { … },                    // the Analysis document, see below
  "stale_analysis": null,               // on 202: an older analysis if one exists
  "freshness": { "analyzed_at": "…", "age_s": 42, "max_age_s": 300, "from_cache": true },
  "errors": [],                         // on "failed": why the job failed; on a "partial"
                                        // read cut by the deadline: {source, code: "timeout"}
  "job_id": null,                       // set on 202
  "request_id": "…"
}
```

### The Analysis document (what you actually want)

| Field | Meaning |
|---|---|
| `schema_version` | `"1"`. Adding fields/labels is compatible; breaking changes get a new version and path |
| `mint`, `created_at`, `launchpad` | Canonical CA; token creation time (may be `null`); `pump.fun` or `unknown` |
| `market` | Bonding-curve state: `complete` (graduated), `curve_progress` 0–1, `graduated_pool` (since rules 0.29.0: the PumpSwap pool a completed curve migrated into, or `null` while on the curve and for coins that graduated to Raydium before PumpSwap), `creator` (the creator **wallet**; since rules 0.19.0 never a PDA), `creator_onchain` and `creator_kind` (what the bonding curve's creator field actually holds: `wallet`, `sharing_config`, `holder_rewards_pda`, or `unknown` when it holds none), `creator_fee` (where the creator fee goes: the creator, another wallet, a split, holders, a charity or a GitHub account; see below), `quote_mint`, and `pair` (the token it trades against; see below) |
| `raw` | Name, symbol, description and social links as found in the metadata (**untrusted text, escape before rendering**) |
| `normalized` | Cleaned tokens, ticker base, version markers (`version:2`), emoji keywords, obfuscation flags |
| `referent` | What the token refers to: `label`, `kind`, `desc`, `source`, `confidence`, `supported_by` and `generic`. `kind` is one of `famous_animal`, `meme`, `person`, `coin`, `event`, `concept`, `place`, `other`, and since rules 0.17.0 `animal` (an animal, not a specific famous one), `media` (a film, game, show or franchise), `project` (a crypto or AI product, protocol or launchpad), `object` (food, an object, an abstract thing) and `organization` (a company, exchange or listed stock); expect new kinds over time. `supported_by` lists the independent inputs pointing at it (`name`, `symbol`, `description`, `image`, `x`, `trend`, `db`, and `copy_of` when it is inherited from the coin this one copies); a ticker that spells the name counts as the name. **`generic: true`** means only the kind is known: the name, ticker, image or description make it plain what sort of coin this is ("FROGMAN" is an animal coin) but no specific entity was identified, so `label` is a generic word for the kind (`"frog"`, `"cat"`, `"crypto project"`, `"AI agent"`) and `wave` is `null`. `confidence` bands (rules 0.17.0): **0.3-0.49** only the kind is known (`generic`), or a weak named guess; **0.5-0.69** a named referent from one input; **0.7+** two or more independent inputs agree. Since rules 0.21.0 a live trend that names the referent counts as the `trend` input (a Wikipedia article whose title is the referent, or an X, Google Trends, news or Bluesky label that is its name), a famous coin matched only by the ticker counts as `symbol`, not `name`, and the summary's "(confidence …)" is this banded value. `referent` is `null` when the coin has no readable theme at all (a random string, no description) and, since rules 0.28.0, when the best guess is below 0.3: the summary then says no clear reference was found instead of naming it. `wave` counts the coins on the same referent, see below. Since rules 0.30.0 the referent can be **the subject of the coin's X post** (`source: "x"`, `supported_by: ["x"]`): when the post names what the coin is and no lexicon or Wikipedia entity does (a generic kind, a weak guess, a coin matched by the ticker alone, or a title-only Wikipedia hit), `label` is the phrase the coin's name or ticker repeats in the post ("a white lioness named \"Luna\"" gives `Luna`; a quoted term, a "named/called/meet X" phrase, a capitalised name, or the shortest stretch holding the name's words), `confidence` 0.6, `kind` the closest existing kind for the coin's theme, `desc` `"@author: <first ~120 characters of the post>"`, and the new optional **`post_id`** the post's id. When nothing in the post matches the name but the coin's only theme came from the post, its lead clause stands in at 0.45. `post_id` is `null` for every other referent |
| `categories[]` | Multi-label with confidences and `inputs`: the independent inputs that agree on the label, strongest first (`name`, `symbol`, `description`, `image`, `x`, `trend`, `db`, `copy_of`). Labels come from `GET /v1/meta`; expect new ones over time. `wave_1h` is how many coins TokenSage analysed in the last hour carry the same label (this one included). How confidence is scored: see "Category confidence" below |
| `main_category` | Since rules 0.20.0: the coin's main category, the strongest top-level theme in `categories[]` (same object: `label`, `confidence`, `inputs`, `wave_1h`). Use it, not `categories[0]`, when you show one category per coin. `derivative` is the coin's relation to another coin, not a theme: it stays in `categories[]` (often the highest confidence on a copy) and in `copy_of`/`lineage`, and is `main_category` only when the coin has no theme at all, its own or inherited from the original. Since rules 0.21.0 `regional_language` (the script of the name: who the coin is for, not what it is about) is treated the same way, and two themes with equal confidence are ordered the way the generic referent's kind is chosen (the subject before the setting: `animal`, `celebrity`, `meme_template`, `pop_culture`, `news_event`, `political`, `ai_agent`, `tradfi`, `food_object_abstract`, `humor_crude_offensive`, `crypto_native`). `null` when `categories[]` has no top-level label (it is empty, or holds only `crypto_native/paired_ecosystem`), and on an analysis stored before rules 0.20.0 that is served with `max_age` or as `stale_analysis`. The summary's "reads as …" clause follows the same rule |
| `ticker_explanation` | Plain-language explanation of the ticker |
| `copy_of[]` | Coins this one copies or derives from, with the signals that say so, `created_at` and `recent`. **Copycat = copying a coin launched in the 30 days before this one** (same name/ticker, or a near-identical logo of an earlier token): `recent: true`, category `derivative/copycat`, flag `copycat`. Older namesakes are ignored. A well-known established coin (Bonk, Pepe, …) is a reference: `recent: false`, category `derivative/reference`, flag `references_known_coin` (info). The window is `COPYCAT_WINDOW_DAYS` (default 30). On the recent same-name copy, `rank` / `rank_of` / `rank_window_hours` give this coin's place by launch time among the coins with its name or ticker launched within 24 h either side of it ("3rd of 41"). Every recent item also carries `original_age_s` (seconds from the copied coin's launch to this one's), `match` (which of this coin's inputs match it: `name`, `ticker`, `image`), `image_distance` (pHash Hamming distance between the logos, when they were compared) and `original_market` (the copied coin's bonding curve at the time of this read: `complete`, `curve_progress`, `as_of`; `graduated_pool` is not filled yet). A coin copied by its logo alone has its own item, with signals `logo_recent` and `phash_distance:N`. Logos are compared with the coins launched in the **7 days** before (`logo_scan_days`), names and tickers with the full 30. **Since rules 0.30.0 a shared ticker alone is not a copy**: a recent item needs the name to agree (the same name once filler words such as "coin" or "the" are dropped, a close spelling, or a shared distinctive word that is not an everyday English word: "Blorbo Frog" and "Blorbo") or a near-identical logo. An earlier coin with only the same ticker ("Pit Fighting" `$PIT` and "The Pit" `$PIT`) is a ticker collision: no `copy_of` item, no `derivative/copycat`, flags `copycat` / `earlier_same_name` not raised, nothing inherited; it is counted in `lineage.same_ticker`, the siblings and the rank, an evidence row `kind: "same_ticker"` (no category) says so, and flag `ticker_collision` (info) is raised. Likewise an established coin matched only by its ticker while the name says something else ("Social Intelligence" `$SI` and Super Inu) stays a `recent: false` item with signals `["ticker"]`, but only as a weak `derivative/reference` row (0.3, `where: "symbol"`): no referent, no inherited categories, no `references_known_coin` flag and no `lineage.kind: "reference"` (flag `ticker_collision` instead) |
| `lineage` | One answer to "is this the original, an early copy or a late copy, and of what" (see below) |
| `crypto_native/pumpfun_meta` (category) | The coin's own content is about pump.fun itself: words such as "pump", "pumpfun", "bonding", "koth", "dev", or a linked tweet that names the ticker, CA or pump.fun (weak, 0.3). **Since rules 0.14.0 the launch counts no longer write it**: a coin launched many times under the same name, a name word spiking in today's launches, or a link to one of the day's top 25 pump.fun coins by volume adds evidence with label `launch_meta` (source `meta:name:…`, `meta:word:…`, `meta:top:…`) and a summary clause, but no category. When nothing else names what the coin is about, a spiking word (not a whole copied name) becomes the referent `"current pump.fun meta: <word>"` (`kind: "meme"`, a weak 0.4 guess). Established coins never get these |
| `crypto_native/*` (categories) | `crypto_native` is split by what kind of crypto thing the coin is about, and every rule names a sub-label, so the parent comes with at least one child (an analysis stored by older rules and inherited through `copy_of` can still carry the old labels). `slang`: community slang and catchphrases (wagmi, jeet, fomo, rug, wen lambo, 100x). `person`: a crypto founder or figure (Vitalik Buterin, CZ, Toly, Saylor, Satoshi Nakamoto, Murad); the referent is that person (`kind: "person"`). `chain_or_coin`: a blockchain or an established coin or stablecoin (Bitcoin, Ethereum, Solana, Zcash, USDC, Robinhood Chain); the referent, when there is one, has `kind: "coin"`. `company`: an exchange or crypto company (Binance, Coinbase, Circle, MicroStrategy, Robinhood). `trading`: trading-desk words (trader, PnL, market cap, ATH, floor price). `tech`: blockchain technology words (blockchain, on-chain, NFT, airdrop, mining, hashrate). `launchpad`: the coin of a launchpad or launch platform ("…pad", "launchpad"). `pumpfun_meta`, `cto`, `utility_claim` and `paired_ecosystem` are unchanged. **Since lexicon 2026-10-07.2** the person, chain, trading and tech words that used to land in `crypto_native/slang` (and the launchpad words in `pumpfun_meta`) moved to these labels; `crypto_native` itself scores exactly as before. A chain named only in the description ("launched on Solana") is weak evidence, so filter `chain_or_coin` at 0.5 if you only want coins about the chain |
| `image` | Hashes, OCR text, palette, near-duplicates, visual labels. `source_url` is the gateway URL. **Images are not screened for NSFW content; decide yourself whether to show them** |
| `image.labels[]` | Full depth, since rules 0.25.0: the three visual classes the logo is closest to, best first, `{label, score, model}`. `label` is a visual class, not a taxonomy label: `dog`, `cat`, `frog`, `monkey`, `hippo`, `squirrel`, `bird`, `bear_bull`, `fish`, `animal_other`, `pepe_wojak`, `meme_other`, `robot`, `food`, `object`, `politician`, `elon`, `crude`, `person`, `cartoon_char`, `coin_logo`, `text_logo`, `screenshot`, `flag`, `none`. `score` is 0–1 and the three need not sum to 1. `model` names the model and head (`siglip-b16-q8/1`). Empty when the service runs without the model. A class only feeds the categories as a `kind: "vision"` evidence row (`where: "image"`, weight 0.25–0.4) when it clears its own cutoff and the coin's other inputs (name, ticker, description, X post, logo text, trends, an inherited original) found the same top-level category or no topic at all (`derivative`, `regional_language`, `crypto_native/paired_ecosystem` and `tradfi/tokenized_stock` are not topics). It never names an entity; on a coin nothing else explains, a dog logo can give the generic `dog` referent (`kind: "animal"`, `generic: true`, `supported_by: ["image"]`) like any other generic theme. Of the 25 classes, 11 can add a row today: `dog`, `cat`, `frog`, `monkey`, `bird`, `bear_bull`, `animal_other`, `pepe_wojak`, `robot`, `food`, `politician`; the rest are reported in `labels[]` only. Since rules 0.26.0, `regional_language` no longer blocks the row, and an image the model cannot read is not fetched again on every read |
| `x` | The linked X/Twitter reference, its creation time, whether it predates the token, the fetched author (handle, followers, verification type, join date, username changes), text, `relation` (`narrative_reference` = the coin is *about* someone else's earlier tweet; `launch_announcement`; `official_account`; `search_only`; since rules 0.35.0 a URL handle that is not the post's real author is no longer reported, as X ignores it), `status` (`ok`, `deleted`, `suspended`, `not_fetched`, `failed`, or `none` when the coin links no post), `match` (post vs token, see below), `account` and `credibility` (who is behind the link and whether it is worth anything, see below), `reuse_count` (other tokens linking the same tweet/handle), `reuse_rank` (this coin's place by launch time among all of them, 1 = the first to link it) and `reuse_first_at` (launch time of the first; these three count only coins TokenSage has analysed, which since 2026-10-07 is every pump.fun launch; `x_link_reused` (warn) at 5 or more others; a Community link has `status: "not_fetched"`, because no free source serves Community name, description or creation time: X's own API and twitterapi.io both charge for it), `quoted` when the linked tweet is a quote tweet and `replied_to` when it is a reply: that post's `id`, `url`, `status`, `author`, `text`, `created_at` and `predates_token_by_s` (a reply whose parent could not be fetched still names its author). A launch post that quotes or answers someone else's earlier post usually takes its meaning from that post, so its text feeds the analysis too, and a large or verified author of it raises `borrowed_narrative`. `accounts` lists everyone involved (`role`: `author`, `quoted_author`, `replied_to_author`, `mentioned`; `handle`, display `name`, `followers`, `verified_type`). Their names and handles are read like text, more weakly than the posts themselves (0.4× for the poster, 0.5× for quoted and replied-to authors, 0.3× for @mentions), so a reply to @elonmusk points at Elon Musk; that evidence says which account it came from |
| `trend` | Is the coin in the news (full depth). `matched` is true when any of five sources matches. **Wikipedia** (`source: "wikipedia"`, with `spike`): an article spiking in the daily top 1000 of the last three days (loaded by the daily cron; a day behind by nature). **Google Trends** (`source: "google_trends"`, with `searches`, Google's approximate search count): a search trending in the US, UK, Canada or Australia in the last 48 h, polled every 10 minutes, so a story that broke an hour ago can match. **X trends** (`source: "x_trends"`, since rules 0.18.0, with `rank`, its best position 1-50 on X's trending list, and `hours`, the hourly lists it was on): X's own trending topics worldwide and in the US, UK, Canada and Australia over the last 24 h, read from trends24.in every 20 minutes (free; hashtags are split into words, `#MooDeng` → "Moo Deng"; cashtags, crypto topics and everyday topics such as "Good Morning" or "#HappyFriday" are dropped; topics written in another script, such as Japanese or Korean, are not matched, since coin names are compared in Latin letters). **News** (`source: "news"`): the coin's name (two or more words) in recent Google News headlines from at least two outlets, price and crypto pages excluded (since rules 0.18.0 a name made only of everyday words, such as "So Good" or "Park Bench", is not searched: some headline has it whatever is trending); since rules 0.18.0 a one-word name is searched too when the word is uncommon (neither a dictionary word nor among the 20,000 most frequent English words, at least 5 letters: "Leoncio", not "Juniper" or "Tyler"), and then needs three outlets. **Bluesky** (`source: "bluesky"`, since rules 0.18.0, with `posts`): the same two-word names searched on Bluesky's free public search, except names made only of everyday words ("My Shoe", "Plague Doctor", "Life Is Good"), which dozens of people post every day whatever is trending; a hit needs posts from at least three accounts in the last 24 h, with posts about a coin (cashtags, prices, pump.fun, the coin's own `$TICKER`) excluded, and `headline` is the most liked matching post. Bluesky is far smaller than X, so `posts` is a floor, not X's volume. Wikipedia, Google Trends and X trends are matched against the coin's name, description and X post, and also against the referent it resolves to and that entity's aliases (a coin named "Elons" matches a spiking "Elon Musk" article); such a match must be the whole label or alias, never a word inside it. Since rules 0.18.0 two more matches are tried against these three sources. **One word of a label**: a one-word name that is one word of a 2-4 word trending label ("Leoncio" while "Leoncio Gomez" trends), reported with `partial: true`; the word must be uncommon (as for news above), or the coin's description, X post or logo text must carry another word of the label or of the story behind it ("WEST" with "Kanye" in its description matches "Kanye West"). A referent drawn from such a match scores 0.1 lower. **The ticker**: a ticker of four or more letters that is not the name, matching a whole label (`matched_on: "symbol"`). The same everyday-word rule applies to the ticker and to one-word X topics ("Chow", "Tory"): an everyday word (a dictionary word that is also among the 20,000 most frequent) needs that second agreeing word. One-word Wikipedia articles and Google Trends searches matching the whole name were kept as before; **since rules 0.32.0** they get the same everyday-word rule (a coin named "Moon" no longer matches the Moon article on its own; one named "Halloween" still matches through its referent). **Since rules 0.32.0** a match in the coin's description or X post (not its name, ticker or referent) counts only when the label names something: a multi-word label that is not made only of everyday words ("Moo Deng", not "Life Is Good"), or an uncommon one-word label ("Glasnow", not "time" or "market"). Each term has `score` (strength 0-1: Wikipedia by spike, 30x its usual views = 1; Google Trends by search count, 100 = 0 and 100,000 = 1; news by headline count, 8 = 1; X trends half by rank (#1 = 0.5) and half by hours listed (12 = 0.5); Bluesky by posts in 24 h, 25 = 1; halved for perennially popular articles such as Donald Trump), `seen_at` (how fresh it is: the UTC day of the Wikipedia spike, at day granularity; when Google Trends or X first listed it; the newest matching headline or Bluesky post), `matched_on` (`name`, `symbol`, `description`, `x`, `referent` or `alias`), `partial` (true when one word of the name matched a longer label) and `headline` (a recent story behind it, when one was found). `trend.score` is the strongest term's score (0 when nothing matched at full depth, null at basic). Since rules 0.24.0: a multi-word label also matches when written as one word (a coin named `MOODENG` against a trending `#MooDeng`, "ChatGPT" in a post against X's "Chat GPT"; six or more letters), and a hashtag in a post also matches as written (`#TikTok` against the "TikTok" article); the news and Bluesky phrase drops leading and trailing coin affixes ("Official Moo Deng Coin" is searched as "Moo Deng") and reads curly apostrophes as straight ones; a headline is dropped for the ticker only when it carries it as a `$TICKER` or in capitals, not as an ordinary word ("baby hippo" for `$HIPPO`); `posts` counts at most two posts per Bluesky account; and when Google News is down, cached headlines older than two days are not used. `trend.sources[]` says per source whether it had data for this read: `{source, status, as_of, terms, detail}` with `status` `ok`, `stale` (only old data: Wikipedia's newest day is more than 3 days old, or the Google Trends feed is down and the searches seen before are used), `failed` (the lookup failed and nothing was cached), `skipped` (not looked up: news for a one-word name that is a common word, Bluesky for any one-word name, both for a name made only of everyday words; `detail` says which) or `unavailable` (no data loaded at all). `as_of` is the newest data the source gave and `terms` how many trending terms (news: relevant headlines; Bluesky: matching posts in 24 h) it contributed **Since rules 0.33.0, novelty:** each Wikipedia, Google Trends and X term has `days_listed` (the distinct UTC days in the 30 before yesterday on which any of the three listed it: 0 is new, 30 trends every day like "Elon"), `direction` (`rising`, `steady` or `falling`: X by its place on the newest hourly list against where it first appeared and its best rank; Google Trends by its search count against the first poll and whether it is still on the feed; Wikipedia, rising when its strongest day is the newest day loaded) and `novelty` 0-1 (`1 / (1 + days_listed / 2)`, halved every 24 h since `seen_at`, x0.8 steady, x0.5 falling); all three are null for news and Bluesky. `trend.novelty` is the highest term novelty (0 when nothing with a list history matched). `trend.sources[].history_days` is how many days of that source's list the 30-day window holds: Google Trends and X are kept from rules 0.33.0 on, so their `days_listed` undercounts until a month has passed |
| `story_heat` | Since rules 0.37.0, full depth: how the coin's story trades at the moment of the read, the same block `POST /v1/tokens:now` refreshes (see below): the story searched, `coins` on it, its `leader` and the wave's volume. A client deciding on a fresh read has it without a second call; the read also stands as the coin's `now` refresh for `NOW_MAX_AGE_S`, so a `tokens:now` that follows it is answered at once. `null` at basic depth, when the coin has no story to search (no lineage original, a generic or missing referent), and when GeckoTerminal did not answer within `STORY_HEAT_TIMEOUT_S` (default 5 s; a `story heat: …` caveat says so and `tokens:now` fills it). The lookup runs after the engine, so it adds up to that cap to a full read |
| `flags[]` | `{code, severity, detail}`. Codes and descriptions are listed by `GET /v1/meta` |
| `summary` | Template-generated plain-language summary. It includes a "Context:" sentence pulling the whole picture together: what it trades against, what its X post replies to or quotes, which recent coin it copies, and which trend it matches |
| `evidence[]` | Why: `{kind, label, weight, detail, source, url, where}`; `where` is the input it came from (`name`, `symbol`, `description`, `image`, `x`, `trend`, `chain`, `db`, or `copy_of` for rows inherited from the original a copycat coin copies) |
| `caveats[]` | Automatic caveats (single weak source, ambiguous referent, deleted tweet, …) |
| `timed_out[]` | Since rules 0.30.0, full depth: the sources still unfinished when the job deadline (`FULL_DEPTH_DEADLINE_S`, default 20 s) passed and left out of this read (`x`, `x_media`, `wikipedia`, `ocr`, `vision`, `trends`, `news`, `bluesky`, `news_check`). Empty normally; when not, `status` is `partial`, a `partial: full-depth deadline …` caveat names them, and `errors[]` has one `timeout` entry each |
| `depth`, `analyzed_at`, `versions` | What was run, when, and with which rule/lexicon versions. Since rules 0.29.0 `versions.models` names the models whose output is in the document (`vision`, the logo-label model, when `image.labels` is filled). A cached analysis made by older rules (before a deploy) is re-run on the next request unless you pass `max_age` |

### `lineage`: which copy is this, and of what (all depths)

| Field | Meaning |
|---|---|
| `kind` | `original`: no earlier coin with its name, ticker or a near-identical logo in the copycat window. `early_copy`: `rank` <= 3 **and** the original launched less than 6 h earlier. `late_copy`: `rank` > 10 **or** the original launched more than 24 h earlier (flag `late_copy`, warn). `copy`: any other copy (between the two). `reference`: builds on an established coin only (`copy_of[].recent: false`), including a launch with a famous coin's exact name and ticker whose mint is not that coin's. `unknown`: no launch time. **Since rules 0.30.0** a coin with no original but with earlier coins of its name or ticker within the 24 h rank window (`rank` > 1: namesakes launched within 5 min of it, or ticker collisions on a distinctive ticker, at least `name_word_min_len` letters and not an everyday English word: `$NEPENTHES`, not `$CAT`) is never `original`: its kind follows the rank alone (`early_copy` at rank <= 3, `late_copy` at rank > 10 with flag `late_copy`, else `copy`) and `of_*` stay `null` ("the 13th of 15 `$NEPENTHES` coins" is a `late_copy`). **Since rules 0.31.0** a coin that would be a `late_copy` by the original's age alone (`rank` <= 10) is a `reference` when every earlier coin whose name agrees launched more than `reference_quiet_h` (24 h) before it and no earlier coin shares its logo: the name was used before, but no coin it could copy is live (a "Spire" launched 6 days after a dead "Spire"). `of_*` then name the established coin it builds on when there is one (`references_known_coin`), else the earlier namesake; no `late_copy` flag. One namesake of the last day, a near-identical logo, or `rank` > 10 keeps it a `late_copy` |
| `of_mint`, `of_name`, `of_ticker`, `of_created_at` | The original: the earliest coin launched more than 5 min before this one within the window that shares its name, or its name or ticker **and** a near-identical logo (which wins over a namesake alone), else the earliest with a near-identical logo, else one of the day's top 25 coins by volume sharing its name (then `of_created_at` is `null` and `kind` is `copy`). A namesake launched within 5 min is a sibling, not an original. Since rules 0.30.0 a coin sharing only the ticker is never the original (see `same_ticker`), so its referent and categories are never inherited; names agree as in `copy_of[]` above (thresholds `name_fuzzy_min`, `name_word_min_len`, `name_filler_words` in `data/meta.yaml`) |
| `match` | Which of this coin's inputs match the original (`name`, `ticker`, `image`) |
| `rank`, `rank_of`, `window_hours` | The same-name copy rank as in `copy_of[]` (launch order among coins with its name or ticker within 24 h either side). For a logo-only copy, its place among the earlier coins with a near-identical logo in the last 24 h |
| `siblings_1h`, `siblings_6h`, `siblings_24h` | Coins with the same name, the same ticker or a near-identical logo launched in the 1/6/24 h **up to this coin's launch**, this one included. Name-changers that keep a ticker or logo are counted. These never change on a re-read (no look-ahead) |
| `logo_reuse_24h` | Other coins whose logo is a near-duplicate of this one's (pHash distance <= 14, mirrored included) launched in the 24 h before it. Flag `logo_reused` (info) at 3 or more. `null` when the logo could not be hashed |
| `logo_first_seen_at` | Launch time of the first coin TokenSage saw with this logo (any near-duplicate) within the 7-day logo scan window; this coin's own launch time when it is the first |
| `same_ticker` | Since rules 0.30.0: earlier coins in the copycat window that share only the ticker (another name, another logo), ticker collisions. They count in `siblings_*` and `rank` but are never the original; flag `ticker_collision` (info) when there is at least one (or an established coin shares only the ticker). `null` with no launch time |

Thresholds live in `data/meta.yaml` (`lineage`); the raw `rank` and ages are there for your own cut-offs.

**A copy's theme is its own, then its original's.** Categories and referent are read from the
coin's own name, ticker, image and description first; `derivative/*` is added as the relation.
When the coin's own inputs give no theme and TokenSage has read the original, the copy inherits
the original's categories and referent at 0.8× their confidence, with evidence `kind:
copy_inherit` / `source: copy_of:<mint>` and `supported_by: ["copy_of"]`. A generic referent is
inherited as generic (a copy of a frog coin is a frog coin). When nothing resolves and no theme
is readable, `referent` is `null`. Since rules 0.20.0 `main_category` is that theme, own or
inherited, even when `derivative` has the higher confidence.

### `referent.wave`: how many coins are on this idea right now

`launches_1h`, `launches_6h`, `launches_24h`: coins TokenSage resolved to the same referent that
launched in the last 1/6/24 h before this read (this one included when it launched in that
window). `first_seen_at`: the launch time of the first such coin in the last 7 days.
`rank_24h`: this coin's place by launch time among the last 24 h's launches on the referent
(`null` when it launched before that window). Referents are matched by TokenSage's normalised
referent, the resolved label with case and punctuation folded, after every alias has resolved
to one entity, so "Elon", "Musk" and "elonmusk" coins count together. Since rules 0.30.0 a
referent that is the subject of an X post (`referent.post_id` set) is counted by the post
instead: every coin launched on one post rides one wave, whatever phrase each read took from
it. Unlike `lineage`, these windows end at the read, so a later re-read sees the wave as it is
then.

**All lineage and wave counts only cover coins TokenSage has analysed** (since 2026-10-07 that
is every pump.fun launch TrenchScanner forwards). The latest read of each coin counts.

Confidences are scores in 0–1. **They are uncalibrated until Phase 6** of the build plan, which
fits them against hand-labelled tokens so that about 80% of "0.8" labels are right. Until then,
use them to rank and threshold, not as probabilities. Flags and categories are **informational,
not financial advice**.

#### Category confidence

A category's confidence comes from how many independent inputs agree on it and how strongly:

- Each input (`name`, `symbol`, `description`, `image`, `x`, `trend`, `db`) gets a strength from
  its own evidence: its strongest match, plus half of what further matches in the same input add.
  Description evidence counts at 0.6×. A ticker that spells the name (`$UNCCAT` for Unc Cat) is
  the name again, not a second input; a trend or headline hit is its own input.
- Inputs combine by noisy-OR, and each agreeing input beyond the first (strength ≥ 0.15, up to
  two) adds 0.08. So a label two inputs agree on reads higher than one input alone, and the value
  moves with the strength of each input instead of sitting on a few steps. `categories[].inputs`
  lists the agreeing inputs; `["name", "description"]` is two independent agreements.
- A label only dictionary senses support (WordNet, emoji) caps at 0.6. `food_object_abstract`
  from dictionary words alone caps at 0.45, below a 0.5 filter, unless the logo agrees (OCR); and
  a noun in the description or a post never starts it on its own (every description has nouns).
- A one-word match on an everyday word (one of the 20k most frequent English words) for
  `celebrity`, `ai_agent`, `political` or `pop_culture` ("GAME", "BOOT", "Speed") needs a second
  signal: another word for the same label, the same word in another input, or a logo, known-coin
  or trend match. Alone it drops to 0.25× its weight, below the reporting floor. Famous names
  (popularity ≥ 0.8: Trump, Elon) are exempt.
- `news_event` from the lexicon (Halloween, Super Bowl, an election, a 2024 story) needs a trend
  or headline hit for the coin, or a lexicon entry dated within 14 days of the launch. A seasonal
  word or a year-old story is a theme, not news.
- Dictionary words count only in their usual sense: the WordNet lists keep a word for a class
  only when its most-used sense is in that class ("world" is not an animal, "pad" not a body
  part, "launch" not a vehicle).
- Since rules 0.30.0, `news_event` from the X post's timing (an earlier post by someone else)
  needs content: a trend or headline hit, a named entity in the post (beyond the accounts
  involved), or an author with reach (50k+ followers, or a verified business or government
  account, not one made for the coin). Otherwise the timing row is a plain post reference
  (label `x_post`, no category).

#### Referent precision (since rules 0.30.0)

The lists and thresholds below live in `data/referent_rules.yaml`.

- Matching is whole-word, and a shorter lexicon hit inside a longer one at the same place gives
  way to it ("musk ox" is not Elon Musk). Gazetteer names made only of everyday words ("what
  if", "the end") count in a post or description only when written like a title, and in the
  name only when they are the whole name. Rare words of some WordNet classes (body parts:
  "pons") count only when they are among the 20k most frequent English words.
- Wikipedia results whose short description marks a list, a surname or given-name page or a
  disambiguation page are never a referent. A Wikipedia article found by the name whose kind
  disagrees with the theme the other inputs give, or a creative work matched by everyday words
  and named nowhere else, is scaled down (0.6×) with its categories.
- The referent must agree with the name or ticker: a named referent found only in the post or
  description, which the name and ticker do not echo and no sentence says together with the
  coin's whole name, is a passing mention (0.55×, a weak guess at most). An account behind the
  post whose name the coin's name echoes ("Elonius" on an @elonmusk post) is lifted instead.
- Chain and platform words (Solana, pump.fun, Raydium, "memecoin") are where a coin lives, not
  what it is about: outside the name they never become the referent and their categories count
  at 0.35×; in the name they give way to any other candidate the name has. "Memecoin" slang
  counts only in the name.
- Fee-routing text ("creator fees to my wallet", rev share, buybacks) is dropped from the
  description and post before the word lists read them.

`scripts/category_audit.py` measures per-category precision and recall against hand-labelled
pump.fun launches (`tests/golden/category_audit.yaml`, `category_audit_holdout.yaml`).

### `x.engagement`: likes, reposts and views of the post (depth=full, since rules 0.30.0)

The linked post's public counts, and the same for `x.quoted` and `x.replied_to`:

```jsonc
"x": {
  "created_at": "2026-10-12T03:16:40Z",  // the post's own time as the source reports it
  "engagement": {
    "likes": 41000, "reposts": 4100, "replies": 2050,
    "quotes": 12, "bookmarks": 40, "views": 9800000,
    "as_of": "2026-10-12T03:21:02Z"      // when the copy these counts come from was fetched
  },
  "media": [ { "type": "video", "url": "https://video.twimg.com/…mp4",
               "thumbnail_url": "https://pbs.twimg.com/…jpg" } ],
  "replied_to": { "id": "…", "engagement": { … }, "media": [ … ], … }
}
```

- A count is `null` when the source that answered does not report it (the free mirrors
  differ: views, quotes and bookmarks are often missing, especially for the replied-to post).
  `engagement` is `null` when the post was not fetched (basic depth, deleted, mirrors down).
- **Freshness.** The post's text is the first copy fetched (posts are immutable apart from
  edits); its counts come from the newest copy. For coins younger than
  `X_ENGAGEMENT_YOUNG_S` (default 2 h) the post, and its quoted / replied-to posts, are fetched
  again once that copy is `X_ENGAGEMENT_REFRESH_S` (default 300 s) old, and a cached read is
  not served once its `engagement.as_of` is older than that: the read is re-run. Older coins keep
  their cached copy (re-checked every 6 h for deletion) and the usual `max_age`. When the
  re-fetch fails (mirrors down) the older counts are served with their `as_of`, and the read is
  re-run at most once a minute (`X_ENGAGEMENT_RETRY_S`). An explicit `max_age` wins. Read
  `as_of`, not `analyzed_at`, for the age of the counts. A basic read (rules 0.36.0) carries
  the newest stored counts but never fetches them again, so it keeps the usual `max_age`.
- `media[]` (`type`: `photo`, `video`, `gif` or `unknown`; `url`; `thumbnail_url` for video and
  GIF): https URLs only, at most 4. Posts cached before rules 0.30.0 list their images with
  `type: "unknown"` until the next re-check. Like the logo, media are not screened.

### `x.match`: does the linked post match the token? (depth=full)

The blended analysis above folds the post text into the coin's meaning. `x.match` keeps the
two apart and compares them, so a coin whose link points at an unrelated post no longer looks
like a perfect match. It is present at `depth=full` for tweet and profile links. For a profile
link, the display name, handle, bio, avatar and banner stand in for the post.

```json
"match": {
  "name":     {"score": 1.0, "how": "exact", "detail": "the post contains the name 'Pepe Wizard'"},
  "ticker":   {"score": 1.0, "how": "cashtag", "detail": "the post names $PWIZ"},
  "image":    {"score": 0.8, "best_distance": 9, "media_checked": 1,
               "detail": "best of 1 post image(s) is an edited copy of the logo (distance 9)"},
  "referent": {"x_label": null, "x_kind": null, "agrees": null, "confidence": 0.0},
  "x_categories": [{"label": "animal/frog", "confidence": 0.41}],
  "fit": 0.987,
  "verdict": "about_this_coin"
}
```

| Part | How it is computed |
|---|---|
| `name` | The token name against the post text (with the quoted and replied-to posts and the display names of their authors), with the same folding as names: homoglyphs, leet, emoji keywords, camelCase. `how` is one of: `exact` (the name as written appears in the post), `normalized` (it appears once both are folded and compacted), `segment` (some or all of the name's words appear; `score` is the share found), `fuzzy` (a close spelling), or `none` |
| `ticker` | `contract` (since rules 0.28.0: the post or bio carries the token's contract address, bare or inside a pump.fun/coin/`<mint>` or explorer URL; the strongest link there is, it makes the fit 1.0 on its own, and `detail` says when the post names the cashtag too), `cashtag` (`$TICKER`), `hashtag` (`#TICKER`), `bare` (the ticker as a word, or the profile handle; a lowercase everyday word like "dog" does not count), `fuzzy` (a cashtag one letter off), or `none` |
| `image` | Up to 4 images are fetched through the same guarded fetch, size caps and time caps as logos, and cached by URL. These are the post's photos and video thumbnails, then the quoted and replied-to posts' media, or a profile's avatar and banner. Each is perceptually hashed and compared with the logo. `best_distance` is the smallest Hamming distance: ≤ 8 is the same image (score 1.0), ≤ 14 an edited copy (0.8), ≤ 20 loosely similar (0.35) |
| `referent` | The engine is run on the post text alone, and separately on the token's name, ticker and image alone. `x_label` is what the post is about. `agrees` says whether that is the same referent the token points to on its own; it is `null` when either side has no confident referent |
| `x_categories` | Categories of the post read on its own (not blended) |
| `fit` | One 0–1 score combining the parts above (noisy-OR). The parts are continuous: the image score falls smoothly with the distance (1.0 at 0, 0.9 at 8, 0.7 at 14, 0.1 at 20, then 0), category agreement scales with the weaker side's confidence and referent agreement with the post's referent confidence. Clear referent disagreement halves it. A self-made profile is squashed below 0.6 (see `basis`). **Uncalibrated until Phase 6** |
| `basis` | What the fit rests on: `post_text` (name, ticker, contract address, referent or categories matched in the post text), `post_image` (a post image within distance 14 of the logo), `cashtag` (`$TICKER`), and for profile links `profile_name` (display name or handle), `profile_bio`, `profile_image` (avatar or banner). **A profile link with no `profile_bio` match, on an account not created more than a day before the token, cannot be `about_this_coin`**: its fit is mapped linearly from [0.2, 1] onto [0.2, 0.55], so it reads `related` and keeps its order. The display name, handle and avatar are set by whoever made the coin in the same minute; they are not evidence. An avatar match does not lift the cap for the same reason |
| `verdict` | `about_this_coin` if `fit ≥ 0.6`, `related` if `0.2 ≤ fit < 0.6`, `unrelated` if `fit < 0.2`, `unknown` when nothing could be fetched (deleted tweet, failed fetch) |

Flags: `x_content_mismatch` (warn) when the post or profile was fetched and `fit < 0.2` (since rules 0.28.0 a post that carries only the contract address is a `contract` match, fit 1.0, never a mismatch).
`x_image_match` (info) when a post image is within distance 14 of the logo.

Rough guide: a launch post naming the coin and its cashtag with the logo attached scores
0.95+. A post that only mentions `$TICKER` scores about 0.55 (`related`). A borrowed post by
a large account about something else scores near 0 (`unrelated`, usually alongside
`borrowed_narrative`).

### `x.account` and `x.credibility`: is the linked thing worth anything? (depth=full)

`x.match.fit` says only whether the linked post or profile is *about* this coin. Whether the
account behind it carries any weight is a separate question, answered here. Present when the
linked profile or the linked post's author was fetched.

```json
"account": {
  "handle": "glimmerdog",
  "created_at": "2026-10-07T11:53:00Z",
  "age_at_launch_s": 420,
  "posts_total": 3,
  "posts_about_coin": null,
  "name_changes": 0,
  "verified_type": null,
  "made_for_coin": true
},
"credibility": 0.05
```

| Field | Meaning |
|---|---|
| `account.handle` | The linked profile, or the linked post's author |
| `account.created_at`, `age_at_launch_s` | When the account was created, and the seconds from then to the token's creation (negative if the account is younger than the token). For profile links this is the account's age; `x.predates_token_by_s` stays `null` for them |
| `account.posts_total` | Posts on the account, when the profile was fetched (FxTwitter `tweets`); else `null` |
| `account.posts_about_coin` | Always `null` for now: no free source counts an account's posts about a coin |
| `account.name_changes`, `verified_type` | Username changes (X "about this account") and verification type (`blue`, `business`, `government`, `legacy`) |
| `account.made_for_coin` | Created less than a day before the token (or after it) **and** its handle or display name is the coin's name or ticker (affixes such as `official`, `coin`, `sol`, `onsol`, `cto` aside). Raises `x_account_made_for_coin` (info) |
| `credibility` | 0–1, how much the account is worth regardless of the match. A weighted mean of age at launch (log scale, full at a year; 0.35), followers (log scale, full at 100k; 0.35), posts (log scale, full at 3,000; 0.15) and verification (business/government 1.0, legacy 0.8, blue 0.3; 0.15), over whichever of these are known. Then ×0.85 for an account made for the coin, ×0.85 for renamed accounts (×0.3 for a spoofed tweet handle until rules 0.35.0), and divided by `1 + 0.05 × (reuse_rank − 1)` (floor ×0.75) when other coins linked the same post or profile first. Before rules 0.23.0 the first two halved the score and reuse used `0.15` with a floor of ×0.4. `null` when no account is known. **Uncalibrated until Phase 6** |

**Context, not a verdict (rules 0.23.0).** What the post says and the names of the accounts
involved carry the read. The account's age, size, renames and reuse are shown here and in the
info flags `recycled_x_account`, `fresh_x_account` and `x_account_made_for_coin`, and they
barely move anything else. Two uses remain: a profile link matched only by its own name is
still capped in `match.fit` unless the account predates the coin by a day (a name the deployer
just typed says nothing), and a large or verified account's post is still read as someone
else's narrative rather than the launch post. A large or verified narrative author adds a `celebrity` hint of 0.15, too little to make the
category on its own (0.4 and 0.35 before); a celebrity coin needs the account's name or the
post's text to name the person. `recycled_x_account` is `info` (it was `high`). Weigh
`credibility` lightly.

Rough guide: a profile made minutes before the coin with a handful of followers scores under
0.1; a year-old account with a few hundred followers about 0.5–0.65; an established verified
business account with 100k+ followers 0.9+. Read it together with `match.fit`: a perfect fit
on a credibility of 0.05 is the coin's own profile and says nothing; a `related` post by a
0.8 account is somebody else's narrative.

### `market.pair`: the token the coin trades against (all depths)

Most pump.fun coins trade against SOL; some against a stablecoin. Those say nothing about
the coin and only get reported. A coin paired against **another token** was launched into
that token's community, and it often builds on that token by name (e.g. "Baby Bonk" paired
with BONK). That pairing feeds the analysis. Since October 2026 pump.fun lets a coin pair with
**any other pump.fun coin**; on 2026-10-08 about a quarter of new coins did (TikTok Coin,
Fartcoin, X Coin, 4CHAN and many small coins), most of them without the `…pump` suffix.

```json
"pair": {
  "mint": "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263",
  "symbol": "BONK", "name": "Bonk",
  "kind": "token",
  "source": "onchain",
  "pumpfun": false,
  "builds_on": true,
  "builds_on_detail": "same ticker base as $BONK",
  "referent": {"label": "Bonk", "kind": "coin", "desc": "Solana dog coin; 'bonk' meme", "confidence": 0.95},
  "categories": [{"label": "animal/dog", "confidence": 0.97}]
}
```

| Field | Meaning |
|---|---|
| `kind` | `sol`, `stablecoin` (USDC, USDT, USD1, PYUSD), `lst` (JitoSOL, mSOL, bSOL, JupSOL), `major` (cbBTC, WBTC, WETH, ZEC, and pump.fun's own PUMP token): reported only. `token` and `tokenized_stock` feed the analysis |
| `underlying` | For `tokenized_stock`: the stock ticker (TSLA for TSLAx) |
| `source` | How the pair token was identified: `neutral` (SOL/stablecoin), `analysis` (our stored analysis of it), `db`, `onchain` (its Metaplex / Token-2022 metadata, cached for a week), `none` (unidentified) |
| `pumpfun` | Since rules 0.27.0: the pair token is itself a pump.fun coin (it has a pump.fun bonding curve, graduated or not; read on-chain, not from the `…pump` suffix). `null` for SOL, stablecoins and majors, and when not known |
| `builds_on` | The coin's name or ticker builds on the pair token's: same ticker base, ticker contains it (`BBONK`), or the name contains its ticker or a distinctive word of its name |
| `referent`, `categories` | What the pair token itself is about: from our stored analysis of it, else from reading its own name and ticker |

How it changes the analysis when `kind` is `token`:
- category `crypto_native/paired_ecosystem` is always added (it does not lift `crypto_native`),
  and flag `non_sol_pair` (info) is raised;
- when `builds_on`, category `derivative/pair_family` is added and the pair token's referent
  becomes a strong referent candidate for the coin (Baby Bonk → Bonk). Its categories count
  at 0.6× their confidence;
- otherwise the pair token's categories count weakly (0.25×) and its referent is reported
  here only: the coin's own name, ticker and logo still decide what it refers to;
- since rules 0.27.0 the `summary` names the pair token by ticker and name and says what it
  is. When the coin's own name says nothing (no referent, no theme, no X post it was launched
  on), the pairing leads: "Bao Bao ($BAO) was launched into the $OGCALLERS community, trading
  against it instead of SOL. $OGCALLERS is itself a pump.fun coin." Otherwise it follows the
  lead: "… It trades against $BULL (The Black Bull) instead of SOL. $BULL (The Black Bull) is
  itself a pump.fun coin about Ansem (Solana memecoin KOL)." (with "; its name builds on it"
  when `builds_on`). This replaces the old "Context: trades against … (that token)" clause;
  SOL, stablecoins and majors are never mentioned.

**Tokenized stocks (xStocks).** A pair token whose symbol is a stock ticker plus `x` (TSLAx,
NVDAx, SPYx) and whose name says "xStock" (or whose mint is one of Backed's `Xs…` addresses)
is `kind: "tokenized_stock"`. When the coin's name or ticker builds on the stock, the coin gets
`tradfi/tokenized_stock` (it was launched for that stock's crowd) instead of
`crypto_native/paired_ecosystem`; since rules 0.30.0 a coin that does not build on it gets only
`crypto_native/paired_ecosystem` (the pair is where it trades, not what it is about). The company comes from
`data/stocks.yaml` (64 large caps, meme stocks and index ETFs, e.g. Tesla → `celebrity/elon`,
Nvidia → `ai_agent`). When the coin's name or ticker builds on the company or stock ticker
("Tesla Moon", `$NVDAMOON`) the company becomes the referent; otherwise only its categories
count, weakly (before rules 0.30.0; since then they do not count). Company names and tickers are also understood in the coin itself ("Tesla",
"$NVDA", "TSLAx"); common-word names and tickers (Apple, Meta, COIN, HOOD, SPY) only count in
an unambiguous form ("apple inc", "metax").

When the pair token is itself a pump.fun coin (`pumpfun: true`) TokenSage has never analysed, a
basic analysis of it is queued in the background, so later coins paired with it get its full
meaning. (Before rules 0.27.0 only pair tokens ending in `pump` were queued.)

`market.pair` is `null` when the quote mint is unknown, e.g. a coin analysed from hints
before it is visible on-chain.

### `market.creator_fee`: where the creator fee goes (all depths, since rules 0.19.0)

pump.fun charges a creator fee on every trade (0.30% on the bonding curve, tiered on
PumpSwap). Since 2025–2026 a coin can redirect it, and the redirect is on-chain, so TokenSage
reads it in the same `getMultipleAccounts` call as the mint and the curve:

- **holder rewards coin** (`is_holder_reward` on the curve, Sept 2026): the fee is set aside
  for holders and pump.fun pays it out; there is nothing for the creator to claim;
- **fee sharing** (Jan 2026): the curve's creator field is re-pointed at a Pump Fees
  `SharingConfig` whose shareholders (up to 10, shares in basis points summing to 10,000) are
  paid. A shareholder is a plain wallet (the creator's or anyone's), a **GitHub-linked**
  account (a `SocialFeePda`, Feb 2026: only that GitHub user can claim, through pump.fun), or a
  **charity** (a `DonationFeePda` escrow cranked into donate.gg, Apr 2026);
- **cashback coin** (deprecated): the fee goes back to traders;
- otherwise the fee goes straight to the wallet in the curve's creator field.

```json
"creator": "8PQxd6VmfGPMyg8WPnfkT9jUTmtE7UsnDmvBKXeAVP9z",
"creator_onchain": "3Afd7nZqNmexpuSivoCq1a8mzEjhgs7JUbv8YhURFih4",
"creator_kind": "sharing_config",
"creator_fee": {
  "destination": "charity",
  "mechanism": "sharing_config",
  "creator_fee_bps": 0,
  "admin": "8PQxd6VmfGPMyg8WPnfkT9jUTmtE7UsnDmvBKXeAVP9z",
  "sharing_config": "3Afd7nZqNmexpuSivoCq1a8mzEjhgs7JUbv8YhURFih4",
  "sharing_version": 2,
  "mutable": false,
  "split": true,
  "shares": {"creator": 0.01, "charity": 0.99},
  "recipients": [
    {"address": "8PQxd6VmfGPMyg8WPnfkT9jUTmtE7UsnDmvBKXeAVP9z", "share": 0.01, "share_bps": 100, "kind": "creator", "is_creator": true},
    {"address": "CYoJ4CC1oGt1Hk1y2XZQ9aDJHsh7kZSFSHMWvChAgyxC", "share": 0.99, "share_bps": 9900, "kind": "charity",
     "charity_config_id": "H16fEMZN9b8Zmhh5Ara343WdZdSdgn2P8oUkAGdB57Ru", "lifetime_received": 57.286407196}
  ],
  "summary": "creator fees go to charity: 99% to a charity via donate.gg, 1% to the creator wallet"
}
```

| Field | Meaning |
|---|---|
| `destination` | `creator` (the creator wallet, directly or as the only shareholder), `wallet` (one other wallet), `split` (several recipients, none of charity/GitHub/social kind holding half, or two of those kinds at 50% each; one wallet holding most of a split is still `split`), `holder_rewards`, `charity` (donate.gg charities hold ≥ 50% together), `github` (GitHub-linked accounts hold ≥ 50% together), `social` (X- or pump.fun-linked accounts hold ≥ 50% together; pump.fun's own docs say only GitHub is supported, so expect this to stay rare), `other` (a single recipient owned by some other program), `cashback`, `unknown` (the config could not be read, or, since rules 0.21.0, one of several recipients could not be classified, e.g. a failed read or a program address that does not exist yet; see `caveats`). Expect new values over time |
| `mechanism` | `direct` (fee accrues to the curve's creator wallet), `sharing_config`, `holder_rewards`, `cashback` |
| `admin` | Fee sharing: the wallet that controls the split. It is what `market.creator` reports for such a coin. Null otherwise |
| `mutable` | Fee sharing: `true` while the admin can still change the split (one update is allowed on the current program version, then the admin is revoked), `false` once it is final |
| `split`, `shares` | More than one recipient; the share of the fee per recipient kind (`creator`, `wallet`, `github`, `charity`, `x`, `pump`, `social`, `program`, `unresolved`) |
| `recipients[]` | Each shareholder: `address`, `share` / `share_bps`, `kind` (`creator`, `wallet`, `github`, `x`, `pump`, `social`, `charity`, `program`, `unresolved`), `is_creator`; for a GitHub recipient `user_id` (the numeric GitHub account id; anyone can create the on-chain account that holds it, so since rules 0.21.0 a value that is not a plain id is reported as `null` and never echoed, and since rules 0.24.0 that includes any GitHub value that is not all digits), `url` (the public api.github.com record for that id) and `github_login` (always `null` since rules 0.22.0: the login is not looked up, so TokenSage needs no GitHub token) and `lifetime_received` (SOL that GitHub account has claimed across all its coins: a measure of how established it is; read from the chain on every analysis since rules 0.21.0); for a charity `charity_config_id` (the donate.gg config; donate.gg does not publish a free lookup, so the charity's name is not resolved) and `lifetime_received` (what this coin has donated so far, in its quote token; `null` since rules 0.24.0 when the quote token's decimals are not known, rather than a wrong unit) |
| `creator_fee_bps` | A custom creator fee rate set at creation; 0 or null means pump.fun's standard schedule (custom rates exist only on custom-pair coins) |
| `summary` | One sentence, ready to show |

Flags (all `info`): `creator_fee_holders`, `creator_fee_charity`, `creator_fee_github`,
`creator_fee_social`, `creator_fee_wallet`, `creator_fee_split`, `creator_fee_other`,
`creator_fee_cashback`. No flag is raised when the
fee simply goes to the creator. The analysis `summary` gets a "Creator fees: …" sentence in
the same cases.

What it means for `market.creator`: before rules 0.19.0 a fee-shared or holder-rewards coin
reported the PDA as `creator`. Now `creator` is the sharing config's admin (the wallet that
opted the coin in, which is the launch wallet unless a community takeover re-pointed it) and
on a holder-rewards coin it is the launch wallet when pump.fun's frontend API or the creation
transaction gave it, else `null`. The raw field is `creator_onchain`.

Caveats: pump.fun's frontend API has its own `is_charity` flag, set when the creator chose a
charity in the app; TokenSage reports what the chain says, and the two can disagree while
the app has not yet (or no longer) written the donation PDA into the config. A community
takeover (`admin_cto`) can re-point the fee at any time, so re-read rather than cache
`creator_fee` for long. `creator_fee` is `null` for a non-pump.fun mint and for a coin
analysed from hints before it is visible on-chain. Cost: the sharing config rides in the
resolver's one batched read; a fee-shared coin whose shareholders are not just its admin
costs one more `getMultipleAccounts` (1 Helius credit, only the first 256 bytes of each
account) the first time each recipient is seen; a GitHub, X or charity recipient's account is
re-read on every analysis (its running total moves), a plain wallet's is cached for a week.

## Other endpoints

| Call | Purpose |
|---|---|
| `POST /v1/tokens:batch` with `{"cas": [...≤50], "depth": "basic", "callback_url": "https://…"}` | Prefetch. Returns cached analyses immediately and `pending` + `job_id` for the rest. Never waits. `callback_url` is optional (see below). Items are handled one by one: if the daily quota runs out or the queue is full partway through, the remaining items come back as `status: "failed"` with `error: "quota_exceeded"` or `"overloaded"` and `retry_after_s`, while items already queued keep their `job_id`. A coin whose analysis failed for good in the last 10 minutes (20 s for `token_not_found`) comes back as `status: "failed"` with its code in `error` (`token_not_found`, `not_a_token_mint` or `not_pumpfun`) instead of failing the whole batch. A CA may be given as a pump.fun or explorer URL here; the item's `ca` is the bare mint |
| `POST /v1/tokens/{ca}` with `{"hints": {...}}` | Same as the GET, with metadata you already have (see below) |
| `POST /v1/tokens:now` with `{"cas": [...≤50], "wait": 0-10}` | Since rules 0.34.0: fresh trends and story heat for coins already read at full depth, see below. Free of the read quotas; new refreshes count against `NOW_PER_DAY` per key (429 `quota_exceeded`) and the queue limit (503 `overloaded`) |
| `GET /v1/jobs/{job_id}` | An analysis job (a `job_id` from `/v1/tokens` or a batch item: one your key started, or an internal one your request joined; another key's job, or any other id, is `404 job_not_found`): `pending \| running \| done \| failed`, with the result when done. `result.status` is `complete` or `partial`, exactly as `GET /v1/tokens/{ca}` would report it (webhook callbacks carry the same) |
| `GET /v1/meta` | Schema/rule versions, the full category taxonomy, flag codes, and the disclaimer. Use it instead of hard-coding labels |
| `GET /healthz` | Liveness (no auth) |

### Fresh trends and story heat at decision time (`POST /v1/tokens:now`, since rules 0.34.0)

A full read's `trend` block is what was trending when the read ran, and since rules 0.37.0 its `story_heat` is the story's market at that moment, so a decision made on a fresh read needs no call here. A client that keeps the read and decides later can ask for the coin as it stands now. Per CA, `items[]` holds `{ca, status, as_of, trend, story_heat, error}`:

- `status`: `complete` (refreshed less than `NOW_MAX_AGE_S`, 300 s, ago), `pending` (a refresh is running: the fields are the previous refresh's when there is one; ask again or pass `wait`), `unavailable` (`error: "no_full_read"`: the coin has no full-depth read to refresh) or `invalid`.
- `trend`: the `analysis.trend` block matched again against the Wikipedia, Google Trends and X lists of the moment, on the full read's own inputs: name, ticker, description, the X post and the posts it quotes or replies to, the logo text and every referent the full read matched (reads from before this change: the chosen referent only), with the same rules (gate, novelty). The name searches (news, Bluesky) are not repeated; their hits from the full read are kept.
- `story_heat`: how the coin's story trades now, from GeckoTerminal's top 20 Solana pools for it. The story is the lineage original's name when the coin is a copy or reference, else the referent's label (null for a generic or missing referent). `coins` is how many pump.fun coins in those pools, in a pool opened in the last 7 days, have the story as their whole name or ticker (the lineage original whatever its name or launchpad; an older or non-pump.fun namesake such as POPCAT for "cat" is not counted), `leader` the one with the largest market cap (`mint`, `name`, `symbol`, `pool`, `mcap_usd`, `change_5m_pct`, `change_1h_pct`, `volume_5m_usd`, `volume_1h_usd`, `peak_minutes_ago` since its highest 15-minute high of the last 24 h and `from_peak_pct`, its price against that high), and `wave_volume_1h_usd` / `wave_volume_5m_usd` their summed volume. The asking coin may be among them; it leads its story when `leader.mint` is its own mint. A story's heat is shared by every coin on it for 5 minutes; `status` is `failed` or `rate_limited` (GeckoTerminal's free tier) when it could not be read, in which case the last good reading is served if there is one.

### Passing metadata you already have (hints)

If you already hold a coin's pump.fun data, pass it as hints. TokenSage then skips the IPFS
metadata fetch, which is faster and saves RPC credits. A coin seconds old that is not yet
visible on-chain is analysed from the hints instead of returning `404 token_not_found`.

- Single coin: `POST /v1/tokens/{ca}` takes the same query parameters as the GET, plus an
  optional JSON body `{"hints": {...}}`.
- Batch: alongside `cas`, send `items: [{"ca": "...", "hints": {...}}]`. Both forms may be
  mixed in one request, at most 50 CAs in total.

```json
{"hints": {"name": "Peanut the Squirrel 2.0", "symbol": "PNUT2",
           "description": "...", "image_url": "https://ipfs.io/ipfs/bafk...",
           "twitter": "https://x.com/...", "telegram": null, "website": null,
           "created_at": "2026-10-06T19:41:07Z"}}
```

Every field is optional. How hints are treated:

- **Untrusted.** Strings are length-capped and cleaned exactly like fetched metadata. The image
  URL is downloaded through the same SSRF guard (https, public hosts, size and time caps), so
  an unsafe URL is simply not fetched.
- **Still verified on-chain.** TokenSage still reads the mint and bonding curve. If the on-chain
  name or symbol differs from a hint, the on-chain value wins and a caveat says so.
  `created_at` replaces the slow signature-history lookup when nothing better is known. It
  never overrides a creation time from pump.fun or the chain, and is replaced once one is
  available.
- **Visible in the result.** `caveats` contains `hints: metadata supplied by caller`, and
  `evidence` has an entry with `kind: "provenance"` and `source: "hints:caller"` listing the
  fields used.
- **Not on-chain yet.** The result is `partial`, with the caveat
  `partial: mint not yet visible on-chain; analysed from caller hints (market data missing)`.
  `market` fields stay null. A partial result is cached for only 60 seconds, so requesting
  it again shortly afterwards re-analyses it with the on-chain view.
- **Chain not readable.** When the server's RPC refuses or fails (a 429, a 5xx, no answer),
  a read with metadata hints is analysed from them the same way instead of failing: `partial`,
  with the caveat `partial: the chain could not be read (RPC unavailable); analysed from caller
  hints (market data missing)`. Without hints the read fails and is retried, as before.
- A cached analysis that is still fresh is returned as is; hints only matter when a new
  analysis runs. Hints are never cached as the coin's metadata.
- **Private to the key that sent them.** An analysis built from hint metadata is not served to
  another key as a cache hit, and does not count towards shared X-reuse counts or launch
  waves. Keys named in the server's `TRUSTED_HINT_KEYS` (first-party consumers) are the
  exception: their hinted reads are stored and counted like fetched ones.

### Webhook callbacks (optional)

If a batch request carries `callback_url`, TokenSage POSTs the finished `JobResponse` JSON
(the same body `GET /v1/jobs/{job_id}` returns, including `result` or `error`) to that URL once
per job that was not already cached. Rules:

- The URL must be `https` on a public host (validated at submit time and again at delivery;
  otherwise `400 invalid_callback_url`). No redirects are followed.
- Answer with any `2xx` within 8 s. Anything else is retried twice, 30 s apart, then dropped;
  the job result itself stays available via `GET /v1/jobs/{job_id}` either way.
- Every delivery is signed. Headers: `X-TokenSage-Signature: sha256=<hex>`,
  `X-TokenSage-Timestamp: <unix seconds>`, `X-TokenSage-Job: <job_id>`. The signature is
  HMAC-SHA256 over the string `"{timestamp}.{raw body}"`, keyed with the **SHA-256 hex digest
  of your API key** (so no second secret has to be exchanged). Verify it and reject stale
  timestamps (older than ~5 min):

```python
import hashlib, hmac, time

def verify(api_key: str, headers: dict, raw_body: bytes) -> bool:
    secret = hashlib.sha256(api_key.encode()).hexdigest().encode()
    ts = headers["X-TokenSage-Timestamp"]
    if abs(time.time() - int(ts)) > 300:
        return False
    expected = "sha256=" + hmac.new(secret, f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, headers["X-TokenSage-Signature"])
```

Deliveries can arrive out of order and, in rare retry cases, twice; key your handling on
`job_id` (or `result.ca` + `result.depth`).

## Admin API (owner only)

Everything under `/admin/v1` needs `Authorization: Bearer <ADMIN_KEY>` (on Render the
`ADMIN_KEY` env var is generated; copy it from the dashboard). Any other key gets `403
forbidden`. Use it from your own server to issue keys and watch the service; never ship the
admin key to a browser or app. All schemas are in `/openapi.json` under the `admin` tag.

The read-only monitoring calls (`status`, `usage`, `recall`, `helius`, `upstreams`, `queue`
and `signals`, all `GET`) also accept `Authorization: Bearer <MONITOR_KEY>`, so a service that
only reads meters need not hold the admin key. Set `MONITOR_KEY` to a long random value to turn
it on (unset or empty, it is off and matches nothing). It is refused with `403 forbidden` on
everything else: key listing, create, limit changes, rotate and revoke, `/jobs` and job retry.

| Call | Purpose |
|---|---|
| `GET /admin/v1/status` | Queue (pending, running, done and failed in the last 24 h, age of the oldest pending job), upstream source health, today's usage per key, the last day's referent recall, and versions |
| `GET /admin/v1/keys` (`?include_revoked=true`) | Every consumer key with its limits and today's usage. `source` is `env` (from `API_KEYS`, read-only) or `db` (managed here) |
| `POST /admin/v1/keys` with `{"name": "app-server", "rate_per_min": 300, "full_per_day": 20000, "refresh_per_day": 200}` | Create a key; omitted limits take the service defaults. `201` with the raw key in `key`. **It is shown once**; only its SHA-256 is stored. Names are `[A-Za-z0-9_.-]{1,64}` and never reused, even after a revoke (`409 key_exists`) |
| `PATCH /admin/v1/keys/{name}` with any of the three limits | Change a managed key's limits; effective on its next request |
| `POST /admin/v1/keys/{name}/rotate` | New secret for a managed key, returned once in `key`; the old one stops working at once. Limits and usage carry over |
| `DELETE /admin/v1/keys/{name}` | Revoke a managed key at once; its usage history is kept |
| `GET /admin/v1/usage?days=7&key=app-server` | Daily `requests`, `full_calls` and `refreshes` per key (UTC days, newest first, up to 90) |
| `GET /admin/v1/jobs?status=failed&mint=…&depth=…&limit=50` | Recent jobs, newest first, with `error_code` and `last_error` |
| `POST /admin/v1/jobs/{id}/retry` | Enqueue a failed job again with its original hints. Returns the new job (or the open one for the same token and depth); `409 job_not_failed` otherwise |
| `GET /admin/v1/recall?hours=24` | How often the engine resolved what coins refer to, per depth |
| `GET /admin/v1/helius?days=30&hours=48` | Solana RPC (Helius) calls and credits: this hour, today, last 24 h and 7 days, the billing cycle so far, its projection at the last 24 hours' pace against `HELIUS_PLAN_CREDITS`, days until the credits run out, 429s, errors, latency and peak requests per second; a per-method table; hourly and daily series |
| `GET /admin/v1/upstreams?hours=24` | Every upstream (Helius, Wikipedia, Google News and Trends, GeckoTerminal, CoinGecko, the X sources, IPFS gateways, pump.fun, `other` for metadata hosts): calls, errors, error rate, 429s, average and max latency, peak req/s, circuit-breaker state, and calls per hour |
| `GET /admin/v1/queue?hours=24` | Job timing per depth (queue wait, processing and total, p50/p95/max), where an analysis's processing time goes (`stages`: resolve, metadata, db_context, basic_x, engine, full_depth, persist, total; p50/p95 per depth), counts per kind, failures by error code, jobs per hour, who requested them, retried and stuck jobs, and jobs running past `JOB_MAX_S` (`long_running`) |
| `GET /admin/v1/db?limit=25` | What the database is doing now: every busy connection with its statement and how long it has run (`sessions`, oldest first), idle connections against `max_connections`, and the statements that cost the most in all (`statements`, from `pg_stat_statements` when the extension is on; `statements_available` says) |
| `POST /admin/v1/db/sessions/{pid}/terminate` | End one database session (`pg_terminate_backend`): its transaction rolls back and its locks are released. For a connection a dead process left holding a lock. `ADMIN_KEY` only; `terminated` is false when no such session exists |
| `GET /admin/v1/signals?hours=6` | Each trend source's status as recent full reads saw it, knowledge-table freshness (trends, known coins, top volume, gazetteer, tokens), paid X spend against its cap, and analyses per depth with how many found a referent |

### Admin panel

`GET /admin` serves a browser panel over these calls. Paste the `ADMIN_KEY` into it (kept in
the tab, or in the browser with *remember*); the page itself carries no data. It shows alerts
(credits projected past the plan, 429s, open breakers, a stalled queue, failing sources), the
Helius credit gauges and charts, queue and job timing, every upstream's health, trend and
knowledge freshness, API keys with create, limit, rotate and revoke, and recent jobs with retry.
It refreshes every 30 s by default.

Upstream calls are counted in each process and written to `upstream_usage` every 30 s, so
the numbers trail live traffic by up to that long. Helius credits are counted from each
method's price: 1 for standard RPC calls, 10 for DAS (`getAsset`) and `getProgramAccounts`;
`HELIUS_CREDIT_COSTS="getTransaction:10,..."` overrides prices if Helius changes them. A call
counts as billed when Helius answered it; 429s and HTTP or transport errors are counted as
calls but not credits, so compare with the Helius dashboard if the two drift. Set the plan
with `HELIUS_PLAN_CREDITS` (default 1,000,000, the Free plan; Developer is 10,000,000),
`HELIUS_BILLING_DAY` (the day of the month credits reset, default 1) and `HELIUS_RPS_LIMIT`
(default 10; Developer is 50). Peak req/s is per process.

Changing an env key (`PATCH`, `rotate`, `DELETE`) returns `409 read_only`; edit `API_KEYS`
instead. Key changes apply immediately on the instance that made them and within 30 s on any
other API instance.

```bash
curl -s -X POST "$BASE/admin/v1/keys" -H "Authorization: Bearer $ADMIN_KEY" \
  -H 'Content-Type: application/json' -d '{"name": "app-server", "full_per_day": 20000}'
```

## Recommended client behaviour

```python
async def analyze(ca: str) -> dict | None:
    for attempt in range(8):
        r = await http.get(f"{BASE}/v1/tokens/{ca}", params={"wait": 10}, headers=AUTH)
        if r.status_code == 200:
            return r.json()
        if r.status_code == 202:
            await asyncio.sleep(int(r.headers.get("Retry-After", "3")))
            continue
        if r.status_code in (429, 503):
            await asyncio.sleep(int(r.headers.get("Retry-After", "5")))
            continue
        return None  # 400/401/404/422: don't retry
    return None
```

- Parse responses leniently. The schemas in `openapi.v1.json` say `additionalProperties: false`
  because the server never sends undeclared fields, but v1 adds fields, categories and flag
  codes over time. A generated client that rejects unknown fields or enum values will break on
  the next deploy; configure it to ignore them.
- Treat all strings in `raw`, `x.text`, `image.ocr` and `summary` as untrusted: escape them.
- Only `https` URLs are returned in link fields; anything else arrives as `null`.
- Cache on your side by `ca` + `analysis.analyzed_at` if you display results repeatedly.

## Example

```bash
curl -s -H "Authorization: Bearer $TOKENSAGE_KEY" \
  "https://tokensage-api.onrender.com/v1/tokens/3arUrpH3nzaRJbbpVgY42dcqSq9A5BFgUxKozZ4npump?depth=full&wait=15" | jq .
```
