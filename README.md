# TailWatch — Solana long-tail sentinel agent

**An autonomous agent that watches a Solana wallet's long-tail tokens so the
holder doesn't have to — and tells them, with numbers, when a position has
become hard to exit.**

Built for the **CoinGecko × Superteam "Long Tail" hackathon, AI Agents track**
(1–15 Dec 2026). Python 3.11+ standard library only — zero pip installs.

![TailWatch dashboard](screenshots/dashboard.png)

## The problem

Long-tail Solana tokens (memecoins, micro-caps) don't usually kill a holder
with a slow decline. They kill with a liquidity event: the pool drains, the
price gaps 60% in an hour, and a position that looked like $18,000 on a
portfolio tracker turns out to be 15% of the entire pool — unsellable at
anything near the quoted price.

Portfolio trackers show you the quoted price. TailWatch answers the question
that actually matters at 3am: **"If I had to get out right now, could I — and
what would it cost me?"** It scores every meaningful holding for exit
feasibility, liquidity depth, volatility, concentration, age, and authority
risk; emits a HOLD / WATCH / TRIM-ALERT / EXIT-ALERT decision with a one-line
numeric reason; and remembers every run, so the next check can say *"pool
liquidity drained 35% since last check — the exit window is closing"* instead
of just showing a new number.

Real example from the demo run below: a public wallet holding **$18,111 of
CALYPSO** (47.8% of the wallet, token 9 hours old, +2,928% in 24h) where the
position alone is **15.7% of the top pool's liquidity** — an estimated
**~24% slippage** to exit in full. TailWatch flags it `EXIT-ALERT`, risk
80/100, and shows every factor behind that call.

## Quickstart

You need a Coingecko API key with **Analyst plan or above** (wallet balances
are an Analyst+ endpoint). Then:

```bash
cp .env.example .env        # add your COINGECKO_API_KEY to .env
python3 agent.py --demo     # watch a real public long-tail wallet, read-only
```

That's it. No dependencies to install. Point it at any Solana wallet:

```bash
python3 agent.py --wallet <SOLANA_ADDRESS>     # one-shot report
python3 agent.py --demo --serve                # web dashboard on http://127.0.0.1:8765
python3 agent.py --wallet <ADDR> --watch 15    # loop: re-check every 15 min, print changes/alerts
python3 agent.py --demo --html dashboard.html  # static dashboard file
```

Options: `--min-value` (ignore positions below $X, default 10), `--top`
(score at most N positions, default 10), `--port`, `--no-cache`, `--no-color`.

![TailWatch CLI report](screenshots/cli-report.png)

## How the agent works

```
OBSERVE   wallet balances (top 50 by value) -> enrich each meaningful tail
          position with token info + top pools -> trending pools for context
SCORE     6 transparent factors -> 0-100 risk score, raw numbers always shown
DECIDE    HOLD / WATCH / TRIM-ALERT / EXIT-ALERT + one-line numeric reason
REPORT    CLI report and/or local web dashboard (dark theme, risk badges,
          expandable factor breakdown, decision-log timeline)
REMEMBER  every run appends to state/decision_log.jsonl; the next run diffs
          price / liquidity / score / decision against it and escalates
```

### Risk score — every factor, no black box

| Factor | Weight | What it measures |
|---|---|---|
| Exit feasibility | 35 | Position size vs top-pool reserve; estimated AMM exit slippage `V / (R/2 + V)` |
| Liquidity depth | 15 | Absolute top-pool reserve (log scale: $500 → critical, $5M → negligible) |
| Volatility | 20 | 1h and 24h price change in the top pool |
| Wallet concentration | 15 | Share of total wallet value in this one token |
| Token age | 10 | Age of the oldest top pool; brand-new tokens die young |
| Authority & score | 5 | Live mint/freeze authority, GeckoTerminal GT Score, holder count |

Missing data is never invented: if the API returns no pool data for a token,
those factors are marked `n/a`, excluded, and the remaining weights are
renormalized — and the decision reason says exit feasibility is *unknown*
rather than pretending it's fine. Core assets (native/wrapped SOL, USDC,
USDT) are scored as core, not tail.

### Decision rules

Hard triggers override the blended score, because a draining pool doesn't
wait for a weighted average:

- **EXIT-ALERT** — risk ≥ 75, *or* pool liquidity drained ≥ 30% since last
  check, *or* price fell ≥ 40% since last check.
- **TRIM-ALERT** — risk ≥ 55, *or* liquidity down ≥ 15% since last check,
  *or* risk ≥ 45 with ≥ 25% wallet concentration.
