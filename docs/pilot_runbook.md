# Pilot runbook: `pl us-live` with $10

The pilot runs the plan's live maker on BTC 5m under the $10 guard (`docs/mvp_live_us.md`,
CLAUDE.md second exception). It exists to produce data we can learn from. Every run writes
its whole record to disk as it goes, so a crash, a dropped network or a power cut loses at
most the last fraction of a second of decision rows. Read this page before the first run.

## What lands where

Everything is under `data/live_us/live/` for one run. Each record carries `run` (the run id,
for example `20261207T153000Z-4242`) and `t` (wall clock). Streams are one JSONL file per UTC
day unless noted.

| File | What | Durability |
|---|---|---|
| `manifest_<run>.json` | Start: git commit and dirty flag, Python and package versions, redacted config (no Keychain layout), effective `[live]` params, guard caps, convention, cash, clock offset, and (after the first reconciliation) net positions and open orders. Rewritten atomically | fsynced |
| `summary_<run>.json` | Stop: exit reason (duration, Ctrl-C, kill file, dashboard STOP, capture failed, crash, unknown order state), stats, cash start and end, venue delta, app and ledger P&L, venue checks, open orders left after shutdown, run KPIs, capture health (records, failed, dropped) | fsynced, written on every exit path |
| `events_<day>.jsonl` | The app's event log: `placed` (send and ack times, venue timestamp fields, queue ahead), `rejected` and `postonly_reject` (full body), `canceled`, `cancel_error`, `fill` (fid, time source, cancel race), `markout` (1, 5, 30, 60 s), `kill_switch` (tripped, latched, cleared, with the inputs in `reason`), `breaker`, `window`, `window_result`, `venue_check`, `position_mismatch`, `ledger_*`, `clock`, `ws` and `private_ws` (connections), `start_state`, `stop`, `crash` (with traceback) | flushed; fsynced for orders, fills, kill switches |
| `raw/venue_<day>.jsonl` | Every REST call: method, path, query, the sanitized request body, the full response body (every error body included), HTTP status, send time, latency, lane (cancel or default), attempt, transport error | flushed; fsynced for every non-GET request |
| `raw/private_<day>.jsonl` | Every private WebSocket frame (orders, positions, balances), raw text as received. Passive: it drives no decision | flushed; fsynced |
| `decisions_<day>.jsonl` | Each change of decision, and at least once a second: window, K, our K, index, Coinbase spot, p_fair, p_model, sigma, s_e, reservation, h, q, wants, own resting quotes, venue top and its age, reason, halts, blackouts, throttle, headroom, loss used, clock | flushed |
| `fills_<day>.jsonl` | One `fill` row per fill (book at fill time, p_fair, queue at quote and at fill, time to fill, spot moves 1 and 5 s, venue imbalance, flow, time to close, spot to K, distance from 50c, cancel race) and `mark` rows (1, 5, 30, 60 s, settle), joined by `id` = fid | fsynced |
| `shadow_<day>.jsonl` | Hypothetical quotes: ladder offsets 1, 2, 3 ticks from p_fair and from the reservation price, at sizes 1, ours and 2x; each `shadow_fill` carries the reason that blocked the real quote when it was placed (`blocked`), with features; marks join by `id` = sid | flushed |
| `competition_<day>.jsonl` | `penny` events: someone improved on our price (ms after we placed) | flushed |
| `model_<day>.jsonl` | 1 Hz series per window: p_fair, p_model, venue mid, index, Coinbase spot, K | flushed |
| `hot_<day>.jsonl` | Per order: book to decision, book age at send, decision to send, sent to ack. Per minute: event-loop lag and WebSocket transact-to-receipt lag | flushed |
| `kpi_<day>.jsonl` | `rolling` rows (every minute, at each window roll and settlement): run KPIs, rate-limit state, market and private socket state. `window` rows at settlement: K error, p_fair open, mid and close, contracts bought and sold, fills (maker and taker), spread captured, markouts, gross, fee, rebate, net, quote seconds, paused seconds by reason, kill trips, worst-case loss used against the cap, regime | fsynced for `window` |
| `live/ledger` (`data/live_us/ledger/live_us.jsonl`) | The ledger (unchanged): fills with exact fee and rebate, settlements, balance snapshots | fsynced per row |

