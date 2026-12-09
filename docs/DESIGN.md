# Design — Kenari Planning Desk

## 1. Users and what they need

| User | Needs | Gets |
| --- | --- | --- |
| Production planner (main user) | Tomorrow's plan per station, what will be late and why, decisions to make | Dashboard: line strip, Orders, Stations, decision panel, "Why this plan" |
| Purchasing / material planner | What to buy, when it really arrives, shortages | Materials view with real arrival dates (supplier delays applied) and projected stock |
| Supervisor / manager | Approve costly actions, see customer impact | Decision panel (expedite, overtime, rush-order lateness), audit trail |
| Viewer (shift lead, sales) | Read-only status | Same screens, no actions |

## 2. Daily flow

```mermaid
flowchart LR
  A[Simulator: new day or event] -->|SSE + poll| B[Planner service queue<br/>debounce 0.4 s]
  B --> C[Read briefing + inbox]
  C --> D[Screen message<br/>guard.py]
  D --> E[Parse: LLM, OpenAI or Claude<br/>tool schema + validation]
  E -->|fails / no key| F[Rule parser]
  E --> G[Facts store<br/>persists across days]
  F --> G
  G --> H[Beliefs: capacity calendar,<br/>real PO arrivals, ECN BOMs, holds, yield]
  H --> I[MRP: requirements by day,<br/>normal purchases]
  I --> J[Choose sequencing rule<br/>by 25-day rollout]
  J --> K[Expedite test by rollout]
  K --> L[Overtime per station by rollout]
  L --> M[Validate + dry run]
  M --> N[Explain, flag approvals,<br/>diff vs previous version]
  N --> O[Dashboard: plan vN]
  O -->|planner commits or autopilot| P[POST /plan]
```

A new plan version is created for every replan, so the dashboard can always show **before and after**.
Days advance only when a plan is committed (manual clock) or the day timer ends (auto clock, where the service
commits the latest plan shortly before the end so the factory never runs idle).

## 3. Architecture

![How the Kenari Planning Desk is built](images/architecture.png)

