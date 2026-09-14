English | [简体中文](../范例/职责-I-OVEN.md)

---

# Lane `I-OVEN` · oven temperature curves and bake events (T-012 / T-013)

> This is a **filled-out** role spec, for the Bakery project in [Quickstart](../quickstart.md). In a real project it lives at `dev/parallel/职责/I-OVEN.md`, written by `G`. See how far it spells out "what to do", so the agent doesn't need to ask back.

Discipline: [Collaboration rules](../../templates/协作规则.md). `G` maintains this file; you only read it. You write the ledger `dev/parallel/车道/I-OVEN.md`.

| Item | Value |
| --- | --- |
| Type | Implementation lane |
| Exclusive write | `oven/**` (i.e. `src/oven/**`)、`tests/oven/**` |
| Prerequisites | None. Start now |
| Who's waiting on you | `I-SHOP`'s T-021 subscribes to bake events; it's waiting for you to settle the callback signature |
| Wave | 1 |

## Goals

- **T-012** temperature curve: `bake(loaf, profile)` runs the staged temperatures in `profile`, fires `on_stage(loaf, stage)` at the end of each stage.
- **T-013** bake event: when done, fire `on_baked(loaf)`; the counter (`I-SHOP`) stocks from that.

## Specs you must follow

- `docs/设计.md` §2 "Oven": temperature is integer Celsius, no floats; a curve is at most 4 stages.
- Event callbacks are synchronous and don't throw; swallow exceptions inside `oven` and log them.

## Definition of done

- `bake()` has a test for each of the three standard curves in §2, and **each blocking assertion has a counter-example** (change one input so it must go red).
- `on_baked` signature is in the comment at the top of `src/oven/bake.py`, and has been broadcast with `a2a send I-SHOP`.
- `bash dev/parallel/bin/guard.sh verify` all green.
- Ledger "Delivery notes" states T-012/T-013 status and leftover debt.

## Lanes that cross yours

| Lane | It waits on you / you wait on it | Assumption from existing docs (use this until the other side settles) |
| --- | --- | --- |
| `I-SHOP` | Waiting on you to settle `on_baked` signature and when it's called | It writes `on_baked(loaf)` one-arg first. **The moment you settle it, `a2a send I-SHOP`**. Don't hold it for Delivery notes |
| `G` | You're waiting on it to rule whether §2 "at most 4 stages" relaxes to 6 | Do 4. Write 4 as the constant `MAX_STAGES` so changing it is one place |

## Watch out

- `src/shop/**` is `I-SHOP`'s. Even one import line — no. Send a message and have them add it.
- `Loaf` lives in `src/oven/loaf.py` but both sides share it: changing a field, `a2a acquire StructuralToken` first, broadcast after, then `release`.
- Don't edit `docs/设计.md` (`G`'s). Spec opinions go in the ledger "Decision record" and a message to `G`.
