English | [简体中文](术语表.md)

---

# Glossary

Alphabetical. Each entry: what it is, where it lives, who owns it.

**a2a**
The broker's CLI, `dev/parallel/bin/a2a`. Subcommands `announce / poll / peek / send / acquire / release / tokens / lanes / break / card / up`. Exit codes `0/1/2/3`. `export PARALLEL_LANE` first.

**A2A (Agent-to-Agent) protocol**
Inter-agent protocol initiated by Google. The broker implements v1.0 JSON-RPC `SendMessage` and the agent-card discovery endpoint. See [Protocol](protocol.md).

**announce (heartbeat)**
`a2a announce <state> [note]`. Refreshes this lane's `lastSeen`; others use that for `likelyAwake`. `poll` does not refresh the heartbeat.

**Arbiter lane (`G`)**
The seat that is always exactly one. Maintains rules and the ownership table, writes role specs, lands conclusions in the source of truth, answers messages, issues tokens, runs integration tests, sends red lights back by ownership. Also bound by the prohibition list. See [Arbiter Manual](arbiter-manual.md).

**Autonomous task**
What the standby loop does on a timeout with no mail — something that needs nobody's reply: check new commits, read a parallel review, second-pass the deliverable, fold a short message into a file.

**Awaiting user decision (`待用户裁决`)**
The exact five characters a lane writes in the ledger's Decision Record when it's stuck and only the user can unstick it. Machines read this: roll call uses it to split blockers into "you have to act" vs "waiting on `G`". A paraphrase ("needs user confirmation") isn't recognized, and that blocker sits in the ledger waiting for an answer that never comes. See Collaboration Rules §4 and Standby Loop §3.

**Bootstrap (§0)**
The six steps after an agent in a new window gets a registered lane ID (or a short start line that contains one): read rules, read role, check the workspace, check in, create a ledger, start work. When the client supports it, it sets the session title to the lane ID first. Entry points: `AGENTS.md` and the IDE rule file.

**Broker**
`dev/parallel/bin/broker.py`. Small service on loopback. Tokens, mailbox, heartbeats. **Speed layer, not a required layer**: if it's down, everything falls back to files (§5.1). Only `G` starts it, and only one instance.

