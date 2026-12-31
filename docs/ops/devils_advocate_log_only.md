# DEVILS_ADVOCATE_LOG_ONLY — cheap "case against this trade" review (paper / demo only)

**Log-only. It never blocks, delays, resizes or changes an order.** After a paper (Binance) or demo (cTrader)
order has been submitted, one background task asks a cheap model to *"build the strongest case against this
trade, flag what is unaccounted for, and say what should be verified"* and stores the answer so it can be
scored against the trade's real PnL later. Off unless `DEVILS_ADVOCATE_LOG_ONLY=true`.

## Flags
| Env | Default | Meaning |
|---|---|---|
| `DEVILS_ADVOCATE_LOG_ONLY` | `false` | master switch |
| `DEVILS_ADVOCATE_DAILY_CAP` | `50` | max LLM calls per UTC day (`0` = none). Counted from the events table, so a restart cannot reset it |
| `DEVILS_ADVOCATE_TIMEOUT_SECONDS` | `8` | hard per-call timeout (max 30). A timeout is stored as `status=timeout` |
| `DEVILS_ADVOCATE_MODEL` | `auto/fast` | any OmniRoute `auto/*` preset; anything else (e.g. a Sonnet id) is ignored |
| `DEVILS_ADVOCATE_MAX_TOKENS` | `350` | completion cap |
| `DEVILS_ADVOCATE_COST_IN_PER_MTOK` / `_OUT_PER_MTOK` | `0` | USD per 1M tokens, used only for the cost estimate column |

## Guards
* Binance path: only when crypto orders go to the local paper engine (never live Binance).
* cTrader path: only when the account is not a confirmed live-money account (`account_uses_live_host()` false).
* Model route: the repo router's primary (OmniRoute) config, **single attempt, no fallback chain** — the normal
  chain ends in Sonnet/Anthropic and is deliberately not used.
* At most 2 reviews in flight; extra orders are skipped, not queued. No running event loop → skipped.
* Every entry point swallows all exceptions; the order path is identical with the flag off.

## Where it hooks in
* `trading_loop._process_symbol_inner`: after the paper fill + `Trade` commit (entries only, not flattens).
* `SignalCandidateEngine.execute_candidate`: after a successful send (cTrader demo, or the paper crypto session).

## Output
Table `devils_advocate_events` (created by `init_db_schema`; `ensure_table()` is also available):
route, mode, symbol, direction, strategy, entry/SL/TP, quantity, risk_usd (1R), signal_id, order_id, trade_id,
model, latency_ms, estimated tokens + cost, status (`ok|timeout|error|parse_error`), verdict (`take|caution|skip`),
risk_score (0-100), contra_case, error, context (what the model saw).

Report: `GET /devils-advocate/report?days=30` (also under `/api`), or
`from backend.services.devils_advocate import devils_advocate_report`.
Win rate, avg R and profit factor per verdict on **closed** trades, plus `score_corr_r` / `score_corr_win`
(a *negative* `score_corr_r` means a higher risk score really did predict worse trades). Judge nothing before each
verdict has ~30 closed trades. R = pnl / `risk_usd` (nominal sizing risk; cTrader min-lot sizing can make real
risk larger, so R is approximate).

## Rollback
Set `DEVILS_ADVOCATE_LOG_ONLY=false` and recreate the backend. The table can stay.
