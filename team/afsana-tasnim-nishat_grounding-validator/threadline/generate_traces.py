import json
import os
from Lab4.run import SCENARIOS
from Lab4.system import Orchestrator, OfflineBackend

os.makedirs("Lab4/traces", exist_ok=True)

for mode in ["static", "dynamic"]:
    traces = []
    for scenario in SCENARIOS:
        system = Orchestrator(mode=mode, backend=OfflineBackend())
        # Simulate running the scenario signal
        output = system.run(scenario["signal"])
        traces.append({
            "scenario": scenario["name"],
            "prompt": scenario.get("prompt", ""),
            "expected_decision": scenario.get("decision"),
            "result": output,
            "final_store": system.store.threads
        })
    
    output_path = f"Lab4/traces/{mode}.json"
    with open(output_path, "w") as f:
        json.dump(traces, f, indent=2)
    print(f"Generated trace: {output_path}")