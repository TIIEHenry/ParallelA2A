English | [简体中文](接入规范.md)

---

# Integration spec

A project has integrated ParallelA2A when it meets the "must" items in this doc. Skip a "should" and the mechanism still runs, but you reopen a known pitfall.

## What the integrator must do

| # | Item | Who | How to check |
| --- | --- | --- | --- |
| M1 | Run `init.py`, get `<laneDir>/{parallel.json, 协作规则.md, 待命循环.md, 职责/, 车道/, 消息/, bin/}` | Integrator | Files exist |
| M2 | Fill `协作规则.md` §3 ownership table: one row per lane, **every file has a unique canonical owner**, shape the gate can parse (see below) | Arbiter | `guard.sh lint` passes; `guard.sh selftest` all green |
| M3 | Every **human-written source file** lands in some row, or is listed on the "unowned" row | Arbiter | `guard.sh map` reports `源文件零遗漏` |
| M4 | One `职责/<LANE>.md` per lane, registered in `职责/总表.md` | Arbiter | Files exist |
| M5 | Repo-root `AGENTS.md` contains the bootstrap snippet; the IDE rule file is installed (`.cursor/rules/parallel-lane-bootstrap.mdc`); both start from a registered lane ID or a short start line, and set the session title to the lane ID when the client can | `init.py` (automatic) | Contains the strings `ParallelA2A` and `会话标题精确设为车道号` |
| M6 | `guard.sh install-hook` is installed in the directory git actually runs hooks from (`git rev-parse --git-path hooks`, default `.git/hooks/`; if `core.hooksPath` is set, that directory) | Arbiter | `"$(git rev-parse --git-path hooks)/pre-commit"` contains `ParallelA2A` |
| M7 | `parallel.json` `tokens` matches the §5 token table in the collaboration rules | Arbiter | Human read |
| M8 | At commit time the shell has `export PARALLEL_LANE=<LANE>` | Each lane | Collaboration rules §0 step 4 |
| M9 | Ownership-table and `parallel.json` changes take effect on the gate **after they are committed**; after integration, commit them first, then let lanes start | Arbiter | `git status` clean after changing the table |
| M10 | `parallel.json` **must be in the repo**, not left in the working tree or gitignored | Arbiter | `git ls-files <laneDir>/parallel.json` prints something |

## What the integrator should do

| # | Item | If you don't |
| --- | --- | --- |
| S1 | `parallel.json` `verifyCommand` points at a **read-only check that finishes in seconds and can run concurrently** | No shared check baseline; or some lane adds a compile step and drags everyone |
| S2 | A test script with artifact isolation (put build output in a private dir with `--artifacts-path` or similar), written into `职责/总表.md` | Two lanes running tests fight over artifacts; otherwise tests can only belong to the Arbiter |
| S3 | Hot-spot files (master task board, indexes, source of truth) only on the Arbiter row | Multi-writer collision |
| S4 | CI config, lockfiles, `.gitignore` locked to one lane with `ownership.hardRules` | A wide commit wraps a workflow into main |
| S5 | When code sits under a prefix, set `ownership.codePrefix` + `ownership.topLevel` and omit the prefix in the table | Every row writes a long prefix; readability only — correctness is unaffected |
| S6 | `CLAUDE.md -> AGENTS.md` symlink | Claude Code never finds the bootstrap |
| S7 | Pick a tier per seat by speed / quality / cost, fill the "Model" column of `职责/总表.md` (see [Model allocation](model-allocation.md)) | Everyone on the same tier: either `G` (the bottleneck that is always 1) holds everyone, or the bill is multiplied by the lane count and the bottleneck didn't move; a lane that doesn't follow instructions in a shared directory is overwriting someone else |

## Parseable shape of the ownership table

The gate only looks at rows in `协作规则.md` that match this shape:

```
| `LANE_ID` optional prose | `path1`、`path2/**`、`dir/{A,B}.cs`、prose is fine too |
```

- First-column backticks must match `parallel.json` `laneIdPattern` (default `^(G|[A-Z]+-[A-Z0-9]+)$`). Other tables (the token table) don't match, so they aren't treated as ownership rows.
- In the second column, every backtick-wrapped fragment that **contains no space** is a path entry; ones with spaces (`striking status on existing files`) are prose and ignored.
- Entry syntax: `fnmatch` wildcards (`*` crosses `/`, so `Tools/**` and `Tools/*` are equivalent), brace expansion, same-directory shorthand (`Dir/A.cs`、`B.cs` → `B.cs` inherits `Dir/`).
- When `codePrefix` is non-empty, entries that don't start with any `topLevel` get the prefix. `topLevel` should list every top-level directory and file under the repo root that is **not** inside `codePrefix`.
- Each lane implicitly owns `<laneDir>/车道/<LANE>.md`, `<laneDir>/消息/*-<LANE>-致-*`, and `<laneDir>/消息/*-致-<LANE>-*` (the reply section). Don't write those into the table.

On a multi-hit, take the **most specific**: fewer wildcards win; if equally few, the longer one. So the Arbiter row can say `dev/reviews/*` (for striking), and a design lane's exact filename still belongs to the design lane.

**Overlap is allowed. Ambiguity is not.** The only allowed overlap is exact path beating wildcard: that file's canonical owner is unique, and the gate judges **every lane** by it — the wildcard side cannot commit a file that specifically belongs to someone else. Not allowed: equal-specificity multi-hits (two wildcards covering the same file). Then who the writer is cannot be decided mechanically; `guard.sh lint` reports them one by one and exits non-zero, which fits CI.

`guard.sh lint` enumerates **actual files** (tracked + unignored untracked). It does not compute wildcard intersections: two wildcards whose literal intersection is non-empty but that never hit the same real file would only be noise if reported.

## Every `parallel.json` key

The file has two sections (`schemaVersion: 2`; this is the shape `init.py` renders):

```json
{
  "schemaVersion": 2,
  "policy":  { "project": …, "laneDir": …, "rulesFile": …, "arbiterLane": …, "laneIdPattern": …, "ownership": { … } },
  "runtime": { "tokens": …, "verifyCommand": …, "broker": { … } }
}
```

- **`policy` is permission input**: changing any of it changes what the gate decides, so the gate, `a2a brief`, and `roster` only accept the copy **already committed in HEAD** (workspace edits that aren't committed: they say so, and use HEAD). Together with the ownership table and `grants.json`, this is the "policy anchor" in [Design principles](design-principles.md) §9.
- **`runtime` is run parameters**: change the port, add a token — reading the workspace is enough; no need to commit first.
- A key in the wrong section is rejected: extra keys at the top of a v2 file, a run parameter inside `policy` or the reverse — the gate **blocks** (not fail-open). A permission field written at the top level would be ignored entirely, and the gate would silently judge by defaults, which is worse than blocking. A `schemaVersion` newer than the tools support also blocks, telling you to upgrade the tools rather than degrade the anchor.
- The old v1 flat format (no `schemaVersion`, every key at the top) is still accepted, same semantics. Once you have `policy` / `runtime` sections you must have `"schemaVersion": 2`. The two shapes cannot mix.

| Key | Section | Default | Meaning |
| --- | --- | --- | --- |
| `project` | policy | directory name | Project name. Goes into the agent card and `/status`; every `a2a` request carries it, and the broker rejects requests from another project that connected by mistake |
| `laneDir` | policy | `dev/parallel` | Lane directory, relative to repo root. The three subdirectory names `职责/`、`车道/`、`消息/` are fixed |
| `rulesFile` | policy | `协作规则.md` | File that holds the ownership table, relative to `laneDir` |
| `arbiterLane` | policy | `G` | Arbiter lane ID. Can `break` tokens; per-file out-of-bounds is a warning only for it |
| `laneIdPattern` | policy | `^(G\|[A-Z]+-[A-Z0-9]+)$` | Lane-ID shape; the gate uses it to filter ownership rows |
| `ownership.codePrefix` | policy | `""` | Code prefix omitted from the ownership table |
| `ownership.topLevel` | policy | `[]` | Prefixes that do not get `codePrefix` prepended |
| `ownership.hardRules` | policy | `[]` | `[{"prefix": ".github/", "lane": "I-CI"}]`: harder than the table; blocks the Arbiter and shells with no lane set |
| `ownership.wideThreshold` | policy | `3` | A commit spanning this many lanes is blocked |
| `ownership.arbiterPerFileBlocks` | policy | `false` | `true` → the Arbiter is also blocked on per-file out-of-bounds |
| `ownership.sourceSuffixes` | policy | common source suffixes | Coverage survey treats only these suffixes as "human-written source files" |
| `tokens` | runtime | `["StructuralToken","DocToken"]` | Token names. Changing them requires a broker restart |
| `verifyCommand` | runtime | `""` | Command `guard.sh verify` runs at the repo root with `bash -c` |
| `broker.host` / `port` | runtime | `127.0.0.1` / `init.py` hashes the project name into 8700–8999 | Bind loopback only. **One port per project**; if two projects on the same machine collide, the broker rejects the other project's requests by `project`, but reject ≠ usable |
| `broker.leaseSeconds` | runtime | `7200` | Token lease |
| `broker.maxWaitSeconds` | runtime | `300` | Hard cap on one long-poll / queue wait |
| `broker.defaultBlockingWait` | runtime | `30` | Wait when A2A `returnImmediately=false` and no `waitSeconds` |
| `broker.awakeSeconds` | runtime | `120` | Heartbeat this recent counts as `likelyAwake` |
| `broker.stateDir` | runtime | `<laneDir>/broker-state` | State and audit journal directory; gitignore it |

Env vars: `PARALLEL_LANE` (lane ID), `PARALLEL_BROKER` (override broker address), `PARALLEL_GUARD=off` (turn the gate off), `PARALLEL_CONFIG` (override config path — **only for `a2a` / `broker.py` / `lint` / `map`; the gate commands `hook` / `review` ignore it**: a lane could point it at any file it is allowed to commit, e.g. a config in the ledger with `"arbiterLane": "<itself>"`, which is self-appointing as Arbiter. A config in a non-default location is pinned by `install-hook` into `git config parallel.config`; the gate reads the pinned copy from HEAD).

**If `parallel.json` is never committed, gate parameters stay untrustworthy.** The gate reads `policy` from HEAD. If HEAD has none, it falls back to the workspace and prints "integration only" — that's a window for the integration process, not a state to stay in. `link` mode only turns `bin/` into a symlink; `parallel.json` still has to go in the repo. A project that gitignores the whole lane directory is stuck in that window forever: `hardRules`, `wideThreshold`, `arbiterLane` all become locally editable by any lane. Don't ignore that warning.

**Moving from v1 flat to v2**: not required; v1 still works. To move, have the Arbiter run this in the repo, then commit that file the usual way:

```bash
python3 - <<'PY'
import json, pathlib, sys
sys.path.insert(0, "dev/parallel/bin")          # lane directory: use your laneDir
import pa_config
p = pathlib.Path("dev/parallel/parallel.json")
p.write_text(json.dumps(pa_config.split_schema(json.loads(p.read_text())), ensure_ascii=False, indent=2) + "\n")
PY
```

## Lane ID naming suggestions

Default shape is "uppercase-letter prefix, hyphen, uppercase letters and digits"; the Arbiter is a single letter. Suggested prefix families: `P-*` proposal (only writes its own proposal file), `R-*` review (only writes its own review file), `S-*` spec drafts, `I-*` implementation (edits code). The prefix itself means nothing to the tools; it's so a human can see at a glance whether this lane will edit code. Change `laneIdPattern` to change the shape, but note that message filenames `<date>-<from>-致-<to>-<topic>.md` use `-` as separators. A `-` inside a lane ID doesn't cause ambiguity (the gate matches the full lane ID), but don't put lane-ID-shaped fragments in the topic.

## Upgrading this library

`copy` mode: re-run `init.py <repo root>` (no `--force`). Tool files (`bin/`) are overwritten; template products (collaboration rules, role specs, etc.) are kept because they already exist. `bin/VERSION` records the source version.

`link` mode: updating this library takes effect everywhere; run `guard.sh selftest` to confirm.