Market-data frames (book and trade frames) are not kept by the app. For the tape, run
`pl us-record` alongside (below).

Not in the files: credentials, request headers and signatures. Every record is scrubbed
against the access key ID and each request signature before it is written.

## Pre-flight (the day before, and again on the morning)

1. **Code version.** Commit the working tree before the run, so the manifest's commit hash
   identifies the code. The manifest records `git_dirty`; a dirty tree is allowed but
   the report says so.
2. **Venue docs and notices.** `uv run pl check-docs`. `pl us-live` runs the same check at
   start and refuses while a page differs; approve a reviewed change with
   `pl check-docs --approve`.
3. **Account.** `uv run pl us-check`. Deposit $15 to $20 (the cap is $10; fees and rounding
   must not block an order). Confirm `buyingPower` covers the run.
4. **Probes (once per key, not per run).** `uv run pl us-probe --live` settles the short
   convention and the good-till-date expiry on the wire. A run repeats both checks at its
   first open window, so this is for an early warning, not a requirement.
5. **Clock.** System Settings, Date & Time: "Set automatically" on. The app checks NTP
   every minute and halts above 5 ms (kill switch 12). The manifest records the offset at
   start.
6. **Config values to check in `config/live_us.toml` (edit by hand; the run never edits them):**
   - `[live] balance_reserves_resting`: keep `false` until the report answers it. False is
     the conservative guard.
   - `[us] short_price_convention`: `"unverified"` makes the run check it on the wire at its
     first open window, then use the answer for that run.
   - `[live] macro_events`: enter the 8:30 ET releases (CPI, NFP) and the 2:00 PM ET FOMC
     decisions as ISO datetimes (naive means New York time). Empty means no macro blackout.
   - `[live] postonly_reject_re`: the regex that classifies a post-only cross. It is
     unverified; the first run's `pilot_report` shows the venue's text and whether the
     regex matches it. Change it only after reading that text.
   - `[live] gtd_s` (10 s) and `gtd_refresh_s` (3 s): the dead-man quote life.
   - `[guard]`: `max_loss_usd = 10`, `kill_file`.
7. **Recorder, in parallel.** A second terminal:
   `caffeinate -i uv run pl us-record --duration 7200`. It records every BTC, ETH, SOL and XRP
   print and the live books into `data/us/`, which post-run analysis needs (E2, and checks
   of the shadow fills against the full tape). It opens a second keyed markets socket; the
   app's books and the recorder's are independent. The venue's limit on concurrent sockets is
   not documented; if the run logs repeated `ws` disconnects after the recorder starts, stop
   the recorder first and note it.
8. **Coinbase signals, optional.** `uv run pl record-signals --duration 7200` records
   BIP-20DEC30-CDE (perp) and Coinbase spot trades. The report's features join perp basis and
   E7 signals to fills by time (no perp feed runs inside the app).
9. **Kill file clear.** `data/live_us/KILL` must not exist.
10. **Sleep.** Run under `caffeinate -i`. A Mac that sleeps drops every socket. The app's
    streams reconnect on their own, and the `ws` and `private_ws` events record each
    disconnect and reconnect; a quote left resting expires by its good-till time.

## The command

```sh
caffeinate -i uv run pl us-live --live --duration 3600 --ui-port 8765
```

- Without `--live` it prints the warning and exits.
- `--duration` in seconds; omit it to run until stopped.
- The first line of output is the run id. The dashboard is at http://127.0.0.1:8765/ (the
  per-run token is in the page).
- Start with a short run (`--duration 900`) and read the report before a long one.

## What to watch on the dashboard

- **Kill switches** (state, reason with its numbers). Any `tripped` or `latched` means quoting
  is halted; `k9_reconciliation` and `k11_balance` need a manual reset and stop the run's
  quoting until then.
- **Ack ratio and median** (kill switch 7). Above 3x baseline widens quotes, above 5x cancels.
- **Rate headroom** (kill switch 8). It should stay high; a 429 reads zero for a moment.
- **Clock offset** (kill switch 12). Must stay under 5 ms.
- **Ledger status and cash diff.** `ok` or `pending` is normal; `mismatch` deserves a look.
- **Capture failed**, in the header or `capture` in the snapshot. The run stops on it.
- **Position and loss used** against the $10 cap, and the current window's worst case.

