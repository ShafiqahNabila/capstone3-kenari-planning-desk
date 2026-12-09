"""Call the AI parser once, with NO rule fallback, and show exactly what happened.

    python tools/check_llm.py

Prints the provider, model, the facts the model returned (written in its own words), or the full error."""
import os
import sys
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from planner.llm import LLMParser, pick_provider  # noqa: E402
from planner.master import Master  # noqa: E402
from planner.simclient import LocalSim  # noqa: E402

if not pick_provider():
    raise SystemExit("No API key in this window. Run: set OPENAI_API_KEY=sk-... and try again.")
M = Master(LocalSim(os.path.join(ROOT, "simulator", "app"), os.path.join(ROOT, "simulator", "scenarios", "practice1.json")).master())
p = LLMParser(M, trace_path=os.path.join(ROOT, "traces", "check_llm.jsonl"))
print(f"provider: {p.provider}   model: {p.model}")
msg = dict(id="CHECK", day=6, text="S2 reflow oven: heater zone 3 fault overnight. Technician thinks about 2 days. Oven is DOWN. Will update.")
try:
    facts, notes = p.parse(msg, 6)
except Exception as ex:
    print("\nAI CALL FAILED:", type(ex).__name__)
    print(str(ex)[:1500])
    if os.getenv("CHECK_LLM_TRACEBACK"):
        traceback.print_exc()
    raise SystemExit(1)
print("\nAI CALL OK. The model returned:")
for f in facts:
    print(" ", f.model_dump(exclude_none=True, exclude={"message_id"}))
print("usage:", {k: v for k, v in p.usage.items() if k != "cache_hits"})
