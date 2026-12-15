# TREND_D1_ENSEMBLE — daily BTC/ETH trend, paper-only sleeve

**Paper only. No code path places an order.** The module never imports any broker, router, trading-loop,
sentry or trading-mode code; it reads public Binance klines / ticker price / funding history and writes its own
tables (`trend_d1_state`, `trend_d1_fills`, `trend_d1_daily`). It is deliberately NOT written to `trades` / `paper_*`
(position caps, closers, syncers and the known-unreliable paper $PnL cannot see it).
Disabled unless `TREND_D1_ENABLED=true`. `TREND_D1_PAPER_ONLY` must be `true` or the scheduler refuses to start.

This is a risk-managed trend/beta sleeve, **not proven alpha** (backtest OOS Sharpe ~0.4, t<1). It is judged on
*implementation fidelity* (paper tracks the backtest replayed on the same days), not on statistical significance.

## Variants (each has its own virtual `TREND_D1_START_EQUITY`, split equally across symbols)
| Variant | Rule | Vol window |
|---|---|---|
| `A` | Approved "Variant A": lookbacks 10/20/30/60/90, enter close > prior L-day high, exit close < prior L/2-day low | 20d |
| `Z9` | Zarattini-Pagani-Barbon nine-model: 5/10/20/30/60/90/150/250/360, exit on a channel-**midpoint trailing stop that only ratchets up** | 90d |
| `BENCH` | Control: vol-scaled **always-long** (no trend gate), same band and 90d vol as Z9. Never halted by the kill rule | 90d |
| `SHORT4` | optional ablation: 5/10/20/30 with the Z9 trail | 90d |

All: long-only, size = ensemble signal x `TREND_D1_TARGET_VOL` / realised vol, capped at `TREND_D1_MAX_LEV`, 20% rebalance band,
decision at 00:05 UTC on the just-closed daily bar, taker fee 5 bp + 2 bp adverse slippage, real Binance funding accrued on held units.
`TREND_D1_TARGET_VOL` is validated to 0.10-0.25.

## Daily tracking and 90-day review
Every closed UTC day, per (variant, symbol): paper return, backtest-replay return for the same day, difference in bp,
fees, real funding paid vs funding the backtest assumed. `GET /trend-d1/status` (read-only; also `/api/trend-d1/status`) returns
`summarize()`: tracking error (median |delta| vs the 10 bp tolerance), paper vs replay cumulative return, max drawdown vs the 12% kill line,
last-90-day return vs the backtest 5th percentile, closed round-trips / PF / fees, and `vs_bench_paper`.
`/trend-d1/daily?variant=A` and `/trend-d1/fills?variant=Z9` list the raw rows.

Kill criteria (flagged in the summary; only enforced, i.e. halt + flatten, when `TREND_D1_KILL_ENFORCE=true`):
sleeve DD > `TREND_D1_KILL_DD` (12%), 90-day return below the backtest 5th percentile, or median tracking error > 10 bp (= an implementation bug).
Day-1 note: the bootstrap entry (the sleeve adopts the backtest's current position) pays an entry cost the backtest does not charge.

## Offline comparison (no DB, public data only)
```
PYTHONPATH=. python scripts/trend_d1_compare.py                                 # 10% vol, flat 10% funding
PYTHONPATH=. python scripts/trend_d1_compare.py --target-vol 0.25 --real-funding --variants A,Z9,SHORT4,BENCH
```
Prints full-history and out-of-sample (`--oos-start`, default 2025-04-01) tables per symbol and for the equal-weight book, plus the delta vs BENCH.

## Deploy (needs Toomas's explicit go; QT VPS does it — do not pull/checkout/stash on the dirty VPS tree)
1. Land the code (new files + 3 small wiring edits, see the PR). New tables are created additively by `init_db_schema()` on start.
2. Add to the VPS `.env`: `TREND_D1_ENABLED=true` (everything else defaults; `BINANCE_DRY_RUN`, `TRADING_MODE`, Sentry flags untouched).
3. Restart **only the backend container** (`ai-trading-backend`) in a quiet window. First daily run happens ~45 s after start (bootstraps the position), then 00:05 UTC daily.
4. Verify: log line `TREND_D1 paper sleeve scheduled under supervisor`; `curl /trend-d1/status`; `trend_d1_state` has rows.
Rollback: `TREND_D1_ENABLED=false` + restart; tables are inert.
