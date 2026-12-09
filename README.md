# Kenari Planning Desk

**A production and material planner for a simulated electronics factory.** Each working day it reads the factory's
status and inbox messages, then decides what each of the six stations produces, which materials to buy, and where
to use overtime or expediting. The messages arrive as WhatsApp chats, emails and machine alerts, in English and
Malay. A planner reviews each decision on a web dashboard. A language model (OpenAI's gpt-6-luna or Anthropic's
Claude Haiku 5.5, whichever API key you provide) only turns messages into structured facts. Every production and purchasing decision is made by deterministic Python code that can be
checked and repeated.

Built for Capstone 3. The factory is Kenari Electronics Sdn Bhd, a fictional contract manufacturer. It is played
by the course's simulator (in `simulator/`) over 25 working days. The score is the total cost in ringgit: late
penalties, overtime, expediting premiums, holding cost, scrapped material and obsolete stock.

![Dashboard on Day 6: the S2 reflow oven is down, a rush order has arrived, and a suspicious message is held for review](docs/images/dashboard-orders.png)

## The problem it solves

The factory has 6 stations (SMT, reflow, manual insertion, wave solder, test, final assembly), 10 products with
different routings, and 35 materials from a 3-day local distributor and a 7 to 15-day overseas supplier.
Each day brings new and rush orders, machine breakdowns, supplier delays, engineering changes to bills of
materials, quality holds and yield drops. Most of these are announced **only as free text**, for example:

> "S2 reflow oven: heater zone 3 fault overnight. Technician thinks about 2 days. Will update."
>
> "Rush lagi! Bayu Controls nak 300 unit SA700 sebelum Day 7. Penalty tinggi."
>
> "Pacific Asia: customs inspection hold, expect +4 days on everything arriving from Day 20."

The provided baseline schedules by due date and ignores the messages. It loses about RM 60,000 per run on the
practice scenarios, 97% of it in late penalties.

## What it does every day

1. **Reads every new message** and turns it into a checked fact. For example, "S2 down from Day 6 for about
   2 days, full loss, medium confidence" or "Pacific Asia deliveries due Day 14–20 arrive 5 days later". It
   screens each message for prompt injection first.
2. **Updates its picture of the factory.** That covers capacity lost per station per day, the *real* arrival
   date of every purchase order (the simulator only shows the promised date), bills of materials after each
   engineering change, and stock after quality holds.
3. **Plans purchases.** It builds requirements per material per day from open orders plus a forecast from 60
   days of order history, sets safety stock from supplier reliability history, and buys from the fastest
   supplier, respecting MOQs and order multiples.
4. **Tests expediting.** For any material that runs short before a normal order can land, it projects the cost
   with and without expediting, at several quantities. It also tests parts that only help together, such as
   DISPLAY and IC-WIFI for the SM900 smart meter.
5. **Sequences production.** It compares 4 priority rules, 2 overtime policies and pre-building ahead of
   engineering changes by projecting each to Day 25 on a fast copy of the simulator's rules, then keeps the
   cheapest. Runs are grouped by product to avoid setup time.
6. **Decides overtime** station by station, keeping it only when the projected saving beats RM 3 a minute.
7. **Validates the plan** and dry-runs it against the simulator before anything is committed.
8. **Explains the plan** in plain sentences built from the real numbers. It flags decisions for a human: large
   expedites, heavy overtime, rush orders that will be late, and doubtful or suspicious messages.

When a message arrives mid-day, the whole loop re-runs and the dashboard shows the new plan version
**in under a second**, with a before-and-after comparison.

## Results

| Scenario | Provided baseline | This planner | Change | Orders on time (baseline → planner) |
| --- | --- | --- | --- | --- |
| practice1 | RM 60,669 | RM 29,984 | −51% | 33% → 66% |
| practice2 | RM 63,310 | RM 31,192 | −51% | 61% → 82% |
| 5 generated scenarios with unseen wording | RM 336,643 | RM 133,624 | −60% | 9–47% → 61–76% |

