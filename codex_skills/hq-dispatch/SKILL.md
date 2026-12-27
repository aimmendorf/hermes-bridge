---
name: hq-dispatch
description: Dispatch bounded coding, build, test, and review workorders from Codex Engineering HQ to Hermes via hermes_dispatch and hermes_wait_job, then audit diffs and receipts strictly.
---

# HQ Workorder Dispatch & Receipt Audit

Use under `-p hq` (`medium` effort, read-only). **Codex HQ owns specs, verification, and commit/deploy gates; Hermes owns code edits, builds, tests, and teammate reviews.**

## 0. Step Down Reasoning Effort First
Before drafting or dispatching a workorder, check current effort via built-in `match-settings-to-the-task` (`codex_settings__list`). If set to `xhigh` (or higher), immediately propose/apply `medium` via `codex_settings__update` (or emit `[Effort nudge: drop from xhigh to medium / -p hq before dispatch]` if unavailable).

## 1. Pre-Flight Workorder Template (Mandatory)
Every coding prompt sent to `hermes_dispatch(workdir=..., prompt=...)` MUST contain:
- **Objective:** Single, tight scope (1 change per workorder).
- **Reuse / Delete First:** Exact existing functions/modules to reuse and anything to remove/consolidate.
- **Exact File Allowlist + Net LOC Budget:** List exact paths and max net `+LOC`. Instruct Hermes: *"Stop and report back if you need files outside this allowlist or exceed the LOC budget."*
- **Observable Acceptance Criteria:** Exact commands (e.g., pytest targets, linters, validators) and expected exit/pass counts.
- **Review Instruction:**
  - Routine: `reviewer` (context-blind, no builder rationale).
  - Milestone/security/state-machine (when `agy:Claude` healthy): `reviewer_claude` or `reviewer_opus`.
  - Depleted paid non-Codex pools — dedicated zero-quota critics:
    - **Public OSS repos ONLY (`public_brief`, zero GPU):** `reviewer_free_qwen` (primary, Groq Qwen3.8-27B) or `reviewer_free_kilo` (backup, Kilo free).
    - **Private repos (explicit GPU OK ONLY):** `reviewer_local` (`bifrost-local` `qwen9-64k`).
    - **Same-family fallback:** `teammates_recommend(capability="review_blind", ..., allow_same_family_fallback=True)` with the **Adversarial Debt & Deletion Checklist** (hunt duplicate helpers, dead branches, unrequested flags/wrappers, file bloat; omit builder rationale).
- **Guardrails:** Remind Hermes: no `git push`, no PR/comment posting, no reading secrets, temp `HERMES_HOME` + `HERMES_KANBAN_HOME` for tests.

## 2. Execution & Relay
1. Call `hermes_dispatch` with explicit `workdir` (reuse one persistent Hermes session per project when active) and a deterministic `idempotency_key`.
2. Wait via `hermes_wait_job(job_id)` — do not poll in tight loops.
3. If Hermes pauses with `awaiting_input`, relay the exact prompt to Alex; send `hermes_reply` ONLY after explicit user confirmation.

## 3. Receipt Verification (Read-Only)
Before accepting a workorder as done, verify directly:
- `git status --short` and `git diff --stat` stay strictly inside the File Allowlist and Net LOC Budget.
- Inspect the actual `git diff` for silent bloat, duplicate helpers, or unrequested abstractions.
- Confirm verbatim test/validator command receipts ran after the final edit (never trust summaries alone).
- **Deslop Counter:** Track completed feature workorders in the repo; after **2–3 feature workorders**, trigger `hq-deslop-audit` before starting the next feature.
