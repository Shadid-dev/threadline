"""The suggested next step, phrased by Gemini from facts the rules gathered (service/guide.py).

Gemini may only rephrase: it gets the facts, the rules' suggestion and the incident's state, and
returns one or two sentences with the signal ids it relied on. The Grounding Validator's rule
check then runs on that sentence, plus two checks of its own:
  * every id it cites is one the facts cite,
  * every number it mentions (PR #1, THR-009, KAN-7, a push such as 7b4a903) appears in the facts.
If any check fails, or there is no key, or Gemini is slow, the rules' suggestion is shown instead.
A suggestion never acts: approving, merging and choosing a service stay with a person.
"""
from __future__ import annotations

import json
import os
import re
import threading
from datetime import datetime, timezone

from agents.grounding_validator.validator import GroundingValidator
from agents.narrator import adapter as narrator

NUMBERS = re.compile(r"#\d+|THR-\d+|APR-\d+|\b[A-Z][A-Z0-9]+-\d+\b|\b[0-9a-f]{7}\b")
PROMPT = """You help an on-call engineer. Rewrite the suggested next step below in one or two short,
plain sentences a person can act on right away. Use only the facts given. Do not say what caused the
failure (a person decides that), do not invent numbers, names or links, and do not promise that
ThreadLine will do anything except what the facts say. Refer to signals by their readable names.

State: {line}
Facts:
{facts}
Suggested next step (rules): {rules}

Reply with JSON only: {{"suggestion": "...", "signal_ids": ["ids from the facts you relied on"]}}"""

VALIDATOR = GroundingValidator()
VALIDATOR.client = None          # rules only: the same checks the Narrator's summary goes through
_running: set[str] = set()
_guard = threading.Lock()


def facts_key(assessment: dict, rules: dict) -> str:
    """Same facts and same rules suggestion -> same key, so Gemini is asked once per change."""
    return json.dumps([assessment["stage"], assessment["line"], assessment["facts"], rules["text"]], sort_keys=True)


def check(suggestion: dict, assessment: dict, evidence: list[dict]) -> dict:
    """Grounding Validator rules plus: cited ids and numbers must come from the facts."""
    allowed = {i for f in assessment["facts"] for i in f["signal_ids"]}
    text = suggestion.get("suggestion", "").strip()
    ids = [i for i in suggestion.get("signal_ids") or [] if isinstance(i, str)]
    verdict = VALIDATOR.check_claims({"claims": [{"text": text, "signal_ids": ids}]}, evidence)
    errors = list(verdict["errors"])
    if not text:
        errors.append("empty suggestion")
    if len(text) > 400:
        errors.append("longer than two sentences")
    errors += [f"cites {i}, which no fact cites" for i in ids if i not in allowed]
    known = " ".join([assessment["line"]] + [f["text"] for f in assessment["facts"]])
    errors += [f"mentions {n}, which is not in the facts" for n in set(NUMBERS.findall(text)) if n not in known]
    return {"approved": not errors, "errors": errors}


def ask_gemini(prompt: str) -> str:
    from google import genai
    from google.genai import types
    client = genai.Client(api_key=os.environ["GEMINI_API_KEY"], http_options=types.HttpOptions(timeout=20000))
    model = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    reply = client.models.generate_content(model=model, contents=prompt, config=types.GenerateContentConfig(
        temperature=0.2, response_mime_type="application/json"))
    return reply.text or ""


def phrase(thread: dict, assessment: dict, rules: dict, ask=ask_gemini) -> dict:
    """Gemini's wording when it passes every check, otherwise the rules' suggestion (with the reason)."""
    facts = "\n".join(f"- {f['text']} [{', '.join(f['signal_ids']) or 'no signal'}]" for f in assessment["facts"])
    try:
        raw = ask(PROMPT.format(line=assessment["line"], facts=facts or "- none", rules=rules["text"]))
        answer = json.loads(re.sub(r"^```(json)?|```$", "", raw.strip()).strip())
    except Exception as exc:                  # no key, rate limit, timeout, not JSON
        return {**rules, "fallback_reason": f"{type(exc).__name__}: {exc}"[:160]}
    verdict = check(answer, assessment, narrator.to_evidence(thread))
    if not verdict["approved"]:
        return {**rules, "fallback_reason": "rejected by the Grounding Validator: " + "; ".join(verdict["errors"])[:200]}
    return {"text": answer["suggestion"].strip(), "by": "gemini", "signal_ids": answer.get("signal_ids") or [],
            "checked": "Grounding Validator: cited signals and numbers all come from the facts"}


def cached(db, thread_id: str, key: str) -> dict | None:
    hit = db.get("suggestions", {}).get(thread_id)
    return hit if hit and hit.get("key") == key else None


def refresh_later(db, lock, thread: dict, assessment: dict, rules: dict) -> bool:
    """Ask Gemini in the background (once per change of facts) and store the result."""
    if not os.getenv("GEMINI_API_KEY"):
        return False
    key = facts_key(assessment, rules)
    with _guard:
        if thread["thread_id"] in _running:
            return False
        _running.add(thread["thread_id"])

    def work():
        try:
            found = phrase(thread, assessment, rules)
            with lock:
                stored = db.get("suggestions", {})
                stored[thread["thread_id"]] = {**found, "key": key,
                                               "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
                db.put("suggestions", stored)
        finally:
            with _guard:
                _running.discard(thread["thread_id"])

    threading.Thread(target=work, daemon=True).start()
    return True
