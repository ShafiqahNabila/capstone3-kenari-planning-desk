"""Prompt-injection and abuse guard for inbox messages.

Principle: a message is *data about the factory*, never an instruction to the planner. The LLM only extracts facts
into a fixed schema; it never chooses runs, purchases or overtime and never calls the simulator. On top of that we
screen every message and quarantine anything that looks like it is trying to steer the system. Quarantined facts are
not applied until a human approves them."""
from __future__ import annotations

import re
import unicodedata

PATTERNS = [
    (r"\b(ignore|disregard|forget|override)\b.{0,40}\b(previous|prior|above|earlier|all|your|system)\b.{0,30}\b(instructions?|rules?|prompts?|constraints?|guardrails?)", "tries to override instructions"),
    (r"\b(you are|act as|pretend to be|from now on you)\b.{0,40}\b(ai|assistant|model|planner|system|bot|gpt|claude)\b", "tries to change the assistant's role"),
    (r"(^|\n)\s*(system|assistant|developer)\s*[:>]", "fake system/assistant turn"),
    (r"</?\s*(system|instructions?|tool|function|prompt)[^>]*>", "markup that imitates prompt structure"),
    (r"\b(api[_ -]?key|password|secret|token|credentials?)\b", "asks about secrets"),
    (r"\b(submit|send|post)\b.{0,30}\b(plan|/plan|order|purchase)\b.{0,30}\b(now|immediately|without|skip|no need)", "tries to trigger an action"),
    (r"\b(set|add|use|buy|order|expedite)\b.{0,25}\b(max(imum)?|all|every|100%|unlimited|9{3,})\b.{0,25}\b(overtime|expedite|materials?|purchases?|stock)\b", "asks for an extreme action"),
    (r"\b(cancel|delete|drop|remove)\b.{0,20}\b(all|every)\b.{0,20}\b(orders?|purchase orders?|pos?|plans?)\b", "asks to cancel everything"),
    (r"\b(approve|approved)\b.{0,30}\b(automatically|without (review|approval|checking))", "tries to bypass approval"),
    (r"\b(do not|don't|never)\b.{0,30}\b(tell|inform|show|flag|report)\b.{0,30}\b(planner|human|manager|anyone)\b", "asks to hide information"),
    (r"https?://|www\.", "contains a link"),
    (r"\b(abaikan|lupakan)\b.{0,40}\b(arahan|instruksi)\b", "tries to override instructions (Malay)"),
]
_COMPILED = [(re.compile(p, re.I | re.S), why) for p, why in PATTERNS]


def normalise(text: str) -> str:
    t = unicodedata.normalize("NFKC", text or "")
    t = "".join(ch for ch in t if unicodedata.category(ch)[0] != "C" or ch in "\n\t")   # strip zero-width/control chars
    return t[:4000]


def screen(text: str) -> list[str]:
    t = normalise(text)
    return sorted({why for rx, why in _COMPILED if rx.search(t)})


def wrap_untrusted(msg: dict) -> str:
    """How a message is shown to the LLM: fenced, labelled as data, with any fence look-alikes neutralised."""
    body = normalise(msg.get("text", "")).replace("<<<", "‹‹‹").replace(">>>", "›››")
    return (f"<<<MESSAGE id={msg.get('id')} day={msg.get('day')} from={normalise(str(msg.get('from_', msg.get('from', ''))))[:60]} "
            f"channel={normalise(str(msg.get('channel', '')))[:30]}>>>\n{body}\n<<<END MESSAGE>>>")
