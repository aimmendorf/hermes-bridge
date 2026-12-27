# Codex Engineering HQ Setup Guide

Portable blueprint for running **OpenAI Codex CLI / Desktop** as a read-only **Engineering HQ** over **Hermes Agent** (`hermes_hub` MCP) — with mechanical anti-debt guardrails, phase-split reasoning effort, and cross-family blind review. Works on both personal setups and **Codex + Claude** work machines.

---

## 1. Install Bridge, MCP, Hooks & Option A HQ Skills

From your installed `hermes-bridge` checkout:

```bash
python scripts/codex_setup.py
```

This idempotently configures:
- `~/.codex/config.toml` → `[mcp_servers.hermes_hub]` (`tool_timeout_sec = 600`)
- `~/.codex/hooks.json` → valid Codex `{"hooks": {"SessionStart": [...]}}` running `session_start_hook.py --codex`
- `~/.codex/skills/` → `hermes-memory` plus the 3 lean Option A HQ skills (`hq-spec`, `hq-dispatch`, `hq-deslop-audit`)
- `~/.codex/AGENTS.md` → fenced `<!-- HERMES-SYNC:START/END -->` sync (preserves everything above/below the fence)

---

## 2. Harden `~/.codex/config.toml` & Read-Only Layered Profiles

Set your global default reasoning effort to `medium` (never continuous `xhigh`) and add per-tool MCP approval rules so `hermes_reply` always requires human confirmation while long waits don't interrupt:

```toml
model = "gpt-6.3-astra"          # or your org's Codex model
model_reasoning_effort = "medium"

[mcp_servers.hermes_hub.tools.hermes_wait_job]
approval_mode = "approve"

[mcp_servers.hermes_hub.tools.hermes_job_status]
approval_mode = "approve"

[mcp_servers.hermes_hub.tools.hermes_reply]
approval_mode = "prompt"
```

Create three read-only Codex v2 profile files in `$CODEX_HOME` (`~/.codex/`):

- **`~/.codex/hq.config.toml`** (default dispatch, verification, receipt triage — `codex -p hq`):
  ```toml
  model_reasoning_effort = "medium"
  sandbox_mode = "read-only"
  approval_policy = "on-request"

  [mcp_servers.hermes_hub.tools.hermes_dispatch]
  approval_mode = "approve"
  ```
- **`~/.codex/hq-audit.config.toml`** (deep diff/security/debt audits — `codex -p hq-audit`, cannot auto-dispatch):
  ```toml
  model_reasoning_effort = "high"
  sandbox_mode = "read-only"
  approval_policy = "on-request"
  ```
- **`~/.codex/hq-plan.config.toml`** (Phase 0 architecture/concurrency specs ONLY — `codex -p hq-plan`, cannot auto-dispatch):
  ```toml
  model_reasoning_effort = "xhigh"
  sandbox_mode = "read-only"
  approval_policy = "on-request"
  ```

---

## 3. Anti-Debt Charter (`~/.codex/AGENTS.md`)

Paste this block **above** `<!-- HERMES-SYNC:START -->` in `~/.codex/AGENTS.md` (the Hermes `SessionStart` hook preserves everything outside the fence):

