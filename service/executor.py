"""The one action ThreadLine may carry out after a person approves it: open a revert pull request.

What it can never do: merge, push to main, delete anything, or touch another repository.
A person still reviews and merges the pull request on GitHub, so a rollback always needs two
human decisions: Approve in ThreadLine, then Merge on GitHub.

It uses GitHub's REST API with a fine-grained token (CARTNOW_GITHUB_TOKEN) that only has
Contents and Pull requests permissions on the cartnow repository.
"""
from __future__ import annotations

import os
import re

import httpx

API = "https://api.github.com"
ALLOWED_REPOSITORIES = {"Shadid-dev/cartnow"}       # R1 for the executor: nothing else, ever
CHANGE_ID = re.compile(r"^SIG-GH-([0-9a-f]{7})$")


class GitHubError(Exception):
    pass


class RevertExecutor:
    def __init__(self, token: str | None = None, transport: httpx.BaseTransport | None = None):
        self.token = os.getenv("CARTNOW_GITHUB_TOKEN", "") if token is None else token
        self.transport = transport          # tests pass a fake GitHub; None means the real one

    def run(self, proposal: dict) -> dict:
        """Carry out an approved rollback. Returns what happened, for the audit log (H3)."""
        action = proposal.get("action", {})
        rollback = action.get("rollback")
        if action.get("kind") != "mitigate" or not rollback:
            return {"status": "not_applicable"}
        if proposal.get("status") != "approved":
            return {"status": "refused", "reason": "only an approved proposal can be carried out"}
        match = CHANGE_ID.match(rollback.get("change_signal_id", ""))
        repo = rollback.get("repository")
        if not match or repo not in ALLOWED_REPOSITORIES:
            return {"status": "refused", "reason": "not an allowed rollback target"}
        if not self.token:
            return {"status": "skipped", "reason": "no GitHub token configured, so nothing was opened"}
        try:
            return self._open_revert_pr(repo, match.group(1), proposal)
        except (GitHubError, httpx.HTTPError) as exc:
            return {"status": "failed", "reason": str(exc)}

    def _open_revert_pr(self, repo: str, short: str, proposal: dict) -> dict:
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json",
                   "X-GitHub-Api-Version": "2022-11-28"}
        with httpx.Client(base_url=API, headers=headers, timeout=10, transport=self.transport) as gh:
            def call(method, path, body=None):
                response = gh.request(method, path, json=body)
                if response.status_code >= 300:
                    try:
                        message = response.json().get("message", "")
                    except ValueError:
                        message = response.text[:200]
                    raise GitHubError(f"GitHub answered {response.status_code} for {method} {path}: {message}")
                return response.json()

            head = call("GET", f"/repos/{repo}/git/ref/heads/main")["object"]["sha"]
            if not head.startswith(short):
                # target_verified: undoing an older commit could also undo later work, so a person does it.
                return {"status": "refused",
                        "reason": f"main has moved on since {short} (it is now at {head[:7]}); revert by hand"}
            bad = call("GET", f"/repos/{repo}/git/commits/{head}")
            parent = call("GET", f"/repos/{repo}/git/commits/{bad['parents'][0]['sha']}")
            title = bad["message"].splitlines()[0]
            note = (f"Opened by ThreadLine after {proposal['proposal_id']} was approved by "
                    f"{proposal['decided_by']}: {proposal['reason']}")
            # A revert of the newest commit is a new commit whose files are exactly the parent's files.
            commit = call("POST", f"/repos/{repo}/git/commits",
                          {"message": f"Revert {short}: {title}\n\n{note}", "tree": parent["tree"]["sha"], "parents": [head]})
            branch = f"threadline/revert-{short}"
            call("POST", f"/repos/{repo}/git/refs", {"ref": f"refs/heads/{branch}", "sha": commit["sha"]})
            pr = call("POST", f"/repos/{repo}/pulls",
                      {"title": f"Revert {short}: {title}", "head": branch, "base": "main",
                       "body": f"{note}\n\nThreadLine never merges. Review this pull request and merge it yourself."})
            return {"status": "pr_opened", "url": pr["html_url"], "number": pr["number"], "branch": branch}
