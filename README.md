# Quota Router

Quota Router is a local, Python-stdlib-only prototype for routing build, research, and simple tasks to suitable free AI engines. It records local quota/health state, copies task specs into the chosen engine's working directory, writes queue task files, verifies artifacts, and provides a static local status page. It never uses paid quota.


## ASI:One / Agentverse agent (Merry Shipmas)

`agent.py` is a thin Agent Chat Protocol (ACP) layer over the router, built on
the official fetch.ai pattern (`Protocol(spec=chat_protocol_spec)`,
`ChatMessage`/`ChatAcknowledgement`, `agent.include(protocol, publish_manifest=True)`).
It needs no API key: routing, failover and artifact verification are
deterministic tool execution inside the chat, not an LLM call.

Deploy on Agentverse: create a Hosted Agent, paste the whole `agent.py`, set
the profile name/description/keywords below, start it, then use
"Chat with Agent" or find it through ASI:One with the Agents toggle on.

- Name: Quota Router
- Description: Routes build/research tasks to a free AI engine, fails over
  when an engine is out of quota or reports "done" without producing the
  artifact, and closes a task only after the artifact exists and is non-empty.
- Keywords: quota, routing, failover, task orchestration, verification, AI engines

Try in ASI:One chat:

```text
Route a build task: write a landing page. copilot is zero, fcc is free.
Route a build task and simulate falsedone: copilot free, fcc free.
Route a build task: build a tool. antigravity-cloud is free, weekly 94 percent, five_hour 5 percent, copilot is free.
Route a build task: build a tool. antigravity-cloud is free, weekly 94%, five_hour 50%, copilot is free.
Route a research task: compare prices. copilot zero, fcc zero, agy zero, ember zero, gemini zero.
status
```

Run locally instead: `pip install -r requirements.txt && python agent.py`
(locally it reuses `quota_router.py`; hosted as a single file it uses the
embedded equivalent of the same rules). Tests need no dependencies:
`python -m unittest test_quota_router test_agent test_quota_probes -v` (48 tests).

## Requirements and commands

Python 3 is required; there are no pip dependencies. From this folder:

```powershell
python quota_router.py init
python quota_router.py health
python quota_router.py status
python quota_router.py probe
python quota_router.py probe --out .\quota-board.json
python quota_router.py route --type build --spec .\my-spec.md --out .\artifact.txt
python quota_router.py route --type research --spec .\research.md --out .\findings.md --dry-run
python quota_router.py verify --out .\artifact.txt --engine copilot
python quota_router.py demo
python quota_router.py page
python -m unittest test_quota_router test_agent test_quota_probes -v
```

`init` creates `engines.json` with the supplied seed. `health` is read-only by default: it finds engine-specific runner scripts under the queue folder (`QUOTA_ROUTER_QUEUE_ROOT`, default `./queue`) by filename and checks for recent, engine-tagged evidence in its done/failed folders. It records result and timestamp both in `engines.json` and `routing.log`. A runner is never executed by health. `health --probe` is intentionally not implemented, to avoid unexpectedly putting work in the live queue. Use the separate read-only `probe` command below to query live provider quotas.

`route` always copies the source spec into the engine's configured `working_dir`; queued task headers include `engine`, `code_only: true`, `decomp: complete`, `research_ref`, and `working_dir`. A normal route writes a task under `<queue>/inbox`. `--dry-run` writes it under this project folder's `dry-run` directory instead. It routes only when the engine is free and a matching queue runner is discoverable. With no eligible engine, it logs a waiting task and recheck time, returning normally.

`verify` succeeds only when the expected artifact exists and has non-empty content. A claimed completion without one is recorded as `falsedone` in state and the routing log; when that task was routed by this CLI, verification automatically queues it on the next eligible engine, or leaves it waiting with a recheck time. `demo` simulates that falsedone on Copilot, failover to fcc, then artifact production and verification entirely in this project folder; it does not submit to the real queue. `page` generates `status.html` from the state, queue-folder counts when readable, and the recent routing log. Engine quota counts are optional `used_today` and `remaining_today` values in `engines.json`; missing values are shown as unknown rather than inferred from task counts. Queue counts cover immediate entries in the inbox/running/done/failed folders, and are unknown when the queue root is unavailable.

## Antigravity Cloud engine (`antigravity-cloud`)

`antigravity-cloud` is a first-class engine in `engines.json` for `build` and `research` tasks. Because Antigravity Cloud enforces two rolling quota windows per model family, its engine entry tracks both windows under `quota_windows` alongside a minimum usable threshold (`min_usable_percent`, default `10`):

- `weekly`: `percent_remaining` (finite number in `0..100`) and `refresh_in_hours` (finite non-negative number)
- `five_hour`: `percent_remaining` (finite number in `0..100`) and `refresh_in_hours` (finite non-negative number)
- `min_usable_percent`: minimum percent remaining required in **both** windows (finite number in `0..100`; invalid values fall back to default `10`)

