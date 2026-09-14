English | [简体中文](快速上手.md)

---

# Quickstart: 15 minutes through a two-lane project

Use a made-up project, Bakery, to walk through integration, config, two-lane messaging, a token fight, a blocked commit, and an allowed one. Every output block below is from a real run. Type the same commands and you should see the same thing.

## 0. Make a project

```bash
mkdir -p /tmp/bakery/src/{oven,shop} /tmp/bakery/docs && cd /tmp/bakery
git init -q -b main && git config user.email you@example.com && git config user.name you
printf 'def bake(): ...\n'  > src/oven/bake.py
printf 'def sell(): ...\n'  > src/shop/counter.py
printf '# Bakery Design\n'  > docs/design.md
printf '# Bakery\n'         > README.md
git add -A && git commit -qm init
```

Two modules: `oven` (bake oven) and `shop` (counter). Each gets a lane.

## 1. Integrate

```bash
python3 <ParallelA2A>/bin/init.py . \
    --project Bakery \
    --tokens "StructuralToken,DocToken" \
    --verify "python3 -m py_compile src/oven/bake.py src/shop/counter.py"
```

It prints what it installed, then a checklist:

```
Integration complete. Next steps for the human user (or Arbiter Lane G):
  1. Open dev/parallel/协作规则.md §3, populate the ownership table: one line per lane,
     every file must have a unique canonical owner.
     If code is concentrated under a prefix (e.g. src/), set it in dev/parallel/parallel.json
     under ownership.codePrefix, and list un-prefixed top-level directories in ownership.topLevel.
  2. §5 Token Table: document the scope and purpose of each token. §9 Wave Table: define concurrent phases.
  3. Create dev/parallel/职责/<LANE>.md for each lane, and record in 职责/总表.md.
  4. Selftest: bash dev/parallel/bin/guard.sh selftest && python3 dev/parallel/bin/broker.py --selftest
  5. Install ownership gate hook: bash dev/parallel/bin/guard.sh install-hook
  6. Verify coverage: bash dev/parallel/bin/guard.sh map; check ambiguities: bash dev/parallel/bin/guard.sh lint
  7. Start work: Arbiter starts broker `python3 dev/parallel/bin/broker.py`; each lane starts with `<LANE>`.
     Short forms like `<LANE> start` also work; session title automatically renames to lane ID if supported.
```

`--verify` is your project's own read-only check. `py_compile` here is just an example. Don't have one? Leave it off.

## 2. Fill the ownership table

Open `dev/parallel/协作规则.md`, find the §3 table. `G`'s row is already there (it owns the mechanism's own files). Add `docs/**` to `G`, then the two work lanes:

```markdown
| `G` | `dev/parallel/协作规则.md`、…、`AGENTS.md`、`docs/**` |
| `I-OVEN` | `oven/**` |
| `I-SHOP` | `shop/**` |
| (unassigned) | … |
```

Code all lives under `src/`. Don't want `src/` on every row? Set a prefix in `dev/parallel/parallel.json`, and list the top-level paths that are **not** under `src/` so the gate doesn't prefix those:

```json
"ownership": {
  "codePrefix": "src/",
  "topLevel": ["docs/", "dev/", ".cursor/", "README.md", "AGENTS.md"],
  ...
}
```

You can ignore the port: `init.py` hashed the project name and picked one (Bakery is 8969). Each project lands on a different port. Want a fixed port? Change `broker.port` in `parallel.json`.

## 3. Map, self-test, install the hook

```bash
bash dev/parallel/bin/guard.sh map
```

```
Ownership Coverage Audit: 4 tracked files
    G              2
    I-OVEN         1
    I-SHOP         1

    Zero missing source files: every source file falls within the §3 ownership table.
```

All four files have an owner. If this lists source files "under no lane", go fill the table — a file with no writer has nobody to fix it.

```bash
bash dev/parallel/bin/guard.sh selftest        # all cases, in a throwaway repo
python3 dev/parallel/bin/broker.py --selftest  # 7 items, throwaway port
bash dev/parallel/bin/guard.sh install-hook
```

```
Installed .git/hooks/pre-commit
The hook is installed once in the shared repository and applies across all windows.
Prerequisite: export PARALLEL_LANE=<LANE> in the committing shell.
```

## 4. Commit the integration as G

```bash
export PARALLEL_LANE=G
git add dev/parallel AGENTS.md .cursor
git commit -m "integrate ParallelA2A" -- dev/parallel AGENTS.md .cursor
```

```
==> ownership-gate: Commit OK (all 19 paths within `G` ownership)
```

The hook ran; all 19 files are under `G`, so it allows the commit. Notice `-- dev/parallel AGENTS.md .cursor`: **every commit from here on is written this way**.

## 5. Start the broker

In a separate terminal (it's a foreground process):

```bash
python3 dev/parallel/bin/broker.py
```

```
broker[Bakery]: http://127.0.0.1:8969/a2a/v1  card=/.well-known/agent-card.json
  tokens=['StructuralToken', 'DocToken']  arbiter=G  state=/tmp/bakery/dev/parallel/broker-state
  config=/tmp/bakery/dev/parallel/parallel.json
```

If this says `Address already in use`, something is already on that port (often another project's broker). Change `broker.port` in `parallel.json` and start again. Even if you miss that and hit someone else's broker, it rejects every request with "project mismatch" and does not write your state into it.

## 6. Two lanes talking

In real use these commands run in two agent windows. Here we simulate both in one shell with `PARALLEL_LANE=…`.

```bash
A=dev/parallel/bin/a2a

PARALLEL_LANE=I-OVEN $A announce 进行中 'Implement bake() temperature curve'
```

```
COMPLETED
{ "lane": "I-OVEN", "state": "进行中", "pendingMessages": 0 }
```

I-SHOP has a question for I-OVEN. Put the body in **single quotes**:

```bash
PARALLEL_LANE=I-SHOP $A announce 进行中 'Counter billing'
PARALLEL_LANE=I-SHOP $A send I-OVEN 'Callback naming convention' \
  'counter.py needs to subscribe to bake events. Will you name it on_baked or baked_hook? Assuming on_baked for now.'
```

```
COMPLETED
{
  "messageId": "324afd78-…",
  "queueDepth": 1,
  "recipientLastSeenSeconds": 0,
  "advice": "Delivered. Return to your work immediately, do not wait here."
}
```

`recipientLastSeenSeconds: 0` means they heartbeated just now and are probably awake. I-SHOP sends and goes back to work — notice the body says "Assuming on_baked for now". That is rule §0.1: proceed on the current assumption; don't stop and wait.

I-OVEN takes mail:

```bash
PARALLEL_LANE=I-OVEN $A poll
```

```
COMPLETED
{
  "messages": [{
    "from": "I-SHOP", "to": "I-OVEN",
    "subject": "Callback naming convention",
    "body": "counter.py needs to subscribe to bake events. Will you name it on_baked or baked_hook? Assuming on_baked for now.",
    "at": "2026-09-02T03:56:46Z"
  }],
  "count": 1
}
```

`a2a poll` acks on read — poll again and it's empty. Want to look without taking? Use `peek`. If a message has `"attempts": 2`, the last claim didn't ack (process killed before print, or `--no-ack` and then you forgot). It's a redelivery, not a new letter. `a2a poll | head` does **not** count: ack still fires, truncated body does not come back. Write to disk, then filter.

I-OVEN picks a name and replies **immediately** (don't stash it in the delivery notes):

```bash
PARALLEL_LANE=I-OVEN $A send I-SHOP 'Callback naming convention' 'Confirmed: on_baked(loaf: Loaf) -> None. Added to top of bake.py.'
```

Who's awake:

```bash
$A lanes
```

```
{
  "lanes": {
    "I-OVEN": { "state": "进行中", "note": "Implement bake() temperature curve", "idleSeconds": 0, "likelyAwake": true, "pendingMessages": 0 },
    "I-SHOP": { "state": "进行中", "note": "Counter billing", "idleSeconds": 0, "likelyAwake": true, "pendingMessages": 1 }
  }
}
```

I-SHOP's mailbox has 1 unclaimed (the reply just sent).

## 7. Fight over a token

I-OVEN needs to change the `Loaf` data structure (shared across both sides; changing it hits the whole repo, so it sits under StructuralToken):

```bash
PARALLEL_LANE=I-OVEN $A acquire StructuralToken 0 'Refactor Loaf structure'
```

```
COMPLETED
{ "token": "StructuralToken", "holder": "I-OVEN", "leaseSeconds": 7200, "expiresAt": "2026-09-02T05:56:47Z" }
```

I-SHOP wants it too, willing to wait 2 seconds:

```bash
PARALLEL_LANE=I-SHOP $A acquire StructuralToken 2 'Also needs Loaf changes'; echo "exit=$?"
```

```
REJECTED
{
  "token": "StructuralToken",
  "holder": "I-OVEN",
  "heldSince": "2026-09-02T03:56:47Z",
  "queue": [],
  "advice": "Token not acquired. Do not exceed boundaries; proceed to next task that does not require this token."
}
exit=1
```

Waited 2 seconds, didn't get it, exit 1. **The right move is to do something else**, not force the change anyway. I-OVEN finishes and releases:

```bash
PARALLEL_LANE=I-OVEN $A release StructuralToken
```

If I-SHOP is still queued, it wakes and gets the token at this moment.

## 8. Commits: out of bounds blocked, explicit paths allowed

I-OVEN changed its own file, then edited I-SHOP's "while at it":

```bash
export PARALLEL_LANE=I-OVEN
printf '# Callback: on_baked(loaf: Loaf) -> None\ndef bake(): ...\n' > src/oven/bake.py
printf 'def sell(): ...\n# I-OVEN edited this\n' > src/shop/counter.py
git add src/oven/bake.py src/shop/counter.py
git commit -m "temp curve" -- src/oven/bake.py src/shop/counter.py
```

```
==> ownership-gate (BLOCKED): 1 path in this commit does not belong to `I-OVEN`

    src/shop/counter.py
        Owned by I-SHOP

Sharing a working directory means sharing a single git index: when another lane
stages files without committing, your git commit will accidentally sweep them in.

Commit ONLY your own files using explicit pathspecs:
    git commit -m "..." -- <your paths> ...
```

Blocked, and it named the owner. Narrow the paths:

```bash
git commit -m "bake: on_baked(loaf) signature so counter can subscribe" -- src/oven/bake.py
git show --stat HEAD
```

```
==> ownership-gate: Commit OK (all 1 paths within `I-OVEN` ownership)
 src/oven/bake.py | 1 +
 1 file changed, 1 insertion(+)
```

`counter.py` is still staged, not taken. **After every commit, glance at `git show --stat HEAD`**; the rules require it. It should only be your files.

What happens if you forget the lane ID:

```bash
env -u PARALLEL_LANE git commit -m "x" -- src/shop/counter.py
```

```
==> ownership-gate: PARALLEL_LANE unset, performed cross-lane health check only
    All 1 path in this commit belongs to `I-SHOP` — if you are not `I-SHOP`, you are committing someone else's work.
    Set PARALLEL_LANE for precise verification: export PARALLEL_LANE=<LANE>
```

With no lane ID, the gate can't tell who you are. It names the owner and lets you check, and this time it allows the commit. So `export PARALLEL_LANE` is not optional.

## 9. Check before commit

```bash
bash dev/parallel/bin/guard.sh verify
```

```
==> ownership-gate: index clean
==> verify: python3 -m py_compile src/oven/bake.py src/shop/counter.py
```

First line is the gate looking at the shared index (report only, don't block). Second is the `--verify` you set in step 1.

## 10. Actually starting

The mechanism is working. In real use:

1. G's window starts the broker (step 5) and writes `dev/parallel/职责/<LANE>.md` for each lane (follow `_模板.md`; a filled-in example: [role I-OVEN](examples/role-I-OVEN.md)).
2. Each lane opens a new Agent window. First message: just `I-OVEN`. `I-OVEN start` also works.
3. The windows do steps 6–9 themselves. You watch their ledgers `dev/parallel/车道/<LANE>.md`.

## Cleanup

```bash
rm -rf /tmp/bakery
```

## What to read next

- Want agents to hit fewer pitfalls: [Cheatsheet](cheatsheet.md), one page.
- After start, want to know who's online and who's stuck: [Status Guide](status-guide.md) (`bash dev/parallel/bin/status`).
- You are `G`: [Arbiter Manual](arbiter-manual.md).
- How to cut the table so it doesn't go wrong: [Ownership Guide](ownership-guide.md).
- Which seat gets which model tier: [Model Allocation](model-allocation.md) (speed / quality / cost).
- Something broke: [Troubleshooting](troubleshooting.md).