* **planner/** is a plain Python library with no web code. It runs the same in the service, in `run_headless.py`
  and in the evaluation.
* **service/app.py** (Flask) owns one engine. A single worker thread does all planning; HTTP requests only enqueue
  work or read snapshots. A watcher follows the simulator's event stream (and polls every 3 s as a backup).
* **Memory**: the simulator shows each message only on the day it arrives, so all messages and facts are stored and
  saved to `service/data/memory.pkl` after every replan; a restart restores them.
* **Dashboard** (service/static) is plain HTML/CSS/JS, no build step, self-hosted fonts, live via server-sent events.

## 4. AI versus code — and why

| Job | Who | Why |
| --- | --- | --- |
| Reading free-text messages (English + Malay, vague, relative dates) | **AI** (gpt-6-luna or Claude Haiku 5.5, structured tool output) | Open-ended language; the held-out test showed a rule parser misses new phrasings (82% field accuracy first time) |
| Checking every parsed fact | Code | Codes must exist, days must be plausible, removed parts must be in the BOM. Invalid output is retried once with the errors, then the rule parser is used |
| Cross-check | Code | Rule parser runs on every message too; disagreement lowers confidence and flags the fact |
| Turning facts into capacity, arrivals, BOMs | Code | Exact arithmetic; uncertainty handled by explicit policy (hedged repair estimates get +0.5 day) |
| Demand forecast | Code | 60 days of history, simple daily rates; transparent |
| Material planning, purchasing, expediting | Code | MOQ, multiples, lead times, ECN dates: must be exact |
| Production sequencing and overtime | Code (rollout optimiser) | Must be fast (< 1 s), repeatable and explainable |
| Explanations | Code builds every sentence and number; optional AI rewording is accepted only if it adds no new numbers | A planner must be able to trust each figure |
| Approvals | Code rules with configurable limits | Accountability |

The model never chooses runs, purchases or overtime, never sees secrets and cannot call the simulator. That keeps
the blast radius of a bad or manipulated model output to "a fact that a planner has to check".

## 5. The optimiser

`model.py` is a deterministic copy of the simulator rules (station order, same-day flow, setups, 115% start cap,
scrap rounding, material by station, ECNs by day, cut-not-reject). On top of it:

* **Dispatch policy**: station by station, orders by a priority rule; runs grouped by product (the product already
  on the station first) to avoid setups; downstream stations process only what the order still needs.
* **Rule choice by rollout**: 4 rules (earliest due, late-first by penalty, least slack, penalty-weighted urgency)
  x future overtime mode x ECN pre-build on/off are each rolled forward to the last day; the lowest projected cost
  (penalties + overtime + obsolete stock) wins.
* **Overtime**: tested per station for today in 60-minute steps; kept only if the projected saving beats RM 3/min.
* **Purchasing (mrp.py)**: requirements by day from a material-unconstrained rollout (exact consumption day and
  station, ECNs included) plus forecast demand; safety stock from supplier history; the local distributor is
  preferred because its 20% markup is not in the score while its 3-day lead is.
* **Expediting**: each material that runs short before a normal order can land is tested at a ladder of
  quantities, alone and as bundles (parts that block the same product, e.g. DISPLAY + IC-WIFI for SM900), under the
  chosen rule. Accepted only if the projected saving exceeds the premium by 15%.
* **Supplier reliability**: overseas POs are planned on their 75th-percentile arrival from history (+2 days).

## 6. Human approval

| Item | Default limit | auto mode | strict mode |
| --- | --- | --- | --- |
| Expedite | premium > RM 1,000 | in plan, flagged | held until approved |
| Overtime | > 240 min in a day | in plan, flagged | in plan, flagged |
| Purchase | > RM 60,000 line value | in plan, flagged | in plan, flagged |
| Rush order going late | penalty >= RM 1,000/day | flagged to agree a date | same |
| Other late orders | grouped in one item | flagged | same |
| Message check | injection suspected or invalid | **held** (fact not used) | held |
| Uncertain fact | no estimate given, inferred part | used with pessimistic default, flagged | same |

Every login, replan, approval and commit is in the audit trail.

## 7. Security

* **Access control**: tokens per user with roles viewer / planner / admin (hashed in memory); signed HttpOnly,
  SameSite=Strict session cookie, 12 h expiry; POSTs require a custom header (CSRF); 40 actions/min per user.
* **Secrets**: API key and session secret only from environment; demo tokens file is mode 600 and git-ignored;
  nothing secret is logged or sent to the model.
* **Prompt injection**: messages are fenced as untrusted data; the prompt forbids following them; the tool schema
  has `contains_instructions`; `guard.py` screens independently (English and Malay patterns, fake system turns,
  markup, links, secrets, extreme actions). Any hit quarantines the message's facts until a planner approves.
  10/10 injection attempts in the generated scenarios were caught; the planner's actions are unchanged by them.
* **Plan validation**: before sending, every plan is checked (day, open orders, station in route, quantities,
  overtime limits, materials/suppliers, size limits) and dry-run against the simulator.
* **Web**: strict Content-Security-Policy (self only), no inline script, all inbox text HTML-escaped, frame denial.

## 8. Load management

* One planning worker + a queue; bursts are **debounced and coalesced** (20 events in 5 s caused 11 replans).
* Dashboards read a **cached snapshot** with ETags; planning never blocks reads (p95 64 ms with 40 planners).
* LLM results are **cached** by prompt version + message, so many planners and replans never re-pay for a message.
* **Timeouts**: model call 8 s with one repair retry; engine 20 s, after which the fallback plan is produced.
* **Graceful fallback**: model down → rule parser; engine error → baseline-style plan; simulator unreachable →
  dashboard shows the last plan and the stream reconnects with backoff.

## 9. AI harness

* Works with OpenAI (gpt-6-luna) or Anthropic (Claude Haiku 5.5): whichever API key is set. Both go through the
  same schema, validation, repair, cache, tracing and fallback; only the call itself differs (`OpenAIAdapter`).
* Prompt in `planner/prompts/parse_v2.md` (v1 kept for comparison; v2 adds the rule for quantity-change ECNs); version = file name + content hash, written to every trace.
* `normalise_fact` fixes a quantity-change ECN with no part removed, so the BOM is never double-counted.
* A failed AI call is never hidden: `tools/check_llm.py` calls the model with no fallback, the evaluation scripts print how many messages the model answered, and the Inbox marks any message read by the rule parser instead.
* Tool call `record_facts` with a JSON schema; pydantic + master-data validation; one repair turn that shows the
  model its validation errors; then rule fallback.
* Guardrails: fencing, injection flag, code screen, cross-check with rules, review queue.
* Tracing: `traces/llm.jsonl` (time, model, prompt version, message id, attempt, latency, tokens, USD, outcome).
* Tests: `tests/test_llm_harness.py`, 10 tests (valid output, repair retry, outage fallback, injection quarantine, OpenAI adapter incl. the reasoning_effort rule, provider choice, quantity-change ECN).

## 10. Planner screens (section 4b)

* **Line strip** (always visible): six stations in flow order, andon light (running / reduced / down), today's load
  against capacity with lost minutes hatched and overtime in gold, back-in-service date, the products planned.
  Why: the first question on any shift is "is the line running and what is it making".
* **Orders**: job queue by due date with filters (late, at risk, rush, in today's plan), a progress track per
  station the product actually uses (done in green, today's plan in gold), expected finish, the reason it is late.
* **Materials**: stock, need over 10 days (orders + expected), open POs with the real arrival (delays struck
  through), a projected-stock sparkline, the first shortage day, what we are buying and why, ECN roles.
* **Stations**: capacity calendar for 10 days (planned, overtime, lost) and today's run sequence with setups.
* **What changed**: before/after KPIs against any earlier version (default: the first plan of the day), orders
  whose finish moved, runs that changed, today's new facts, the options the optimiser compared, activity log.
* **Decision panel**: approvals with one-click approve/reject; **Why this plan**: the explanation;
  **Inbox**: each message with what it was read as, and quarantine notices.
