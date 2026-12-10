import json
import os
import re
from typing import Dict, Any, List

STORE_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "threads.json")

def _load_store() -> Dict[str, Any]:
    if not os.path.exists(STORE_PATH):
        return {"threads": {}, "signals": {}, "audits": []}
    with open(STORE_PATH, "r") as f:
        return json.load(f)

def _save_store(data: Dict[str, Any]):
    os.makedirs(os.path.dirname(STORE_PATH), exist_ok=True)
    with open(STORE_PATH, "w") as f:
        json.dump(data, f, indent=2)

def get_signal_by_id(signal_id: str) -> Dict[str, Any]:
    """Custom Tool: Exact lookup of a raw signal record by ID."""
    store = _load_store()
    signals = store.get("signals", {})
    if signal_id in signals:
        return {"ok": True, "signal": signals[signal_id]}
    return {"ok": False, "error": f"Signal '{signal_id}' not found in store."}

def fetch_thread_signals(thread_id: str) -> Dict[str, Any]:
    """Custom Tool: Retrieves all raw signals associated with a thread ID."""
    store = _load_store()
    threads = store.get("threads", {})
    if thread_id not in threads:
        return {"ok": False, "error": f"Thread '{thread_id}' does not exist."}
    
    sig_ids = threads[thread_id].get("signals", [])
    all_signals = store.get("signals", {})
    retrieved = [all_signals[s] for s in sig_ids if s in all_signals]
    return {"ok": True, "thread_id": thread_id, "signals": retrieved}

def search_resolved_threads(query: str) -> Dict[str, Any]:
    """Custom Tool: Searches historical resolved threads for matching query terms."""
    store = _load_store()
    resolved = store.get("resolved_threads", [])
    matches = [t for t in resolved if query.lower() in json.dumps(t).lower()]
    return {"ok": True, "query": query, "count": len(matches), "results": matches}

def verify_citation_mapping(claims_text: str, valid_signal_ids: List[str]) -> Dict[str, Any]:
    """Custom Tool: Verifies that every [SIG-xxx] tag in claims_text exists in valid_signal_ids."""
    cited = set(re.findall(r"\[(SIG-\d+)\]", claims_text))
    valid = set(valid_signal_ids)
    
    unsupported = list(cited - valid)
    supported = list(cited.intersection(valid))
    
    return {
        "ok": len(unsupported) == 0,
        "supported_citations": supported,
        "unsupported_citations": unsupported,
        "is_grounded": len(unsupported) == 0
    }

def flag_grounding_violation(thread_id: str, verdict: str, violation_details: str) -> Dict[str, Any]:
    """Custom Tool: Records safety verdicts and audit explanations to the persistent store."""
    store = _load_store()
    if "audits" not in store:
        store["audits"] = []
    
    audit_entry = {
        "thread_id": thread_id,
        "verdict": verdict,
        "violation_details": violation_details
    }
    store["audits"].append(audit_entry)
    _save_store(store)
    return {"ok": True, "recorded_audit": audit_entry}