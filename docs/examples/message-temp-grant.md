English | [简体中文](../范例/消息-临时归属申请.md)

---

# `Loaf.weight` used a float, conflicts with §2 "integers" spec — requesting a temp grant to fix `shop/pricing.py` (closed)

> This is a message file **with a reply**. In a real project the filename is
> `dev/parallel/消息/2026-09-02-I-OVEN-致-G-pricing用了浮点重量申请临时归属.md`.
> Sender `I-OVEN` writes the first three sections; `G` appends "Reply" and adds "(closed)" to the title.

| Item | Value |
| --- | --- |
| From | `I-OVEN` |
| To | `G` |
| Type | Temp grant request |
| Blocking me | No |

## What I need

Approve my edit to line 14 of `src/shop/pricing.py` **during this change**: `price = loaf.weight * 0.012` → `price = loaf.weight_g * 12 // 1000`. §3 gives this file to `I-SHOP`, but the defect is from a field rename on my side.

## Why

- In T-013 I renamed `Loaf.weight` (float, kg) to `weight_g` (int, grams), per §2 "integers, no floats". Done under StructuralToken, already broadcast.
- `pricing.py` is the only remaining reader of the old field; it raises `AttributeError` now.
- Per §3.1: I am the writer of the mechanism the defect sits in (`Loaf` field); `I-SHOP` is on T-021 and hasn't touched `pricing.py` (`a2a lanes` showed it announced `counter.py` 3 minutes ago).
- One line. Not the pricing logic itself.

## What I'm doing for now

Not editing `pricing.py`. Already `a2a send I-SHOP` about the rename. My tests don't depend on `pricing.py`; I can continue T-012. If `G` gives the fix to `I-SHOP`, I don't need to do anything.

## Reply

**Approved.** From this reply, `src/shop/pricing.py` is exclusive to `I-OVEN`, this line's field-rename adapt only. Commit (`-- src/shop/pricing.py`) and record it in your ledger "Delivery notes"; ownership reverts on its own.

Reason: the defect is from the `Loaf` field rename; the requester is that mechanism's writer, which matches §3.1. Already `a2a send I-SHOP` so it knows `pricing.py` will have someone else's commit shortly, and it shouldn't touch that file for a few minutes.

Also: the `weight_g` rename needs to go into the §2 field table in the source of truth. I'll land that this round.

— `G` 09:41