Expected: `ack_median_ms` in tens to low hundreds of ms; quotes posted, then refreshed
every few seconds (`gtd_refresh_s`); no `rejected` storms (the breaker trips at 5% genuine
errors per minute); fills rare on a $10 pilot.

## How to stop

1. **Ctrl-C** (preferred). The app cancels every order in the window, checks for open
   orders, flushes the record and writes the summary. The exit reason is
   `interrupted (Ctrl-C)`.
2. **Dashboard STOP**: the same path, exit reason `stop requested (dashboard)`.
3. **Kill file**: `touch data/live_us/KILL`. The next loop cancels and stops. Remove the file
   to start a later run.
4. **Dashboard CANCEL ALL or PAUSE** keep the process running; use them to act without stopping.

If the run ends without a summary (the process was killed, or the summary write failed),
open the Polymarket US app and cancel every resting order, then check the last
`venue` rows in `raw/venue_<day>.jsonl`. Stop the run with the kill file before anything else.

## After the run

1. **Report.** `uv run python scripts/pilot_report.py --run <run-id> --json reports/pilot_<run-id>.json`
   Read it top to bottom. Each gate prints its value, its sample size and a status: `pass` or
   `fail` only when the sample is large enough, `insufficient-n` below it, `manual` where a
   human check is needed (kill-switch drills, E10, the paper comparison).
2. **Ledger.** The day's CSV: `uv run python -c "from ledger.store import Ledger; Ledger('data/live_us/ledger').daily_csv('YYYY-MM-DD', 'reports/ledger_YYYY-MM-DD.csv')"`.
   Compare its net with the report's three-way P&L (app, ledger, venue balance).
3. **Venue reconciliation.** Check the Polymarket US account statement against the ledger.
   Any gap goes in the notes.
4. **VERIFY answers.** The report's VERIFY section answers what the wire can settle: the
   post-only reject text and whether the regex matches it, the fee and rebate field names,
   whether `currentBalance` holds back resting bids, good-till-date expiry, the short
   convention, and the sign of `netPositionDecimal` for a short. Record each answer in
   `docs/mvp_live_us.md` (the VERIFY list) and set the config values it settles.
5. **What to send back for review** (a folder, not a chat paste):
   - `summary_<run>.json`, `manifest_<run>.json`
   - the report text and its JSON
   - `events_<day>.jsonl` for the run (filter on `run`)
   - `raw/venue_<day>.jsonl` and `raw/private_<day>.jsonl`, only the rows of the run, if any
     reject, unknown state, kill switch or mismatch needs reading
   - the ledger CSV
   - Before sending: `grep -rl "$(security find-generic-password -a pair-ladder -s pair-ladder.pm-us.prod.key-id -w)" reports/` must find nothing.
     The key ID should not appear in any file; the check is cheap insurance.

## Known gaps (read before drawing conclusions)

- **Sample size.** $10 is a few windows a day at most. Intervals are wide. The gates that
  need 3,000 windows (Phase 5) will read `insufficient-n` for any pilot; that is correct.
- **Paper comparison.** The report leaves the paper-versus-live fill comparison to a paper run
  on the same windows (`pl us-paper`). It prints `manual` for it.
- **Queue position** is the displayed size ahead at our price when we quoted and when the
  fill was booked. It is not a queue model. The shadow ladder uses the back-of-queue
  simulation (the same rule as `census/queue_sim.py`).
- **Fill times** come from the private socket (the first frame whose `cumQuantity` reaches
  the booked total) when that field parses; otherwise they are the midpoint of the reconcile
  interval, marked `estimated` in the fill row. Markouts at 1 s depend on this.
- **E7 toxicity values** from the Coinbase trade tape are not computed in the app; the
  features carry venue flow over 1 and 5 s from the Polymarket prints. Join `record-signals`
  for the rest.
- **Cancel races** are counted when a cancel failed (the order filled or was gone) and the
  fill was booked afterwards. A fill that landed while a successful cancel was in flight is
  not separately identified.