**broker-state/**
Broker state directory (gitignored): `broker-state.json` (tokens, mailboxes, lanes) and `journal.jsonl` (append-only audit log).

**Code prefix (`codePrefix`)**
`ownership.codePrefix` in `parallel.json`. Ownership-table code paths may omit it. `topLevel` lists prefixes that do not get it prepended.

**Degradation / fallback**
Broker down (`a2a` exit code 3): follow the §5.1 table back to files. One hard rule: you may not assume you hold a token.

**Delivery notes**
Last section of the ledger. `G` reads only this: what landed, files touched, tests, task-state changes, conclusions that belong in the source of truth, leftover debt.

**Escape hatch (`PARALLEL_GUARD=off`)**
Turns the pre-commit gate off. Using it means you signed "I know what I'm doing".

**Expected roster**
Who should be here at roll call: §3 ownership-table lane rows ∪ filenames in `职责/<LANE>.md`. **Does not ask the broker** — the broker only remembers lanes that checked in; a window never opened does not exist there, so "who never started" can only come from comparing this list. The two sources disagreeing is reported as "table inconsistency".

**Explicit-path commit**
`git commit -m "…" -- <paths...>`. Pathspecs after `--` commit only the named files, skipping other people's staged work in the shared index. The only valid commit form.

**Hard rules (`hardRules`)**
`[{"prefix": ".github/", "lane": "I-CI"}]` in `parallel.json`. Harder than the ownership table: blocks the Arbiter and shells with no lane ID set.

**Hot-spot files**
Files almost every lane will want to touch: source of truth, master task board, indexes, shared number tables. `G` only.

**Lane**
An AI chat window's identity in this setup, identified by a lane ID (`I-CORE`, `P-W`, `G`). One lane = one role spec + one ledger + one row in the ownership table.

**Lane ID**
String matching `laneIdPattern` (default `^(G|[A-Z]+-[A-Z0-9]+)$`). Prefix may mark a family (`P-` proposal, `R-` review, `I-` implementation). Tools don't interpret the prefix.

**Ledger**
`dev/parallel/车道/<LANE>.md`, written by that lane. Plan, decision record, blockers, delivery notes. The only place anyone else can see your progress.

**likelyAwake**
Field in `a2a lanes`: heartbeat within `awakeSeconds` (default 120). False → don't do a blocking rendezvous; drop mail and move on.

**Message file**
`dev/parallel/消息/<YYYY-MM-DD>-<from>-致-<to>-<topic>.md`. Sender in the filename, so names never collide. For things someone might still read in three days. Format: `消息/README.md`.

**Ownership gate**
`guard.sh` + `ownership.py`. Installed as a `pre-commit` hook, compares this commit's paths to the ownership table, blocks out-of-bounds and names the owner. Fail-open. Escape hatch `PARALLEL_GUARD=off`.

**Ownership table**
Markdown table in `协作规则.md` §3: lane ID → exclusive write paths. `G` alone maintains it. The gate parses it. See [Ownership Guide](ownership-guide.md).

**parallel.json**
Project config. Default `dev/parallel/parallel.json`. All keys: [Integration Spec](integration-spec.md).

**PARALLEL_LANE / PARALLEL_BROKER / PARALLEL_GUARD / PARALLEL_CONFIG**
Four env vars: lane ID (required), override broker URL, `off` disables the gate, override config path.

**peek / poll**
`poll` claims mailbox messages (can long-poll). `a2a` acks and deletes on read; un-acked is redelivered after `ackSeconds`. `peek` looks, doesn't take.

**Reply section**
Section the target lane appends at the end of a message file. After that, that file's writer is temporarily the target lane.

**Role spec**
`dev/parallel/职责/<LANE>.md`, written by `G`, read by the lane. Goals, definition of done, prerequisites, exclusive writes, cross-lane, special notes. Example: [role I-OVEN](examples/role-I-OVEN.md).

**Roster (roll call)**
Expected vs actual: `guard.sh roster` (`G` each round, `--write` into `broker-state/点名.md`) and `bin/status` (humans, right now) are the same check. Split into "you have to act" (window never started / stalled / ledger says `待用户裁决`) and "`G` handles it". Exit code answers **whether to bother the user**, not whether anything is abnormal. See [Status Guide](status-guide.md).

**Source of truth**
The project's official design docs. Only `G` writes them. Lane conclusions go in through `G`.

**Standby loop**
After delivery, don't end the turn: `announce` → `poll 90` → handle / autonomous task → back to `announce`, until the user says stop. Script at `dev/parallel/待命循环.md` can be `@`'d to an agent.

**Status (`bin/status`)**
Entry point for **humans**: `bash dev/parallel/bin/status` (`--watch` to keep watching, `-C` to name the repo, `--json` for scripts). Same verdict as `G`'s roll call; difference is freshness — `点名.md` is what `G` saw last round, `status` is now. See [Status Guide](status-guide.md).

**Temporary grant (§3.1)**
When an out-of-table file is broken: ask `G` with a message file, `G` writes approval, that file belongs to the requester for this change. Criterion: is the requester already the writer of the mechanism that broke it.

**Token**
Exclusive lock. Covers things that tear the repo if two people edit them (hash encoding rules, shared data structures, source of truth). Names in `parallel.json` `tokens`. `a2a acquire / release`. FIFO. Default lease 2 hours.

**Verification command (`verifyCommand`)**
The project's own read-only check in `parallel.json`. `guard.sh verify` = gate check + this. Should be sub-second and safe to run concurrently.

**Wide commit**
A commit touching ≥ `wideThreshold` lanes (default 3). Blocked regardless of ownership. `G` too.
