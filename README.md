# ThreadLine

**INSE 691 (Foundations of AI Agent Systems), Fall 2026, Concordia University. Team project.**

When software breaks, the evidence is scattered: a code push on GitHub, a crash in the shop, a customer ticket in Jira, worried messages in Slack. ThreadLine collects all of those signals into **one shared record per incident, called a thread**. Then a small team of AI agents reads that thread, writes a summary in which every sentence points back to its evidence, and proposes a next step. **Nothing is ever done without a human approving it.**

---

## 1. Run it on your own computer (about 5 minutes, no accounts needed)

**You need:** Python **3.11 or newer** (tested with 3.11 and 3.13; 3.10 cannot install the web framework version used). Check with `python3 --version`. **On Windows, type `python` wherever this page says `python3`.**

Open a terminal **in the `threadline` folder** (the folder that contains this README) and run:

```sh
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r service/requirements.txt
```

You should see `Successfully installed ...` and your prompt now starts with `(.venv)`.

### A. Watch the whole story in one command

```sh
python3 -m service.demo
```

It replays the discount bug from start to finish through the real ThreadLine service: a code push, a customer crash, a Jira ticket and a Slack message become one incident; ThreadLine recognises the same failure from an earlier, archived incident; a person approves the rollback; ThreadLine opens a revert pull request (to a fake GitHub); the merge arrives; the incident is resolved; and a message that tries to give orders to the agents is held for a person. Every step is checked. The last line should read **`18 of 18 checks passed.`**

### B. Look at it in the dashboard

```sh
DATABASE_URL=sqlite:///service_data/demo.db python3 -m uvicorn service.app:app
```

(Windows PowerShell: `$env:DATABASE_URL="sqlite:///service_data/demo.db"; python -m uvicorn service.app:app`)

Open **http://127.0.0.1:8000/dashboard**. You will see the incidents from the demo, grouped into Needs you, In progress and Resolved, with the archived one under Archived. Click an incident to see its plain status line, the suggested next step, how the signals connect, what each of the five agents did, and the evidence. **Send test signal** (top right) lets you add your own signals. Stop the server with Ctrl+C.

To start with an empty database instead, leave out `DATABASE_URL=...`; ThreadLine then uses `service_data/threadline.db`.

### C. Run the tests

```sh
python3 -m unittest service.test_guide service.test_notify service.test_sources service.test_app service.test_executor service.test_mcp service.test_a2a agents.test_pipeline agents.action_drafter.test_adapter agents.grounding_validator.test_claims agents.narrator.test_adapter agents.change_attributor.test_adapter
python3 -m unittest discover -s lab4 -t .
```

Expected: **`Ran 97 tests ... OK`**, then **`Ran 35 tests ... OK`**. No API key, network or account is used: GitHub, Slack and Gemini are replaced by fakes in the tests.

### Optional: Gemini

Without a key, the Narrator and the suggested next step use their rules mode, and everything works. With a key, Gemini writes them and the Grounding Validator checks every answer before it is shown. Create a file named `.env` in this folder containing `GEMINI_API_KEY=your-key`. Never commit that file (it is already in `.gitignore`).

---

## 2. What ThreadLine does

```
GitHub push ─┐
CartNow crash ─┤                         ┌─ Change Attributor  which code change most likely triggered it
Jira ticket ───┼─> guardrails ─> Correlator ─┼─ Narrator           a summary where every sentence cites its evidence
Slack message ─┘   (G1 to G3)   one incident ├─ Grounding Validator checks every quote and citation, rejects cause claims
                                             └─ Action Drafter     a next step; a rollback only with a trusted runbook
                                                        │
                            a named person approves or rejects (H1 to H3, every decision in the audit log)
                                                        │
                     approved rollback -> ThreadLine opens a revert pull request; a person merges it on GitHub
```

* **One incident per problem.** A signal joins an open incident with the same service within 30 minutes (before or after, since webhooks arrive out of order), or the incident whose ticket or crash reference it names, or the incident whose revert pull request it merges.
* **Plain words.** Every signal has a readable name (GitHub push 7b4a903, CartNow error A1B2, Jira ticket KAN-7, Slack message 1). Every incident has one line saying whether a person is needed, and a suggested next step built from facts the rules gathered (worded by Gemini when available, always checked by the Grounding Validator).
* **Solved by rules, never by the model.** An incident is resolved when its revert was merged and no failure arrived after it, or when a person decided and nothing failed for 30 minutes. Resolved incidents move to Archived after 24 hours. A failure that comes back opens a new incident that points to the earlier one ("Seen before").
* **Nothing without a person.** The only action ThreadLine can carry out is opening a revert pull request, after a named person approves. It never merges.
* **For other agents.** Read only MCP tools at `/mcp` (used from Claude as a custom connector) and an A2A agent card at `/.well-known/agent-card.json` with `message/send` at `/a2a`.

---

## 3. The live deployment

| Part | Address |
|---|---|
| ThreadLine (Render) | https://threadline-nmi1.onrender.com/dashboard |
| CartNow demo shop (Render) | https://cartnow-6b8x.onrender.com |
| Webhooks into ThreadLine | `/ingest/github` (push), `/ingest/jira` (new ticket), `/ingest/slack` (Events API) |

Free Render services sleep after 15 minutes; the first request takes about 50 seconds. Settings are environment variables on Render, never in the code. Names only:

| Variable | Used for |
|---|---|
| `DATABASE_URL` | Render Postgres (without it: a local SQLite file) |
| `GEMINI_API_KEY` | Narrator and suggested next step (without it: rules mode) |
| `GITHUB_WEBHOOK_SECRET`, `JIRA_WEBHOOK_SECRET`, `SLACK_SIGNING_SECRET` | signature checks; unsigned deliveries are refused |
| `CARTNOW_GITHUB_TOKEN` | opening revert pull requests after an approval |
| `SLACK_WEBHOOK_URL`, `SLACK_ACCEPT_BOTS`, `SLACK_WORKSPACE_URL` | notices in #incidents, which app posts count as signals, message links |
| `THREADLINE_PUBLIC_URL` | links from Slack to the incident, allowed host for MCP |
| `ARCHIVE_AFTER_HOURS` (optional, default 24) | when resolved incidents are archived |

---

## 4. What is in this repository

```
threadline/
├── service/            the web service: app.py (API and webhooks), dashboard.html, storage.py (database),
│                       guide.py (names, status line, solved check, archive, seen before, next step),
│                       suggest.py (Gemini wording, checked), notify.py (Slack), executor.py (revert PR),
│                       sources.py (GitHub, Jira, Slack), mcp_server.py, a2a.py, demo.py, and the tests
├── agents/             pipeline.py (all five agents together) and one folder per specialist agent
├── lab4/               guardrails G1 to G7, approval queue H1 to H3, the Correlator and store (with their tests)
├── lab3_correlator/    the first, 50 line version of the Correlator
├── docs/               proposal, design specification, guardrails
├── team/               each member's individual agent work
└── utilities/          check a Gemini key, list models
```

---

## 5. Team

| Member | Agent owned |
|---|---|
| Ahmed Hantoor | Change Attributor |
| Anirudh Parole Preeth | Narrator |
| Afsana Tasnim Nishat | Grounding Validator |
| Kameshwar Arora | Action Drafter |
| Shadid Alam Al Huda | Correlator, integration, service, dashboard, deployment |

All data in this repository is invented. No real customer data is used.
