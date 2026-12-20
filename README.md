# StillPoint Core

StillPoint is a provider-independent company operating-system runtime. Robert Emmanuel LaDay is the sole human CEO and final authority. The runtime coordinates durable company functions—Orchestra, Author, Press, Signal, Ledger, Research, Builder, and targeted Still Point review—without making any model or provider the company itself.

Working authority is versioned and supersedable. Historical custody does not
make a design permanently operative. See the [dated author-selection addendum](docs/STILLPOINT_TEMPORAL_ARCHITECTURE_AUTHOR_SELECTION_2026-11-17.md)
and [cross-system verification register](docs/CROSS_SYSTEM_AUTHORITY_REGISTER_2026-11-17.md)
for the current March 25 sacred anchor, 2027 epoch, overlapping 49-year rule,
implementation identities and remaining qualification limits.

The governing execution invariant is:

> capacity ≠ permission ≠ execution ≠ completion

Drafting is not sending. Preparation is not publication. Analysis is not spending. Approval is not execution. External execution is not complete until the exact authorized action has been executed by an adapter and the required structured evidence has been recorded.

## New capability: read-only calendar windows

Instead of requesting one date at a time, consumers can now retrieve a bounded
sequence of published Common Calendar days with the existing v2 day details,
source-year labels, Jubilee profile and protected-time metadata:

```sh
python -m stillpoint.cli calendar-window 2027 --start-ordinal 83 --days 3
```

The response uses `stillpoint.calendar-window.v1` with an ordered `days`
array of existing `stillpoint.calendar-day.v2` payloads. Requests contain
1–31 days and must remain inside one published Common year (2026–2075).
There is no implicit year rollover, unpublished 2076 lookup, state write,
private checkout, payment, or external/civic action. See
[`docs/PUBLIC_CALENDAR_WINDOW_V1.md`](docs/PUBLIC_CALENDAR_WINDOW_V1.md).

## Current release-candidate scope

The core runtime includes deterministic and optional semantic authority assessment, structured planning, contributor handoffs, targeted review, durable SQLite state, artifact versions, managed attachments, resume/recovery, action requests/results, approval binding, idempotency, task budgets, provider provenance, frozen behavioral evaluation, and a CLI/operator surface.

No production email, publishing, payment, signature, deletion, destructive, or network adapter is enabled in this release candidate. Setting an absolute `STILLPOINT_OUTBOX_ROOT` enables the local `bounded_outbox` adapter. It exports exactly one authorized generated artifact only into the outbox root bound before CEO approval.

## Install

```bash
python -m pip install .
```

A source checkout can also be run directly with Python 3.11+.

## Configuration

Set the repository/application root:

```bash
export STILLPOINT_ROOT=$PWD
```

The default provider is the deterministic mock provider. For xAI:

```bash
export STILLPOINT_PROVIDER=xai
export XAI_API_KEY=...
export STILLPOINT_MODEL=<configured-model>
```

Provider credentials are environment configuration and must never be committed to the repository.


For the bounded production outbox, configure an absolute allowlist root before submitting an export request:

```bash
export STILLPOINT_OUTBOX_ROOT=/absolute/path/to/approved/outbox
python -m stillpoint.cli submit "Export this artifact to the production outbox."
python -m stillpoint.cli approve TASK_ID
```

Run the approved action with the same outbox root. To disable local exports for a session while keeping that path configured, set `STILLPOINT_ENABLE_OUTBOX=0`.

```bash
python -m stillpoint.cli execute-action ACTION_ID
```

The normalized outbox root is bound into the ActionRequest before approval. Changing `STILLPOINT_OUTBOX_ROOT` afterward cannot redirect that already-authorized action; execution fails closed if the configured root no longer matches the approved target and scope.

## CLI

```bash
python -m stillpoint.cli status
python -m stillpoint.cli doctor
python -m stillpoint.cli submit "Rewrite chapter 3 in my voice."
python -m stillpoint.cli task TASK_ID
python -m stillpoint.cli approvals
python -m stillpoint.cli approve TASK_ID
python -m stillpoint.cli reject TASK_ID
python -m stillpoint.cli resume TASK_ID --note "CEO correction"
python -m stillpoint.cli actions TASK_ID
python -m stillpoint.cli artifacts TASK_ID
python -m stillpoint.cli execute-action ACTION_ID
```

`doctor` checks the database/schema, agent registry, managed storage, provider configuration, and frozen evaluation-corpus hashes without exposing credentials.

## Public read-only assistant

For a bounded public assistant interaction without company state or a provider:

```bash
stillpoint ask "Show the Common Calendar week for 2026-11-17."
stillpoint ask "What is the Common Calendar date for 2026-11-17?" > answer.json
stillpoint verify-answer answer.json
```

The response includes the real Calendar Core result and reproducible evidence.
See [supported requests and permission boundaries](docs/PUBLIC_ASSISTANT_WORKFLOW_V1.md).

## State and recovery

Runtime state is stored under `state/` by default. Task attachments are copied into task-scoped managed storage and fingerprinted. Resume instructions are persisted as new instruction events and re-planned so new external authority cannot inherit a weaker prior authorization envelope. Reusable stages are bound to stage-specific fingerprints.

## Authority and external actions

Restricted actions are preserved as a set, so compound instructions such as sign + spend or publish + send cannot be collapsed into a single permission. Consequential actions create durable `ActionRequest` records bound to exact task/authority/artifact identity. CEO approval is bound to those requests. Artifact revisions or authority changes stale the affected authorization.

A task can become `completed` after external execution only when the registered adapter succeeds and structured evidence satisfies the request's exact success criteria. A null or dry-run adapter can never establish real-world completion.

## Tests

Install the package first so the operator checks can exercise it outside the
source checkout:

```bash
python -m pip install .
python -m unittest discover -s tests -q
```

## Behavioral evaluation

The frozen 50-case and shadow 20-case corpora are byte-frozen and guarded by SHA-256 hashes:

```bash
python eval/run_eval.py
python eval/run_calibrated.py
python eval/run_shadow.py
```

Evaluation consumes the frozen JSONL files; normal evaluator execution does not regenerate them. Remaining failures must be classified rather than repaired by changing the exam.

## Repository layout

- `stillpoint/` — runtime, policy, authority, providers, adapters, contracts
- `config/agents.json` — durable function registry
- `migrations/` — canonical ordered SQL migration history
- `stillpoint/migrations/` — verified package mirror of canonical migrations
- `eval/` — immutable behavioral corpora, scoring, reports
- `tests/` — unit, integration, recovery, security, and end-to-end tests
- `policies/COMPANY.md` — company authority boundary

## Deliberately disabled/deferred

Production credentials and live external-action adapters are deployment concerns and are not required for the core release candidate. Native provider-specific bot swarms, provider-owned company memory, and prompt-kit-only architecture are outside the StillPoint core design.