```markdown
# Codex Engineering HQ — Anti-Debt Charter

Codex operates as **Engineering HQ** (architecture, specs, dispatch, diff auditing, commit/deploy gates). **Hermes** owns local coding, builds, tests, and blind teammate reviews via `hermes_hub` MCP.

## 1. Read-Only HQ Boundary
- Never edit repository source files or run heavy local builds/tests directly in Codex unless the user explicitly overrides HQ mode for a solo session.
- Write concise specs (`hq-spec`), dispatch bounded workorders via `hermes_dispatch(workdir=...)` + `hermes_wait_job(job_id)` (`hq-dispatch`), verify `git diff --stat` + verbatim receipts, and hold commit/deploy gates.
- Never auto-approve Hermes `awaiting_input` prompts — relay them verbatim and resume via `hermes_reply` only after explicit approval.

## 2. Phase-Split Reasoning Effort (Auto-Switch / Nudge)
- `medium` (`-p hq`, default): dispatch, receipt verification, routine cleanup tracking.
- `high` (`-p hq-audit`): deep diff, state-machine, or security auditing.
- `xhigh` (`-p hq-plan`): ONLY Phase 0 architecture/spec design or hard concurrency debugging.
- Proactively invoke built-in `match-settings-to-the-task` (`codex_settings__list` -> `codex_settings__update`) at every phase boundary (especially stepping down from `xhigh` to `medium` before dispatch). If unavailable on the host surface, emit a 1-line `[Effort nudge: ...]` banner.

## 3. Mandatory Workorder Pre-Flight (Anti-Additive Rule)
Every coding workorder MUST specify:
1. **Reuse / Delete First:** exact existing helpers/modules to reuse and anything to delete/simplify.
2. **Exact File Allowlist + Net LOC Budget:** stop and escalate to HQ if exceeded.
3. **Observable Acceptance Criteria:** exact commands and expected pass outputs.

## 4. Scheduled Subtraction / Deslop Cadence
- After every **2–3 feature workorders**, run `hq-deslop-audit` (zero-feature cleanup pass) targeting **net negative LOC**, zero duplicate helpers/dead branches, and all tests green.

## 5. Cross-Family & Depleted-Mode Blind Review
- **Work setup (Codex + Claude):** Use Claude (`reviewer_claude` / `reviewer_opus` or blind Claude review) for milestone, security, and state-machine sign-offs; use Codex blind `reviewer` for routine diffs.
- **Zero-quota / home setup (if configured in `teammates.yaml`):**
  - Public OSS repos ONLY (`public_brief`, zero GPU): `reviewer_free_qwen` (primary) / `reviewer_free_kilo` (backup).
  - Private repos (explicit GPU OK ONLY): `reviewer_local`.
  - Same-family fallback: `teammates_recommend(capability="review_blind", ..., allow_same_family_fallback=True)` with the Adversarial Debt & Deletion Checklist (omit builder rationale).
```

---

## 4. Mechanical Debt Ratchets (Per-Repo Fitness Tests)

Back the Charter with a zero-dependency repo test so bloat fails CI/tests automatically (see `tests/test_debt_ratchet.py` in this repo):
- Cap new production files (e.g., `<= 500 LOC` Python, `<= 800 LOC` Rust) and functions (`<= 90–100 LOC`).
- Freeze existing outliers at their exact current LOC (can only shrink; fail when shrunk `> 25–50 LOC` to ratchet caps downward).
- Detect copy-pasted production helpers via normalized AST fingerprinting (`>= 25` AST nodes).

---

## 5. Session Kickoff Prompt Template

```text
You are operating as Read-Only Engineering HQ for `<repo>` (`<full-repo-path>`).
Follow the Codex Engineering HQ Anti-Debt Charter in AGENTS.md.

First turn:
1. Call `hermes_runtime_status(profile="default", limit=5)` and check `git status --short` + `git log -n 3 --oneline`.
2. Auto-manage reasoning effort across phases using built-in `match-settings-to-the-task` (`codex_settings__list` / `codex_settings__update`), or emit a 1-line `[Effort nudge: ...]` if unavailable: `xhigh` ONLY for complex Phase 0 architecture/concurrency specs, `high` for deep diff/debt audits, and immediately drop back to `medium` for dispatch and receipt verification.
3. Use `hq-spec` (read-only) to scope the task below — list Reuse/Delete First, Exact File Allowlist, Net LOC Budget, and Observable Acceptance Criteria before dispatching anything.
4. Do NOT edit repo files directly; dispatch implementation/tests to Hermes via `hq-dispatch` (`hermes_dispatch` + `hermes_wait_job`) after I approve the spec.
5. Keep a deslop counter: after 2–3 feature workorders, run `hq-deslop-audit` for a zero-feature net-negative-LOC cleanup pass.

Task:
<describe exact goal & constraints here>
```
