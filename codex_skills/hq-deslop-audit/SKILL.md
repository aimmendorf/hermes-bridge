---
name: hq-deslop-audit
description: Scheduled subtraction, duplication, and technical-debt audit for Codex Engineering HQ. Use after every 2-3 feature workorders or before merging a milestone to enforce net negative LOC and clean architecture.
---

# HQ Subtraction & Debt Audit

Use under `-p hq-audit` (`high` effort) for deep audits or `-p hq` (`medium`) to dispatch a scheduled cleanup pass. **Zero new features allowed.**

## 0. Match Effort to Audit Depth
Use built-in `match-settings-to-the-task` (`codex_settings__list` → `codex_settings__update`) to set `high` for deep security/state-machine/milestone audits or `medium` for routine deslop sweeps (never `xhigh`), and step back down to `medium` afterward; if unavailable, emit a 1-line `[Effort nudge: ...]` banner.

## 1. Read-Only Debt Triage (Codex HQ)
Inspect recent commits / working tree (`git log -n 5 --stat`, `git diff --stat`, file lengths of recently touched modules) and check the **Adversarial Debt & Deletion Checklist**:
1. **Duplicate helpers / copy-paste logic** across touched files or sibling modules.
2. **Dead branches, unused parameters, or unreachable fallbacks** left behind by iterative fixes.
3. **Unrequested flags, thin pass-through wrappers, or speculative abstractions** with only 1 caller.
4. **File / function bloat:** touched files growing past healthy size or tests duplicating identical assertions instead of parameterizing.
5. **Doc / skill drift:** ensure schemas, limits, and CLI flags match code.

*(If no concrete debt exists, report `No qualifying debt findings.` — never invent busywork refactors.)*

## 2. Dispatch Cleanup Workorder (When Debt Found)
Dispatch a bounded zero-feature workorder to Hermes via `hermes_dispatch(workdir=...)` + `hermes_wait_job(job_id)`:
- Tell Hermes to use its `simplify-code` / `codebase-efficiency-audit` discipline strictly on the listed targets.
- **Hard Acceptance Bar:**
  - **Net negative LOC** (`insertions < deletions` in `git diff --stat`).
  - Zero behavior regressions; full relevant test suite green verbatim.
  - Exact File Allowlist respected.

## 3. Depleted-Mode Blind Review Prompt Snippet
When non-Codex paid pools are depleted and Hermes falls back to same-family blind review (`allow_same_family_fallback=True`), supply this exact brief without builder rationale:
> *Review only the diff and touched call sites. Assume the author over-engineered. Flag concrete defects first (`P0`–`P2`), then list every duplicate helper, dead branch, single-caller wrapper, unrequested flag, or removable block with exact `file:line` citations. Omit praise and style nits.*
