import sys
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
LAB4_DIR = Path(__file__).resolve().parent
for p in (str(ROOT_DIR), str(LAB4_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

try:
    from Lab4.run import SCENARIOS, run_mode, build_backend
    from Lab4.system import Orchestrator, ConcordiaBackend, ThreadStore
    from Lab4.validator import GroundingValidator
except ModuleNotFoundError:
    from run import SCENARIOS, run_mode, build_backend
    from system import Orchestrator, ConcordiaBackend, ThreadStore
    from validator import GroundingValidator


class ConcordiaBackendTests(unittest.TestCase):
    def test_01_concordia_backend_default_configuration(self):
        backend = ConcordiaBackend()
        self.assertEqual(backend.model_name, "qwen3-8b")
        self.assertIn("localhost:4000", backend.base_url)

    def test_02_build_backend_selects_concordia(self):
        backend = build_backend("concordia")
        self.assertIsInstance(backend, ConcordiaBackend)

    def test_03_concordia_orchestrator_static_mode(self):
        orch = Orchestrator(mode="static", backend=ConcordiaBackend())
        out = orch.run(SCENARIOS[0]["signal"])
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["mode"], "static")
        self.assertTrue(out["result"]["validation"]["approved"])

    def test_04_concordia_orchestrator_dynamic_mode_with_multi_signal_burst(self):
        scenario = SCENARIOS[5]
        store = ThreadStore()
        for seed in scenario["seed"]:
            store.commit(seed, None)

        orch = Orchestrator(mode="dynamic", backend=ConcordiaBackend(), store=store)
        out = orch.run(scenario["signal"])
        self.assertEqual(out["status"], "success")
        self.assertEqual(out["result"]["correlation"]["decision"], "attach")
        self.assertGreaterEqual(len(store.threads[0]["signals"]), 2)

    def test_05_concordia_run_mode_executes_nine_scenarios(self):
        summary = run_mode(mode="dynamic", backend_name="concordia")
        self.assertEqual(summary["backend"], "concordia")
        self.assertEqual(summary["total_scenarios"], 9)
        for run_item in summary["runs"]:
            self.assertEqual(run_item["actual_decision"], run_item["expected_decision"])

    def test_06_concordia_validator_enforces_human_approval_and_grounding(self):
        validator = GroundingValidator()
        sig = SCENARIOS[8]["signal"]
        orch = Orchestrator(mode="dynamic", backend=ConcordiaBackend(), validator=validator)
        out = orch.run(sig)
        self.assertTrue(out["result"]["validation"]["approved"])
        self.assertTrue(out["result"]["action_drafter"]["requires_human_approval"])


if __name__ == "__main__":
    unittest.main()