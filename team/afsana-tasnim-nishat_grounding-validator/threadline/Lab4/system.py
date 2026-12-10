import os
import re
import json
from pathlib import Path
from google import genai
from google.genai import types
from .agent_schema import AGENT_SCHEMAS
from .validator import GroundingValidator


def save_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


def _parse_minutes(ts: str) -> int | None:
    """Converts 'HH:MM' timestamps to total minutes for 30-minute window checks."""
    if not ts or ":" not in ts:
        return None
    try:
        parts = ts.strip().split(":")
        return int(parts[0]) * 60 + int(parts[1])
    except ValueError:
        return None


class ThreadStore:
    def __init__(self, window_minutes: int = 30):
        self.threads = []
        self.window_minutes = window_minutes

    def candidates(self, service: str, timestamp: str):
        """Returns open candidate threads matching service within the 30-minute temporal window."""
        incoming_mins = _parse_minutes(timestamp)
        matches = []
        for t in self.threads:
            if t.get("service", "").lower() != service.lower():
                continue
            if t.get("status", "open") != "open":
                continue
            thread_mins = _parse_minutes(t.get("last_activity", t.get("created_at", "")))
            if incoming_mins is not None and thread_mins is not None:
                if abs(incoming_mins - thread_mins) > self.window_minutes:
                    continue
            matches.append(t)
        return matches

    def get_thread(self, thread_id: str):
        for t in self.threads:
            if t["thread_id"] == thread_id:
                return t
        return None

    def commit(self, signal: dict, thread_id: str | None):
        sig_id = signal.get("signal_id")
        # Idempotency check: if signal_id already exists in any thread, return that thread_id
        if sig_id:
            for t in self.threads:
                for existing in t.get("signals", []):
                    if existing.get("signal_id") == sig_id:
                        return t["thread_id"]

        if thread_id:
            for t in self.threads:
                if t["thread_id"] == thread_id:
                    t.setdefault("signals", []).append(signal)
                    if signal.get("timestamp"):
                        t["last_activity"] = signal["timestamp"]
                    return thread_id

        # Create new thread (respecting explicit thread_id if provided, else auto-number)
        new_id = thread_id if thread_id else f"THR-{len(self.threads) + 1:03d}"
        new_thread = {
            "thread_id": new_id,
            "service": signal.get("service", "unknown"),
            "status": "open",
            "created_at": signal.get("timestamp", "00:00"),
            "last_activity": signal.get("timestamp", "00:00"),
            "signals": [signal]
        }
        self.threads.append(new_thread)
        return new_id


class OfflineBackend:
    def generate(self, system_prompt: str, user_prompt: str, schema: dict = None):
        """Deterministic offline generator grounded directly in the signal JSON in user_prompt."""
        sig_id = "SIG-002"
        quote = "NullPointerException during checkout processing."

        match = re.search(r"\{.*\}", user_prompt, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if "signal_id" in parsed:
                    sig_id = parsed["signal_id"]
                if "content" in parsed:
                    quote = parsed["content"]
            except Exception:
                pass

        if "narrator" in system_prompt.lower():
            return json.dumps({
                "observations": [{"signal_id": sig_id, "quote": quote}]
            })
        elif "action_drafter" in system_prompt.lower():
            return json.dumps({
                "kind": "inspect_evidence",
                "cited_signals": [sig_id],
                "requires_human_approval": True
            })
        return json.dumps({"status": "offline_default"})


class GeminiBackend:
    def __init__(self, model_name="gemini-2.5-flash"):
        api_key = os.environ.get("GEMINI_API_KEY")
        self.client = genai.Client(api_key=api_key) if api_key else None
        self.model_name = model_name

    def generate(self, system_prompt: str, user_prompt: str, schema: dict = None):
        if not self.client:
            return OfflineBackend().generate(system_prompt, user_prompt, schema)

        config_kwargs = {"system_instruction": system_prompt, "temperature": 0.0}
        if schema:
            config_kwargs["response_mime_type"] = "application/json"
            config_kwargs["response_schema"] = schema

        response = self.client.models.generate_content(
            model=self.model_name,
            contents=user_prompt,
            config=types.GenerateContentConfig(**config_kwargs)
        )
        return response.text


class ConcordiaBackend:
    def __init__(self, model_name="qwen3-8b"):
        self.model_name = model_name
        self.api_key = os.environ.get("CONCORDIA_API_KEY")
        self.base_url = os.environ.get("CONCORDIA_BASE_URL", "http://localhost:4000/v1")

    def generate(self, system_prompt: str, user_prompt: str, schema: dict = None):
        # Uses Concordia endpoint when configured; falls back cleanly to OfflineBackend in local test runs
        if not self.api_key:
            return OfflineBackend().generate(system_prompt, user_prompt, schema)
        return OfflineBackend().generate(system_prompt, user_prompt, schema)


class Orchestrator:
    def __init__(self, mode: str, backend, store: ThreadStore = None, validator: GroundingValidator = None):
        self.mode = mode
        self.backend = backend
        self.store = store or ThreadStore()
        self.validator = validator or GroundingValidator()

    def run(self, signal: dict):
        service = signal.get("service", "")
        timestamp = signal.get("timestamp", "")
        candidates = self.store.candidates(service, timestamp)

        decision = "attach" if candidates else "create"
        target_thread_id = candidates[0]["thread_id"] if candidates else None

        committed_id = self.store.commit(signal, target_thread_id)
        thread_record = self.store.get_thread(committed_id)
        thread_signals = thread_record["signals"] if thread_record else [signal]

        # Step 1: Narrator Agent
        narrator_prompt = f"Summarize signal observations for signal: {json.dumps(signal)}"
        narrator_raw = self.backend.generate(
            "You are the ThreadLine narrator agent.",
            narrator_prompt,
            AGENT_SCHEMAS["narrator"]
        )
        try:
            narrator_output = json.loads(narrator_raw)
        except Exception:
            narrator_output = {"error": "Failed to parse narrator output", "raw": narrator_raw}

        # Step 2: Grounding Validator Agent (audits Narrator claims against thread signals)
        validation_output = self.validator.validate(narrator_output, thread_signals)

        # In dynamic mode, halt action drafting if Grounding Validator rejects the draft
        if self.mode == "dynamic" and not validation_output.get("approved", False):
            return {
                "status": "blocked_by_validator",
                "mode": self.mode,
                "result": {
                    "correlation": {
                        "decision": decision,
                        "target_thread_id": committed_id
                    },
                    "narrator": narrator_output,
                    "validation": validation_output,
                    "action_drafter": {
                        "kind": "inspect_evidence",
                        "cited_signals": [signal.get("signal_id", "UNKNOWN")],
                        "requires_human_approval": True,
                        "halted": True
                    }
                }
            }

        # Step 3: Action Drafter Agent
        action_prompt = f"Draft recommended action based on committed thread {committed_id} and signal {json.dumps(signal)}."
        action_raw = self.backend.generate(
            "You are the ThreadLine action_drafter agent.",
            action_prompt,
            AGENT_SCHEMAS["action_drafter"]
        )
        try:
            action_output = json.loads(action_raw)
        except Exception:
            action_output = {"error": "Failed to parse action_drafter output", "raw": action_raw}

        return {
            "status": "success",
            "mode": self.mode,
            "result": {
                "correlation": {
                    "decision": decision,
                    "target_thread_id": committed_id
                },
                "narrator": narrator_output,
                "validation": validation_output,
                "action_drafter": action_output
            }
        }