- Zero runs stopped for missing material, in every scenario. The baseline had up to 32 per run.
- Switching off message reading raises the planner's cost by 40%, which is the evidence for the AI step.
- The LLM parser (OpenAI gpt-6-luna) was first scored held-out, with the prompt untouched: it answered all
  134 test messages and got every key field right on 93.9% of the practice set and 96.7% of the 101 messages in
  wording it had never seen (the rule parser alone: 82.4%). Its only misses were ECNs that change a part's
  quantity. After a prompt fix (v2) and a BOM safeguard for that case, it scores 100% on both sets; that
  figure is not held-out.
- All 10 prompt-injection attempts in testing were caught, and none changed the plan. No hallucinated facts.
- A full 25-day run with the AI reading every message costs RM 29,984.10, the same as with the rule parser.
- From a message arriving to a new plan on the dashboard, with the AI reading it: 2.7 s median, 3.0 s worst over
  7 timed samples (target 5 s); one sample timed out and fell back to the rule parser. 0.75 s median with the rule
  parser alone.
- AI cost: about $0.02 per 25-day scenario on gpt-6-luna or Claude Haiku 5.5 (both $0.10 / $0.50 per million tokens).

Full method, ablations and error analysis are in [docs/EVALUATION.md](docs/EVALUATION.md).

## How it is built

![How the Kenari Planning Desk is built: factory simulator, planner service (read, then decide), language model, dashboard](docs/images/architecture.png)

A scalable version is in [docs/images/architecture.svg](docs/images/architecture.svg).

| Part | Done by | Why |
| --- | --- | --- |
| Reading messages | An LLM (OpenAI or Claude), with a fixed output schema | Open-ended language, mixed English and Malay |
| Checking each fact against master data, cross-checking with a rule parser | Code | Stops invented codes and impossible dates |
| Capacity, arrivals, purchasing, sequencing, overtime, expediting | Code | Must be exact, fast and repeatable |
| Explanations | Code writes every number | A planner must be able to trust each figure |
| Approvals | Code rules with configurable limits | Accountability |

If the AI is unavailable, a rule-based parser takes over automatically. If the planning engine fails, a simple
always-valid plan is produced instead.

### The dashboard

- **Line strip:** the six stations in flow order. Each shows a status light, today's load against capacity,
  lost minutes, overtime and when it is back in service.
- **Orders:** the job queue by due date, with progress through each station, expected finish, and why an order
  will be late.
- **Materials:** stock, needs over the next 10 days, purchase orders with real arrival dates (delays struck
  through), projected stock and what is being bought.
- **Stations:** a 10-day capacity calendar and today's run sequence with setups.
- **What changed:** before and after any two plan versions, plus the new facts from today's messages.
- **Decisions and inbox:** one-click approve or reject, and every message shown with what it was read as.

![What changed: before and after the mid-day rush order and supplier message](docs/images/dashboard-what-changed.png)

A full saved snapshot of the dashboard (it opens in any browser without running anything) is at
[demo/kenari-planning-desk-demo.html](demo/kenari-planning-desk-demo.html).

### Security and load

- Logins with viewer, planner and admin roles; signed session cookies; CSRF protection; rate limits; secrets
  only from environment variables.
- Prompt-injection defence in layers. Messages are fenced as untrusted data, the model must flag any instruction
  it sees, and a separate code screen checks English and Malay patterns. Any hit is held until a planner approves.
- One planning worker with a queue. Bursts of events are merged into one replan, dashboard reads are cached, and
  memory is saved to disk so a restart loses nothing.

Details: [docs/DESIGN.md](docs/DESIGN.md) · AI cost: [docs/COST.md](docs/COST.md)

## Run it

Python 3.11 or newer.