- **WATCH** — risk ≥ 35, *or* price moved ≥ 20% since last check, *or*
  insufficient data to score.
- **HOLD** — everything else, with the exit cost stated.

![Factor breakdown](screenshots/dashboard-factors.png)

## How Coingecko API is used

CoinGecko API data is the product's entire sensory system — every number in
every report comes from these endpoints (base
`https://pro-api.coingecko.com/api/v3`, header `x-cg-pro-api-key`):

| Endpoint | Used for |
|---|---|
| `GET /onchain/wallets/{address}/balances?networks=solana` | The wallet's top-50 holdings by value: balance, price, value, 24h change, pool reserve. Also reports the wallet's true holding count (the demo wallet holds 807 tokens; TailWatch says so instead of pretending 50 is all of them). |
| `GET /onchain/networks/solana/tokens/{address}?include=top_pools` | Top pools per holding: reserve (liquidity), volume windows, price-change windows (1h/6h/24h), pool creation time, buy/sell counts. This drives exit feasibility, depth, volatility, and age. |
| `GET /onchain/networks/solana/tokens/{address}/info` | Safety: mint/freeze authority, GT Score, holder count, logo. |
| `GET /onchain/networks/solana/trending_pools` | Market context section in every report. |

Good-citizen details: responses are cached on disk with per-endpoint TTLs
(60s balances, 120s pools, 300s trending, 900s token info), 429s back off
with `Retry-After` respected, and every report footer shows how many API
calls the run actually made (a cold demo run is 18 calls; a warm one ~6).
Errors degrade gracefully — a failed call marks factors unavailable and is
listed in the report, never a crash, never a fabricated number.

**Attribution:** every screen that shows data carries "Data by Coingecko
API". Risk scores and decisions are computed by TailWatch — they are not
Coingecko fields, and the UI says so.

## How Solana is used

TailWatch is Solana-native end to end:

- It watches a **Solana wallet** (`networks=solana`, native SOL included) and
  enriches positions with **Solana onchain pool data** — reserves, volumes,
  and price windows from the actual DEX pools (PumpSwap, Raydium, etc.)
  where the holder would have to sell.
- The core insight is Solana-specific: long-tail Solana tokens trade in
  shallow AMM pools where *your position relative to pool reserve* — not the
  quoted price — determines what your holding is worth. Exit feasibility is
  computed from that onchain reality.
- Safety checks use Solana token authorities (mint/freeze) from token info.
- Read-only by design: no wallet connection, no signing, no transactions.
  It works on any public address, including wallets you don't own — which is
  also how the demo works.

### Demo wallet

`--demo` watches `EnPjBjzy6zaufzpZ2m3Q8nPS3KpyiRxNLKtcSiMYwWCa`, a **public**
active long-tail holder found via the Coingecko API (a top holder of a
trending Solana token). It is not the author's wallet and is used read-only,
labeled as a public demo wallet in the CLI, dashboard, and here. Any judge
can reproduce the exact run with two commands and their own key.

## Architecture

Single file, standard library only (`urllib`, `http.server`, `argparse`):

```
agent.py        the whole agent: API client (cache/backoff), observe,
                score, decide, decision log, CLI report, dashboard, watch loop
test_agent.py   20 fixture-based unit tests (scoring, decisions, memory diff,
                rendering) — no network
.env.example    key template (copy to .env; .env is gitignored)
screenshots/    dashboard, factor breakdown, CLI report (real demo data)
state/          decision_log.jsonl — agent memory (created at runtime, gitignored)
.cache/         API response cache (created at runtime, gitignored)
```

Run the tests:

```bash
python3 -m unittest test_agent -v
```

## Limitations (honest list)

- **Top-50 window.** The balances endpoint returns the top 50 holdings by
  value. TailWatch reports the wallet's true holding count when the API
  provides it, but positions below the top 50 are not scored.
- **Slippage is an estimate.** `V / (R/2 + V)` approximates a single-pool AMM
  exit; routers splitting across pools (and MEV) will differ. It is labeled
  "est." everywhere it appears.
- **Scores are heuristics, not truth.** Weights and thresholds are documented
  above and in code; they encode "can I exit?" risk, not price prediction.
  TailWatch never says a token will go up or down.
- **No push alerts yet.** `--watch` prints changes/alerts to the terminal;
  Telegram/webhook delivery is the obvious next step, deliberately out of
  scope for a zero-dependency build.
- **Analyst+ key required** for wallet balances. With a lower plan the agent
  reports the API error instead of guessing.
- Decisions are advisory only. TailWatch cannot and does not trade.

## License

MIT. Data by Coingecko API. Not financial advice.
