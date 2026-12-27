---
name: hq-spec
description: Read-only Phase 0 architecture and spec workflow for Codex Engineering HQ. Use before dispatching any non-trivial feature or refactor to Hermes to prevent speculative abstractions and additive code bloat.
---

# HQ Phase 0 Spec (Read-Only)

Run in read-only mode (`-p hq-plan` / `xhigh` for complex architecture or concurrency design; `medium`/`high` for small scoped specs). **Do not edit repo files.**

## Steps
0. **Match reasoning effort to scope:** Use built-in `match-settings-to-the-task` (`codex_settings__list` → `codex_settings__update`) to bump effort to `xhigh` ONLY for complex architecture/concurrency specs (keep `medium` for small single-file specs); if unavailable, emit a 1-line nudge (`[Effort nudge: bump to xhigh / -p hq-plan for architecture spec]`).
1. **Check live context first:** Call `hermes_runtime_status(profile="default", limit=5)` if relevant to quota/runtime state, and inspect only the files directly touched by the change.
2. **Inventory Reuse & Deletion Candidates FIRST:** Before designing anything new, list:
   - Existing helpers, data structures, and tests that already cover part of the behavior.
   - Dead branches, duplicate helpers, or obsolete paths that can be deleted or simplified as part of this change.
3. **Challenge Scope (Anti-Speculation Gate):** Reject speculative config flags, wrapper layers, future-proofing abstractions, or fallback paths not directly required by the user's ask. Prefer editing an existing module over adding a new file.
4. **Emit the Bounded Spec:** Present a concise spec for approval containing:
   - **Goal & Non-Goals** (1–3 bullets each).
   - **Reuse / Delete First** (exact symbols and file paths).
   - **File Allowlist & Net LOC Budget** (every file Hermes may touch + hard max net LOC delta).
   - **Invariants & Edge Cases** (state transitions, error paths, concurrency/ordering).
   - **Observable Acceptance Criteria** (exact test/validation commands and expected outcomes).
   - **Review Tier** (`reviewer` routine, `reviewer_claude`/`reviewer_opus` milestone/security, or depleted-mode `allow_same_family_fallback=True` + adversarial checklist).
5. **Stop for approval** before dispatching when the change alters architecture, public contracts, or crosses multiple modules.