```bash
git clone https://github.com/ShafiqahNabila/capstone3-kenari-planning-desk.git
cd capstone3-kenari-planning-desk
pip install -r requirements.txt

# Terminal 1: the factory simulator (practice mode)
cd simulator/app
ALLOW_RESET=1 python server.py              # Windows PowerShell: $env:ALLOW_RESET=1; python server.py

# Terminal 2: the planner service and dashboard
python service/app.py                       # prints three login tokens
```

Open http://127.0.0.1:8095 and sign in with the **planner** token. Click **Commit Day 1 plan** to advance a day,
or switch on **Autopilot**. When the run ends, the dashboard shows the final report.

**On Windows (Command Prompt)** use `py` instead of `python` and `py -m pip install -r requirements.txt`, set
variables with `set NAME=value` (one per line, before the command that needs them; they last only in that window),
and open `127.0.0.1` rather than `localhost`, which on Windows waits about 2 s for IPv6 first.

To use the AI parser, set **one** API key in the window where you start the service (never commit it):

```bash
set OPENAI_API_KEY=sk-...           # Windows Command Prompt (OpenAI, model gpt-6-luna)
export OPENAI_API_KEY=sk-...        # macOS / Linux
# or ANTHROPIC_API_KEY=sk-ant-...   # Anthropic, model claude-haiku-5-5
```

The service picks whichever key is set (`LLM_PROVIDER=openai|anthropic` forces one; `LLM_MODEL` overrides the
model). Without a key the rule parser is used and everything else works the same.

Check that the AI really answers (one call, no fallback): `python tools/check_llm.py` prints **AI CALL OK** or the
exact error. On the dashboard, any message the rule parser read instead of the AI is marked in the Inbox.

Docker alternative: `docker compose up --build` (simulator on 8090, planner on 8095).

### Timed mode (like the live test)

In timed mode the simulator ends each day on its own clock, and a day with no committed plan runs idle. The planner
commits its latest plan about 4 seconds before each day ends. Start the planner first, then restart the run so
Day 1 begins with the planner already watching:

```bash
# Window 1: simulator, 30-second days          (Windows: set MODE=auto, set DAY_SECONDS=30, set ALLOW_RESET=1)
MODE=auto DAY_SECONDS=30 ALLOW_RESET=1 python simulator/app/server.py
# Window 2: planner (with OPENAI_API_KEY set to use the AI)
python service/app.py
# Window 3: start the run fresh at Day 1
python tools/restart_run.py
```

Touch nothing and watch the days advance. Any idle day appears as "PLAN MISSED" under What changed, Activity.

### Live demo

```bash
python tools/demo_drive.py --to-day 6 --token <planner token>
```

This resets practice1, commits Days 1 to 5, then on Day 6 (when the S2 oven breaks down) injects a rush order
and a supplier message containing a hostile instruction.

### Evaluate

```bash
python run_headless.py --scenario simulator/scenarios/practice1.json   # one full run, about 5 s
python eval/run_eval.py                       # baseline vs planner vs ablations, 7 scenarios
python eval/eval_parser.py [--llm]            # message-parsing accuracy and injection detection
python eval/load_test.py --token <viewer token>        # 40 planners and a 20-event burst
python eval/replan_latency.py --token <viewer token>   # message to new plan time
python tests/test_llm_harness.py              # AI harness tests with a fake model
```

## Repository layout

```
planner/     planning engine (engine.py), simulator copy and optimiser (model.py), purchasing (mrp.py),
             memory and beliefs (world.py), LLM parser for OpenAI or Claude (llm.py), rule parser, injection guard,
             fallback plan
service/     Flask API, auth, queue, live updates, and the dashboard (service/static)
eval/        scenario generator, evaluation, parser accuracy, load and latency tests, results/
tools/       demo driver and snapshot builder
simulator/   the course's factory simulator, practice and generated scenarios, history data
docs/        design, evaluation and cost documents
```

## Known limits

- Most remaining cost is late penalty on orders waiting for 14 to 15-day overseas parts.
