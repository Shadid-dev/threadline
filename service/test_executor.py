"""Run from the repository root:  python3 -m unittest service.test_executor

A fake GitHub stands in for the real one, so these tests never touch a repository.
"""
import json
import unittest

import httpx

from service.executor import RevertExecutor

HEAD = "178a3a3" + "0" * 33
PARENT = "e85cc17" + "0" * 33


def approved(change="SIG-GH-178a3a3", repo="Shadid-dev/cartnow", kind="mitigate"):
    return {"proposal_id": "APR-014", "status": "approved", "decided_by": "Shadid", "reason": "push 1 minute before the crash",
            "action": {"kind": kind, "rollback": {"change_signal_id": change, "repository": repo,
                                                  "runbook_id": "RB-CHECKOUT-ROLLBACK"}}}


class FakeGitHub:
    def __init__(self, head=HEAD):
        self.head, self.calls = head, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, body = request.url.path, json.loads(request.content or b"{}")
        self.calls.append((request.method, path, body))
        assert request.headers["Authorization"] == "Bearer test-token"
        if path.endswith("/git/ref/heads/main"):
            return httpx.Response(200, json={"object": {"sha": self.head}})
        if path.endswith(f"/git/commits/{HEAD}"):
            return httpx.Response(200, json={"message": "Simplify discount calculation\n\nmore", "parents": [{"sha": PARENT}]})
        if path.endswith(f"/git/commits/{PARENT}"):
            return httpx.Response(200, json={"tree": {"sha": "tree-before"}})
        if path.endswith("/git/commits"):
            return httpx.Response(201, json={"sha": "revert-sha"})
        if path.endswith("/git/refs"):
            return httpx.Response(201, json={"ref": body["ref"]})
        if path.endswith("/pulls"):
            return httpx.Response(201, json={"number": 7, "html_url": "https://github.com/Shadid-dev/cartnow/pull/7"})
        return httpx.Response(404, json={"message": "Not Found"})


def executor(fake):
    return RevertExecutor(token="test-token", transport=httpx.MockTransport(fake))


class RevertExecutorTests(unittest.TestCase):
    def test_approved_rollback_opens_a_revert_pull_request_and_never_merges(self):
        fake = FakeGitHub()
        result = executor(fake).run(approved())
        self.assertEqual(result["status"], "pr_opened")
        self.assertEqual(result["number"], 7)
        commit = next(body for method, path, body in fake.calls if path.endswith("/git/commits") and method == "POST")
        self.assertEqual(commit["tree"], "tree-before")          # the files exactly as before the bad commit
        self.assertEqual(commit["parents"], [HEAD])
        self.assertIn("approved by Shadid", commit["message"])
        self.assertFalse(any("merge" in path for _, path, _ in fake.calls))
        self.assertFalse(any(method in {"PUT", "PATCH", "DELETE"} for method, _, _ in fake.calls))

    def test_refuses_when_main_has_moved_on(self):
        fake = FakeGitHub(head="66ef8e3" + "0" * 33)
        result = executor(fake).run(approved())
        self.assertEqual(result["status"], "refused")
        self.assertIn("moved on", result["reason"])
        self.assertEqual([m for m, _, _ in fake.calls], ["GET"])   # looked, changed nothing

    def test_refuses_other_repositories_and_non_rollbacks(self):
        fake = FakeGitHub()
        self.assertEqual(executor(fake).run(approved(repo="Shadid-dev/threadline"))["status"], "refused")
        self.assertEqual(executor(fake).run(approved(change="SIG-CN-1"))["status"], "refused")
        self.assertEqual(executor(fake).run(approved(kind="investigate"))["status"], "not_applicable")
        self.assertEqual(fake.calls, [])

    def test_without_a_token_nothing_is_opened(self):
        self.assertEqual(RevertExecutor(token="").run(approved())["status"], "skipped")

    def test_github_errors_are_reported_not_raised(self):
        def broken(request):
            return httpx.Response(401, json={"message": "Bad credentials"})
        result = executor(broken).run(approved())
        self.assertEqual(result["status"], "failed")
        self.assertIn("Bad credentials", result["reason"])


if __name__ == "__main__":
    unittest.main()
