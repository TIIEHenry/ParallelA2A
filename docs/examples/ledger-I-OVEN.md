English | [简体中文](../范例/台账-I-OVEN.md)

---

# Lane `I-OVEN` · oven temperature curves and bake events

> This is a **post-delivery** ledger example. It shows what each section should look like, and how detailed to write. In a real project it lives at `dev/parallel/车道/I-OVEN.md`; only `I-OVEN` writes it.

Rules: [Collaboration rules](../../templates/协作规则.md). Only this lane writes this file.

| Item | Value |
| --- | --- |
| Starting commit | `3f9c1e2` |
| Status | Delivered (in standby loop) |
| Held tokens | None |

## Goals

Deliver T-012 temperature curve, T-013 bake event (see [Role](role-I-OVEN.md)). `I-SHOP`'s T-021 is waiting on the `on_baked` signature.

## Plan

| # | Step | Files | Status |
| --- | --- | --- | --- |
| 1 | Check in, create ledger, read §2 spec | This file | done |
| 2 | Settle `on_baked(loaf: Loaf) -> None` and broadcast `I-SHOP` | Comment at top of `src/oven/bake.py` | done (`a2a send` at 09:12) |
| 3 | `BakeProfile` data structure + `MAX_STAGES = 4` | `src/oven/profile.py` | done |
| 4 | `bake()` staged run + `on_stage` | `src/oven/bake.py` | done |
| 5 | Three standard-curve tests + counter-examples | `tests/oven/test_bake.py` | done (6 cases, ran locally, all green) |
| 6 | `Loaf` add `baked_at` field (needs StructuralToken) | `src/oven/loaf.py` | done (held 09:31–09:38, released) |
| 7 | verify, commit, Delivery notes | — | done (`a41b7c0`) |

## Decision record

Only trade-offs other people need to know.

| # | Decision | One-line why | Where |
| --- | --- | --- | --- |
| D-1 | `on_baked` takes `loaf` only, no `profile` | The counter doesn't care how it was baked; look up `loaf.profile_id` if it does | Comment at top of `bake.py`; already broadcast `I-SHOP` |
| D-2 | Swallow callback exceptions and `log.warning`, don't raise | Spec §2 as written; otherwise one subscriber kills the whole oven | `bake.py::_emit` |
| D-3 | Keep `MAX_STAGES` at 4, as a constant | Waiting on `G` to rule 6 stages; one place to change | `profile.py` |
| — | Mail from `I-SHOP` / bake-callback name → replied D-1 | | `a2a send` 09:12 |
| — | Mail from `G` / `MAX_STAGES` ruled 6 → change the constant, add one 6-stage test, commit `c02d9ee` | Standby loop round 3 | `profile.py`、`test_bake.py` |

## Blockers

| Message file | Waiting on | What I'm doing for now |
| --- | --- | --- |
| (None. `MAX_STAGES` didn't block — did 4, one constant to change) | | |

## Delivery notes

- **What landed**: T-012 temperature curve (stages, `on_stage`), T-013 bake event (`on_baked`); `Loaf.baked_at`.
- **Files touched**: `src/oven/{bake,profile,loaf}.py`、`tests/oven/test_bake.py`.
- **Tests added/changed**: `test_bake.py` 6 cases (3 standard curves + 3 counter-examples: too many stages must throw, negative temperature must throw, empty profile must throw). Local `pytest tests/oven` all green.
- **Task-status changes** (`G` writes these back to the master board): T-012 done, T-013 done.
- **Conclusions `G` needs to land in the source of truth**: D-1's signature into `docs/设计.md` §2; D-2 "swallow exceptions" is already in the spec, no change.
- **Debt left**: `on_stage` has no subscribers yet; if `I-SHOP` wants it, that's a new task. `baked_at` uses `time.monotonic()`; if it ever needs to persist, switch to wall clock (message `G` to record it).
