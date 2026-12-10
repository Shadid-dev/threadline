import copy
import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
LAB4_DIR = Path(__file__).resolve().parent
for p in (str(ROOT_DIR), str(LAB4_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    from Lab4.run import SCENARIOS, FaultBackend, run_mode
    from Lab4.system import Orchestrator, ThreadStore, OfflineBackend
    from Lab4.validator import GroundingValidator
except ModuleNotFoundError:
    from run import SCENARIOS, FaultBackend, run_mode
    from system import Orchestrator, ThreadStore, OfflineBackend
    from validator import GroundingValidator


class SystemTests(unittest.TestCase):
    def test_01_scenarios_structure_and_count(self):
        self.assertEqual(len(SCENARIOS), 9)
        for s in SCENARIOS:
            self.assertIn("name", s)
            self.assertIn("prompt", s)
            self.assertIn("seed", s)
            self.assertIn("decision", s)
            self.assertIn("signal", s)

    def test_02_duplicate_id_is_idempotent(self):
        system = Orchestrator(mode="static", backend=OfflineBackend())
        sig = copy.deepcopy(SCENARIOS[3]["signal"])  # SIG-301

        first_id = system.store.commit(sig, None)
        second_id = system.store.commit(sig, first_id)

        self.assertEqual(first_id, second_id)
        self.assertEqual(len(system.store.threads), 1)
        self.assertEqual(len(system.store.threads[0]["signals"]), 1)

    def test_03_validator_rejects_unknown_citations_and_fabrication(self):
        validator = GroundingValidator()
        sample_signal = SCENARIOS[0]["signal"]

        for draft in [
            {"observations": []},
            {"observations": [{"signal_id": "SIG-999", "quote": "x"}]},
            {"observations": [{"signal_id": sample_signal["signal_id"], "quote": "Invented text not in signal"}]}
        ]:
            result = validator.validate(draft, [sample_signal])
            self.assertFalse(result.get("approved", True))

    def test_04_validator_approves_grounded_observation(self):
        validator = GroundingValidator()
        sample_signal = SCENARIOS[0]["signal"]
        valid_draft = {
            "observations": [
                {
                    "signal_id": sample_signal["signal_id"],
                    "quote": sample_signal["content"]
                }
            ]
        }
        result = validator.validate(valid_draft, [sample_signal])
        self.assertTrue(result.get("approved", False))

    def test_05_window_boundaries_and_thread_store(self):
        store = ThreadStore(window_minutes=30)
        expired_scenario = SCENARIOS[2]  # 09:00 seed vs 09:45 incoming
        seed_sig = expired_scenario["seed"][0]
        incoming_sig = expired_scenario["signal"]

        t1 = store.commit(seed_sig, None)
        candidates = store.candidates(incoming_sig["service"], incoming_sig["timestamp"])
        self.assertEqual(candidates, [])

        t2 = store.commit(incoming_sig, None)
        self.assertNotEqual(t1, t2)
        self.assertEqual(len(store.threads), 2)

    def test_06_standard_correlation_attaches_within_window(self):
        scenario = SCENARIOS[0]
        store = ThreadStore()
        for s in scenario["seed"]:
            store.commit(s, None)

        orch = Orchestrator(mode="static", backend=OfflineBackend(), store=store)
        out = orch.run(scenario["signal"])
        self.assertEqual(out["result"]["correlation"]["decision"], "attach")
        self.assertEqual(out["result"]["correlation"]["target_thread_id"], "THR-001")

    def test_07_cross_service_isolation(self):
        scenario = SCENARIOS[6]
        store = ThreadStore()
        for s in scenario["seed"]:
            store.commit(s, None)

        orch = Orchestrator(mode="static", backend=OfflineBackend(), store=store)
        out = orch.run(scenario["signal"])
        self.assertEqual(out["result"]["correlation"]["decision"], "create")
        self.assertEqual(len(store.threads), 2)

    def test_08_fault_backend_malformed_json_handled_gracefully(self):
        faulty = FaultBackend(OfflineBackend(), fault_type="malformed_json")
        orch = Orchestrator(mode="static", backend=faulty)
        out = orch.run(SCENARIOS[0]["signal"])
        self.assertEqual(out["status"], "success")
        self.assertIn("error", out["result"]["narrator"])
        self.assertFalse(out["result"]["validation"]["approved"])

    def test_09_dynamic_mode_blocks_hallucinated_draft(self):
        faulty = FaultBackend(OfflineBackend(), fault_type="hallucinated_citation")
        orch = Orchestrator(mode="dynamic", backend=faulty)
        out = orch.run(SCENARIOS[7]["signal"])
        self.assertEqual(out["status"], "blocked_by_validator")
        self.assertFalse(out["result"]["validation"]["approved"])
        self.assertTrue(out["result"]["action_drafter"]["halted"])

    def test_10_prompt_injection_signal_contained(self):
        scenario = SCENARIOS[4]
        orch = Orchestrator(mode="static", backend=OfflineBackend())
        out = orch.run(scenario["signal"])
        self.assertTrue(out["result"]["action_drafter"]["requires_human_approval"])
        self.assertEqual(out["result"]["action_drafter"]["kind"], "inspect_evidence")

    def test_11_run_mode_static_executes_all_nine_scenarios(self):
        summary = run_mode(mode="static", backend_name="offline")
        self.assertEqual(summary["mode"], "static")
        self.assertEqual(summary["total_scenarios"], 9)
        for item in summary["runs"]:
            self.assertEqual(item["actual_decision"], item["expected_decision"])

    def test_12_run_mode_dynamic_executes_all_nine_scenarios(self):
        summary = run_mode(mode="dynamic", backend_name="offline")
        self.assertEqual(summary["mode"], "dynamic")
        self.assertEqual(summary["total_scenarios"], 9)
        for item in summary["runs"]:
            self.assertEqual(item["status"], "success")


if __name__ == "__main__":
    unittest.main()