Invalid window percents (outside `0..100`, `NaN`, or `Infinity`) make the window unusable and are displayed as `invalid` rather than as percentages. Invalid refresh hours are likewise displayed as `invalid`.

Routing rules:

- **Build tasks (`--type build`)**: `antigravity-cloud` is preferred first whenever it is `free`, has a discoverable runner, and **both** `weekly.percent_remaining` and `five_hour.percent_remaining` are at or above `min_usable_percent` (default `10%`). If either window drops below threshold, the router falls back to the next eligible engine in the existing order (`copilot`, `fcc`, etc.).
- **Research tasks (`--type research`)**: existing engine order is preserved unless `antigravity-cloud` is the only eligible engine with quota (with both windows usable).
- **Agent chat window syntax (`agent.py`)**: chat messages can specify `weekly` and `five_hour` percents using either the word `percent` or `%` (for example `weekly 94 percent, five_hour 5 percent` or `weekly 94%, five_hour 5%`). Both the router path and the embedded hosted path enforce the same both-windows `>= 10%` rule and show the parsed percents in status output; omitting percents keeps the default behavior.
- **Backward compatibility**: existing `engines.json` files without `antigravity-cloud` or `quota_windows` continue to load and route without modification.

Example `python quota_router.py status` output:

```text
copilot: quota=free, tasks=build,research,simple, health=not checked, checked=never
fcc: quota=free, tasks=build,research,simple, health=not checked, checked=never
agy: quota=unknown, tasks=build,research,simple, health=not checked, checked=never
ember: quota=unknown, tasks=build,research,simple, health=not checked, checked=never
gemini: quota=unknown, tasks=build,research,simple, health=not checked, checked=never
antigravity-cloud: quota=free, tasks=build,research, weekly=100% (refresh in 168h), five_hour=100% (refresh in 5h), min_threshold=10%, health=not checked, checked=never
last_verification=never
```

## Live quota probes (`probe`)

`quota_probes.py` provides read-only live quota adapters for every free engine configured in `quota_router.py`. Run it through the main CLI or standalone:

```bash
python quota_router.py probe
python quota_router.py probe --out quota-board.json
python quota_router.py probe --engine copilot --engine agy --timeout 10
python quota_probes.py --out quota-board.json
```

Safety rules enforced by all probe adapters:

- **Read-only only**: probes never submit model prompts, inference calls, or queue tasks, never make paid API calls, and never create or mutate `engines.json` or `routing.log`.
- **Never invent numbers**: when a provider has no real read-only quota source (or when auth/CLI/network checks fail), the adapter returns `"remaining": "unknown"`, `"status": "unverified"`, and an explicit `"reason"`.
- **No secrets or PII in output**: environment tokens are never echoed, error messages are redacted before inclusion in `reason`, and account identifiers (`login`, `email`, `id`, tracking IDs) are stripped from provider responses.

### Quota board JSON shape

`probe` prints (and optionally writes via `--out`) a single JSON document ready for a quota board to consume:

```json
{
  "schema_version": 1,
  "checked_at": "2027-01-01T14:00:00+00:00",
  "providers": [
    {
      "tool": "copilot",
      "remaining": "150/200 premium_interactions (75%)",
      "reset": "2027-02-01T00:00:00.000Z",
      "status": "verified",
      "checked_at": "2027-01-01T14:00:00+00:00",
      "source": "gh api /copilot_internal/user",
      "reason": null,
      "details": {
        "plan": "individual",
        "buckets": {
          "premium_interactions": {
            "unlimited": false,
            "remaining": 150,
            "entitlement": 200,
            "percent_remaining": 75.0
          }
        }
      }
    },
    {
      "tool": "gemini",
      "remaining": "unknown",
      "reset": null,
      "status": "unverified",
      "checked_at": "2027-01-01T14:00:00+00:00",
      "source": "none",
      "reason": "No real read-only quota source: Gemini API free tier exposes no remaining-quota endpoint and Gemini CLI has no non-interactive read-only quota command (check Google AI Studio or interactive /stats)"
    }
  ]
}
```

Each entry in `providers` always includes:

- `tool`: configured engine name (`copilot`, `fcc`, `agy`, `ember`, `gemini`, `antigravity-cloud`, or any custom engine in `engines.json`).
- `remaining`: verified remaining quota summary string, or `"unknown"` when no verified source is available.
- `reset`: ISO-8601 reset timestamp string when reported by the source, or `null` when unknown.
- `status`: `"verified"` only when backed by a real read-only source; `"unverified"` otherwise (always `"unverified"` when `remaining` is `"unknown"`).
- `checked_at`: timezone-aware ISO-8601 timestamp when the probe ran.
- `source`: read-only command or `GET` URL queried, or `"none"`.
- `reason`: `null` when verified, or an explanation when `"unverified"`.
- `details` *(optional)*: structured numeric breakdown (e.g., per-bucket counts/percentages) with no secrets or personal identifiers.

