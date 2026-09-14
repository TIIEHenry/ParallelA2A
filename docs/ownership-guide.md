English | [简体中文](归属表指南.md)

---

# Ownership guide: how to cut it so nothing goes wrong

The ownership table is the only hard protection in this setup. Under a shared folder there is no git conflict to catch you; one byte over the line is an overwrite. Cut the table well and a dozen lanes never collide. Cut it badly and either someone is requesting a temp grant every day, or there are files nobody dares to edit.

## Five principles

### 1. Cut by path, not by "feature"

The gate only sees paths. "The weapon system belongs to I-WEAPON" means nothing to it; `Core/Sim/Combat/**` does. If one feature's code is scattered across five directories, move the code together first (that's its own refactor, done by `G`), then cut.

### 2. Tests follow the code

Whoever owns `Core/Sim/Combat/**` owns `Tests/CombatTests/**`. Split implementation and tests across two lanes and you get "the implementation changed, nobody has the right to change the tests" or "the tests were relaxed and the implementer doesn't know".

### 3. Hot-spot files go to `G` only

Hot spots: the source of truth (official design docs), the master task board, generated indexes, number tables the whole project shares, CI config. The test is "almost every lane will want to touch it". Give a hot spot to a work lane and everyone queues behind that lane. Give it to `G`, each lane writes what it needs changed into the ledger "Delivery notes", and `G` lands it.

### 4. Overlap is fine. Ambiguity is not

When two rows hit the same file, the gate takes the **most specific** as that file's **canonical owner** and judges **every lane** by it — the wildcard side cannot commit a file that specifically belongs to someone else. So this overlap is safe, and encouraged:

```
| `G`   | …、`dev/reviews/*`      ← for striking items that have already landed
| `P-W` | `dev/reviews/2026-09-02-weapon-proposal.md`   ← exact path, still owned by P-W
```

Unsafe is **equal-specificity** multi-hits (two wildcards covering the same file): then who the writer is cannot be decided mechanically, which means the file has no unique writer. After you cut, run:

```bash
bash dev/parallel/bin/guard.sh lint
```

It reports those files one by one and exits non-zero (fits CI). Overlap that is only "exact beating wildcard" is not reported.

### 5. Out of table means no edits, so cover everything

Every source file `guard.sh map` reports as "under no lane" is a potential dead corner: a bug lands and nobody has the right to fix it. Three ways: assign it to a lane; put it on an "unowned" row so nobody may edit it (third-party code, lockfiles); or, if nobody is really in charge, give it to `G` for now.

## Syntax

Shape of a row:

```markdown
| `LANE_ID` optional prose | `path1`、`path2/**`、`dir/{A,B,C}.cs`、prose can sit in between |
```

| Form | Meaning | Example |
| --- | --- | --- |
| `dir/**` or `dir/*` | Whole directory (`*` crosses `/`; the two are equivalent) | `Core/Nav/**` |
| `dir/file.cs` | One file | `Core/Sim/StateHasher.cs` |
| `dir/{A,B}.cs` | Brace expansion | `Tests/{FooTests,BarTests}.cs` |
| `dir/A.cs`、`B.cs` | Same-directory shorthand: `B.cs` inherits `dir/` | `Core/Sim/Entities/EntityComponents.cs`、`SimEntityStore.cs` |
| `*.md` and other no-directory wildcards | Relative to repo root (or `codePrefix`); use sparingly | — |
| Backticks that contain a space | Treated as prose, ignored | `striking status on existing dev/reviews/* files` (the `dev/reviews/*` in that sentence only counts as a path if it is in its own backticks) |

**Prefix**: when code sits under one directory, set `ownership.codePrefix` in `parallel.json` (e.g. `src/` or `Client/Assets/_Project/Code/`) and omit it from code paths in the table. List every top-level directory and file that is **not** under the prefix in `ownership.topLevel`; the gate does not prepend the prefix to entries that start with those. Miss one top-level directory and a table row `docs/**` gets prefixed to `src/docs/**`, so the real `docs/` becomes "unclaimed" — `guard.sh map` shows that immediately.

**First column**: the backticks must match `laneIdPattern`. Other tables in the collaboration rules (the token table) don't match, so they aren't misread as ownership rows.

## How to cut common layouts

### Single language, single package (Python / Node)

```
| `G`      | `docs/**`、`README.md`、`pyproject.toml`、`dev/parallel/…` |
| `I-CORE` | `core/**`、`tests/core/**` |
| `I-API`  | `api/**`、`tests/api/**` |
| `I-CLI`  | `cli/**`、`tests/cli/**` |
| (unowned)| `*.lock`、`.github/**` (lock to I-CI with hardRules) |
```

Set `codePrefix` to `src/<package>/`, and list in `topLevel`: `docs/`、`tests/`、`dev/`、`README.md`、`pyproject.toml`、`.github/`.

### Unity / game client + server

See [`examples/unity-monorepo.parallel.json`](../examples/unity-monorepo.parallel.json). Points: `codePrefix` points at `Client/Assets/_Project/Code/`; split the sim layer by system (Combat / Economy / Nav / AI…); each system's `Tests/*Tests.cs` follows; `.meta` files go with the file they belong to, but **don't create `.meta` for new files** — let Unity or `G` fill them in, to avoid GUID collisions; the whole `Server/**` is one lane.

### Front/back split monorepo

```
| `I-WEB`  | `apps/web/**` |
| `I-API`  | `apps/api/**` |
| `I-SDK`  | `packages/sdk/**` (types shared by front and back); give it an interface token |
| `G`      | `packages/config/**`、root `package.json`、`pnpm-workspace.yaml` |
```

Shared packages (types, protocol) are natural hot spots: either one lane plus a token, or `G`.

### Design / review lanes (docs only)

Each design lane **only writes its own newly created file**, down to the filename:

```
| `P-W` weapon design | `dev/reviews/2026-09-02-weapon-system-fix.md` |
| `R-NAV` nav review | `dev/reviews/2026-09-02-nav-review.md` |
| `G` | …、striking status on existing `dev/reviews/*` files |
```

`G`'s `dev/reviews/*` wildcard is for striking items that have landed; the exact path beats the wildcard, so it doesn't take the design lane's file.

## Verify with `map` and `lint`

```bash
bash dev/parallel/bin/guard.sh map     # coverage survey: who has how much, any source files off the table
bash dev/parallel/bin/guard.sh lint    # the table itself: any file without a unique canonical owner
```

`map` looks at two things:

1. **Unclaimed count.** Source files should be zero; `.meta`, images, lockfiles don't count.
2. **Whether each lane's file count is reasonable.** A lane with 0 → the path is wrong (usually prefix or casing); `G` has a lot → some directory should have been split out.

`lint` must pass (exit 0). Every file it reports is "two equally specific entries cover it", i.e. that file has no unique writer. Fix: make one entry more specific (write the filename), or drop that path from the other row.

## When to change the table

- Opening a new lane / closing a lane.
- A lane keeps requesting temp grants for the same out-of-table file → assign it permanently.
- Two lanes each shipped a version of the same file → that file has no unique writer; add a row or a token.
- After a directory move (`map` will suddenly show a pile of unclaimed files).

**Only `G` changes the table.** A work lane that wants a change: send a message. After the edit, run `map` once, commit (`-- dev/parallel/协作规则.md`), `a2a send` the affected lanes.