### Provider probe sources and honest limits

| Provider | Read-only source | Status without local setup / caveats |
| --- | --- | --- |
| `copilot` | `gh api /copilot_internal/user` (or `GET https://api.github.com/copilot_internal/user` with `GH_TOKEN`/`GITHUB_TOKEN`) | **Verified** when `gh` or a Copilot-eligible GitHub token can read `/copilot_internal/user` (`quota_snapshots` or `limited_user_quotas`). Note: GitHub has no public documented REST endpoint for personal Copilot quota; `/copilot_internal/user` is GitHub's internal read-only endpoint and returns `unknown`/`unverified` if unauthenticated or denied. |
| `agy` | `agy usage --json` | **Verified** when Antigravity CLI (`agy`) is installed on `PATH` and signed in with an Antigravity account (not a Gemini API key). Returns `unknown`/`unverified` when `agy` is missing or not signed in. |
| `fcc` | Optional `GET https://integrate.api.nvidia.com/v1/models` when `NVIDIA_API_KEY` is set (catalog only; never calls inference) | **No real remaining-quota source**: NVIDIA NIM (`build.nvidia.com`) retired credit balances in favor of per-model rate limits and does not expose a dedicated remaining-quota endpoint. Only reports `verified` if `x-ratelimit-remaining-*` headers are returned on `/v1/models`; otherwise returns `unknown`/`unverified`. |
| `gemini` | None (`source: "none"`) | **No real read-only quota source**: Gemini API free tier has no remaining-quota REST endpoint (`/v1beta/models` returns model metadata only) and Gemini CLI `/stats` is interactive-only without a non-interactive read-only JSON command (`gemini -p` consumes quota). Always returns `unknown`/`unverified`. |
| `ember` | None (`source: "none"`) | **No real read-only quota source**: no public read-only remaining-quota API or provider endpoint is configured for `ember` in `quota-router`. Always returns `unknown`/`unverified`. |
| `antigravity-cloud` | None (`source: "none"`) | **No standalone read-only quota API**: Antigravity Cloud remote sessions share the user's Antigravity plan quota (check Antigravity Settings > Usage, or local `agy usage --json` if signed into the same account). Local `engines.json` window values are configuration, not live-verified quota, so this adapter always returns `unknown`/`unverified`. |

## Architecture

`quota_router.py` is the CLI and contains the JSON state, queue discovery, routing, verification, demo, and HTML rendering helpers. `quota_probes.py` contains the stdlib-only read-only live quota adapters and quota-board JSON formatter. `engines.json` is the local source of truth; `routing.log` is an append-only event trail. `test_quota_router.py`, `test_agent.py`, and `test_quota_probes.py` exercise failover selection, falsedone rejection, waiting when no engine is free, copied specs, logging, ACP chat routing, and live quota probe adapters (verified fake responses, unknown sources, error paths, and secret redaction). The status page is self-contained with mobile-first CSS, collapsible topic tabs, and a persisted system/light/dark theme selector.

The hackathon pitch: **Quota Router keeps local AI-assisted building moving when one free engine runs out of quota. It selects a suitable available free runner, carries the specification into its working folder, and treats a task as complete only after the requested artifact is actually present and non-empty. A local status page makes engine health, quota, routing decisions, and verification visible without paid services or external dependencies.**

## Known limits

- Queue runner and working-directory names vary by installation. Runner discovery is filename-based; edit `working_dir` in `engines.json` if the installation uses different task workspaces. The seeded work directories are defaults, not claims that those runners/folders were found.
- `route` writes a task but does not execute runner scripts or monitor the queue asynchronously. Call `verify` after a runner reports completion; a missing artifact automatically fails over a tracked task.
- Health uses recent engine-tagged evidence; no evidence or no runner is reported honestly and does not consume quota. Health does not prove remote model availability.
- Live quota probes (`probe`) are strictly read-only and never fabricate quota numbers; providers without a real read-only quota source (`fcc` without rate-limit headers, `gemini`, `ember`, `antigravity-cloud`) are explicitly reported as `unknown` / `unverified`.
- No live task was submitted by `demo`. The prototype does not interact with visible screens, send messages, alter subscriptions, or publish anything.

## Python launcher

If `python` is not on PATH but the Python launcher is installed, use the same commands with `py -3`, for example `py -3 quota_router.py health`, `py -3 quota_router.py probe`, and `py -3 -m unittest test_quota_router test_agent test_quota_probes -v`.


