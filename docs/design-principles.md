English | [简体中文](设计原理.md)

---

# Design Principles: Why this shape

This mechanism wasn't designed then implemented; it converged in hard practice: a dozen AI windows working at once, a dozen accidents in two days. Every rule has a real accident behind it. Recorded as Problem → Choice → rejected alternative, so you can tell which you can change and which you can't. Diagrams live in [Architecture](architecture.md): §1 overall and §2 channel layers map to sections 4–5 here, §4 commit path to section 3, §5 lifecycle to section 6. Section 9 writes out the three-layer model (authority / runtime / settled) from comparing the core with agentchat. That is the basis for which install steps can go dynamic later.

## 1 Why one folder, one branch

**Alternative**: One git worktree or one branch per window, merge at the end.

**Why we didn't pick it**: Agent work units are small and frequent. A dozen windows each commit several times an hour; under branches the Arbiter does dozens of merges, and agent-written merge-conflict resolution is the least reliable step in this flow. More important is **instant cross-window collaboration**: A just named a field, B needs it in ten minutes. On branches B waits for a merge before it's visible; in a shared directory B reads A's file.

**Cost**: No git-conflict safety net. Two windows writing the same file overwrite on the spot, so the ownership table has to be a hard constraint, and you need a mechanical gate.

**When people still want worktrees, where that lives**: In `agentchat/`. Don't open a separate copy of the core. The core's three mechanisms all assume one directory, one index: the ownership gate exists because a `commit` on a shared index takes other people's staged work with it; the ownership table is a hard constraint because there's no git-conflict safety net; `消息/` and ledgers live in the repo because everyone is looking at the same directory. Switch to one worktree per window and the first two problems go away (git conflicts are the safety net again); the third breaks (files land on separate branches, invisible until merge). `pa_config` finds the repo root with `git rev-parse --show-toplevel`, which would resolve to each worktree's own root. 80% of a copy would be solving problems worktree mode doesn't have. What worktree mode actually needs — members joining live, atomic task claim, state outside any worktree, one host accountable to the human — agentchat already has. What's missing is one field ("worktree is an exclusive resource") and one gate ("don't land in the human's main worktree"). See [agentchat README](../agentchat/README.md#variant--one-worktree-each-own-branch-optional). The two are layered: agentchat schedules worktrees at coarse grain; when several windows really do write together inside one worktree, run the core in that worktree.

## 2 Ownership table: one writer per file

**Problem**: In a shared directory, "be careful, don't touch theirs" doesn't work — an agent has no concept of "someone else's" unless you tell it.

**Choice**: A Markdown table, one row per lane, path wildcards. Arbiter lane alone maintains it. `ownership.py` parses the table — **parses it, doesn't copy it**. A copy drifts. A drifted gate lets the real accident through.

**Accident**:
- The table listed only "files this wave will touch", and the rule was "everything outside is forbidden". Known bugs in existing code had no owner who could fix them. Four lanes hit the same wall. → Added §3.1 "request a temporary grant for a file outside the table".
- Consecutive files in the same directory omitted the directory (`Dir/A.cs`, `B.cs`). The gate treated `B.cs` as a repo-root file, so the owner of `B.cs` got blocked. → Directory inheritance in `normalize()`.
- The Arbiter row had a `dev/reviews/*` wildcard (for closing out existing review files). It swallowed every design-lane proposal. → `owner_of()` takes the most specific match: exact path beats wildcard.

## 3 Shared git index: why a hook, not just discipline

**Problem**: Every window shares one `.git/index`. B does `git add` on its own file then `git commit`. Git commits the **whole index** — whatever A staged a few seconds ago goes with it. Happened at least five times in the first two days. Four lanes reported it independently. The lane that got swept became the suspect (the commit message followed the swept content).

**Choice**:
- Discipline: the only valid commit is `git commit -m "…" -- <explicit paths>`. Pathspecs after `--` make git build a temporary index with only those paths. Other people's staged work is left alone.
- Mechanical: the `pre-commit` hook runs the ownership gate. At hook time `git diff --cached` sees that temporary index. Out of bounds → block, name the owner.
- The hook can judge exactly only when the shell has `PARALLEL_LANE` set. Unset, it falls back to "how many lanes does this span" — a commit that spans multiple lanes almost always means it swept someone else's work.
- Escape hatch `PARALLEL_GUARD=off`: a gate that locks people out with nobody who can open it is worse than no gate.
- **Fail-open**: if the gate itself dies (no python, table format changed), let the commit through and alarm. Never lock everyone out.

**Accident**:
- The gate used to sit after the "no lane set" branch, so leaving the variable unset skipped the hardest rule (CI config, only `I-CI` may change). → Hard rules run before every branch.
- Census (`map`) used a wrong sentinel and always reported "zero missing". An always-green check is worse than none. → The gate needs a self-test (`selftest.sh`), run in a temporary repo, never touching the real index. Fixtures have to be **real**: a synthetic index can't produce a rename; a config that's always well-formed never exercises gate-crash behavior. This round, four "implementation contradicts the claim" bugs all slipped through a 100%-passing self-test. Same cause: the fixture shape made those cases unwritable.
- Span ≥3 lanes → block, **Arbiter lane included** — the Arbiter asked for this: "I'd rather GUARD=off myself and cross it explicitly." Out-of-bounds depends on the table parsing correctly; prose in the table doesn't parse. Span doesn't depend on that.

## 4 File protocol: cross-lane work goes through files, and you don't wait

**Problem**: A needs a decision from B. In a chat window, A cannot "ask" B.

**Choice**:
- Messages are files: `消息/<date>-<from>-致-<to>-<topic>.md`. Sender lane in the filename ⇒ never collides. Replies append to the same file; the writer is temporarily the lane being asked.
- The ledger is the only place other people can see a lane. Tick it every completed step.
- **Don't wait.** Where you depend on someone else, proceed on what's already documented, mark the dependency. A dozen windows waiting on each other is a full deadlock. That is the one behavior this setup will not accept.

**Accident**: Early on, several lanes each wrote the same "coding-rules version 9 → 10" bump in their own proposals. Nobody held the merge table. The damage wasn't extra version bumps; it was **same number, different code**. → Hot-spot decisions have one registry, Arbiter lane maintains it, one lane lands it. The pattern is general: **anything several lanes will want to change gets either one writer or a token.**

## 5 Broker: acceleration layer, not a required layer

**Problem**: The file protocol has a real race — two lanes request the same token at once, each writes its own request file, git reports no conflict, both think they have it. Second problem is delay: under files, "B named the field" waits until A next scans the directory.

**Choice**: An A2A v1.0 JSON-RPC endpoint that only listens on `127.0.0.1`, stdlib only, three jobs:
- **Atomic token arbitration**: one `Condition` lock, FIFO queue, one winner at a time. Leases (default 2 hours), reclaimed on expiry — the holder's window may already be closed. The other side of a lease is "a live holder can also lose the token in silence", so tokens named in a heartbeat get renewed; delivered/standby states do not (0.2.1).
- **Persistent mailbox**: `send` drops and leaves; `poll` long-polls, wakes the moment mail arrives. Delivery is claim → ack: `poll` claims, ack deletes, no ack → redeliver; append-only `journal.jsonl` keeps the full log. 0.1.x deleted on read; if the client dropped at the return moment the message was a journal line and nothing else. Review found that was at-most-once delivery, which didn't match the "it doesn't actually disappear" claim written here. 0.2.1 fixed that.
- **Heartbeat**: `announce` refreshes `lastSeen`; `lanes` gives `likelyAwake`. **Check if they're awake before you block** — if they're asleep, waiting is wasted; drop it in the mailbox and go.

**Why A2A instead of custom HTTP**: Agent card + `SendMessage` + `Task` is a shape that already exists; any A2A client can attach. The broker implements one method, `SendMessage`, and fans out ten skills on DataPart `type` — enough, and within the spec.

**Why it has to degrade when it's down**: The broker is one process, no auth, localhost. If it dies, 13 windows cannot stop. Every capability has a file equivalent (the table in `协作规则` §5.1). Exit code `3` triggers fallback. **One hard rule during fallback: you may not assume you hold a token** — only written approval from the Arbiter lane counts as holding it. Prefer one round late over double-issue.

**Accident**:
- `poll` is consuming. A lane piped the output and only looked at the subject; the body vanished with no error. → Rule: write it to disk whole, then filter. This repo also added `peek` (look, don't take). 0.2.1 claim → ack fixed a different path (disconnect before the response reached the client). **It does not fix this one**: a small payload fits in the pipe buffer in one `write`; `head` closes the read end; the kernel drops the rest; the writer never knows. So "write it to disk whole, then filter" is still the only defense. `poll --no-ack` is for people who need to control when ack happens.
- `a2a send G "subject" "body with \`P-W\`"`: backticks inside double quotes are command substitution in bash. `P-W` became the empty string. The broker still replied "delivered". → Single-quote the body.
- `poll` does not refresh the heartbeat; only `announce` does. A lane that only `poll`s for a long time looks asleep to everyone else. → Each round: `announce` first, then `poll`.
- Long-poll at 240 seconds got interrupted by the terminal tool. 90 seconds held in practice. → 90 per call; loop if you need longer.

## 6 Standby loop: from "deliver and go offline" to half-resident

**Problem**: The agent writes delivery notes and ends the turn. Mail that arrives after (cross-checks, send-backs, rule changes) sits in the mailbox until a human wakes the window — the mechanism's instant path drops to zero at delivery.

**Choice**: After delivery, don't end the turn. Loop `announce` → `poll 90` → handle mail or do one autonomous task → back to `announce`, until the user explicitly says stop.

**Hard part**: Agents really want to "report in". Any text to the user ends the turn. So `待命循环.md` is a runbook you can `@` at an agent, all of it fighting that habit: "first action is a tool call", "what you want to say goes in the ledger", "before you output text, ask whether the user said stop". Set the terminal tool's block budget 10 seconds above the wait; otherwise the command is moved to the background and the agent thinks it already returned.

## 7 Arbiter lane is always one

**Problem**: Source of truth and hot-spot files — almost every lane will want to touch them.

**Choice**: One seat may write them. Lanes produce proposals; the Arbiter lane lands them one by one. Test red lights go back to the owning lane by the file that failed — **the Arbiter lane does not change other people's code**. In a shared directory, the moment it edits a file, that lane's next write overwrites it. Both sides wasted the work.

**Cost**: The Arbiter lane is a bottleneck. Mitigation: it only does four things — land, arbitrate, run tests, write status back. Everything else is pushed to lanes.

**It's also the only seat that can notice who didn't show.** The broker's `lane.lane.list` lists lanes that have `announce`d — a window never opened, or one that didn't finish bootstrap, **does not appear at all**. Not "offline". The broker cannot judge this. You need an expected roster to compare against. Letting the Arbiter lane keep that list from memory is §2's "copy it, then it drifts". So `guard.sh roster` takes the expected list from two things you **already have to maintain**: lane rows in the §3 ownership table, and filenames in `职责/<lane-id>.md`. The two disagreeing is itself a reportable fault — a lane with a role spec and no ownership row gets blocked on every commit.

**Reporting and not ending the turn contradict each other, so two paths.** "Window never started" only the user can fix (only they can open a window). The Arbiter lane is the user's only conversation partner; the moment it speaks, this turn ends (same constraint as §6). The fix is not silence. Split the grades: the routine roll call overwrites `broker-state/点名.md` — the user can look any time, the Arbiter lane says nothing. Only three kinds are worth a turn: window never started / window stalled / ledger says `待用户裁决`. And **finish this round's work, then say it once** — reporting as you find things means this round gets nothing done. `roster`'s exit code *is* that criterion (`1` bother the user, `0` don't), not "is anything abnormal".

When it can't reach the broker it **does not report "everyone's here"**: the actual-present list exists only on the broker, with no file equivalent. A false green here costs exactly "the window that never started stays unnoticed" — same shape as §3's "census always reports zero missing".

## 8 What can change / what can't

**What integrators can change**: Lane directory names, Arbiter lane ID, token list, lane-ID shape, path prefixes, hard rules, span threshold, verify command, seconds per wait, model allocation (how you set it by speed / quality / cost: [Model allocation](model-allocation.md)). All of that lives in `parallel.json` or the tables in the collaboration rules.

**Change these and things break**:
- One writer per file (change to "be careful" → overwrite).
- Commits must carry `-- <paths>` (change to "just add your own" → shared index takes theirs with it).
- Don't block waiting on someone else (change to "waiting a bit is fine" → deadlock).
- When the broker is down, you may not assume you hold a token (change to "just start" → double-issue).
- Ownership gate must fail-open and have an escape hatch (change to hard-block → everyone locked out).
- Ownership table is parsed, not copied (copy it → drift → lets the real accident through).

## 9 Three-layer model: what must be in HEAD, what can be generated at runtime, what gets settled into git on purpose

**Problem**: The core looks "heavy", agentchat looks "light". The obvious reading is "one installs, one doesn't". That mixes two different things and isn't accurate enough. Some of the core's install steps are what the mechanism actually requires; some were just written down hard in the first implementation. And agentchat's "zero install" isn't free — what it lacks is exactly what the core paid for with install. Line the two up and you get three layers:

| Layer | What it is | Core | agentchat |
| --- | --- | --- | --- |
| **Authority** | Inputs the gate judges on. Must be in HEAD, **keep it small** | A committed policy anchor: the permission fields in `parallel.json` (Arbiter lane, rules file path, lane-ID shape, `ownership.*`, hard rules, span threshold) + that file's §3 ownership table + `grants.json` | None. It has no mechanical protection for "who may change what". That's on purpose. |
| **Runtime** | State while the process is alive. Can be generated dynamically; stays out of git | Token holds, wait queues, lane heartbeats, mailboxes, event stream (`broker-state/`, already gitignored) | Rooms, members, message streams, task board (`~/.agentchat/`) |
| **Settled** | The part of runtime results someone will still read in three days, **selectively** promoted into git | Ledgers, message files, delivery notes — already in the repo | `transcript` — currently a manual redirect |

**The core has only two things it cannot skip**, both in the authority layer:

1. **A committed policy anchor in the repo.** Not just the ownership table: from 0.1.1 the gate reads `parallel.json` and the ownership table from HEAD together. Arbiter lane ID, rules path, hard rules, thresholds are all permission inputs; change any of them and the judgment changes, so they move with the table, same source, same cadence. Conversely, broker port, lease seconds, batching seconds, verify command in `parallel.json` are runtime parameters — they shouldn't require G to commit before you can change them. So the file has two sections (`schemaVersion: 2`): `policy` is permission fields; the gate and readers only trust that section in HEAD. `runtime` is read from the working tree. A key in the wrong section, or an anchor whose `schemaVersion` is newer than the tool, is blocked as "policy invalid" — a permission field written at the top level would be ignored entirely and the gate would silently judge on defaults, which is worse than blocking; an anchor newer than the tool may contain permission fields this tool doesn't know. The v1 flat format is still accepted.
2. **Commits in this repo must go through the ownership gate.** That's the mechanism. Copying a file into `.git/hooks` is one implementation; a global hook dispatcher that runs only when it finds a policy anchor is another. The implementation can change. "This repo explicitly turned the gate on" cannot.

The rest of the install steps — token list pre-written into config, a role spec required before a lane can start, G starting the broker by hand, copying tools into every repo — are runtime layer. In principle they can be created on use, like agentchat. Each has a boundary:

- **Dynamic tokens** cannot live in memory only: on restore the broker filters undeclared tokens against the static list, and wait queues are pre-built from that list. Both have to switch to a persisted registry. Also stop typos from creating two locks (normalize names, edit-distance against registered names, first use needs a reason and goes into the event stream). The static list degrades to a "recommended catalog"; unknown names are allowed, with a warning.
- **Dynamic lane start** must register against **the ownership row in HEAD**, not whether a role spec exists. There was already a drift: the gate reads HEAD, `a2a brief` and `roster` read the working tree — G edited the table in the working tree, hadn't committed, `brief` told the lane "you can edit this", commit got blocked. The fix is not "make each reader use HEAD". It's one shared "read the authority version" function used by every reader — ownership table via `pa_config.authority_text` (`git status` for the diff, so working-tree delete and staged-but-uncommitted both surface), config via `pa_config.load_authority` (permission fields in `POLICY_KEYS` from HEAD, runtime parameters from the working tree; changing only the ownership table is not enough: where `rulesFile` points, who `laneIdPattern` accepts, who `arbiterLane` is, all come from this). Gate (`ownership.py`), `brief`, `roster` all use these two functions now. "HEAD is authority" is written once, in `pa_config`. Same family of bug: `install-hook` used to hardcode `.git/hooks`. If the user set `core.hooksPath`, git never looks in that directory — install reported success, the gate never ran. Now it installs at `git rev-parse --git-path hooks`. The criterion is **the scope of `core.hooksPath`**, not whether the directory sits in the repo: local / worktree is this repo's own decision, install wherever it points; global / system relative paths resolve per repo, install into that repo's corresponding directory; global / system absolute paths are shared by every repo on the machine — refuse, and give two ways out.
- **Broker autostart** should only try when the connection is refused (curl exit 7). Timeout and a bad response mean the broker is alive but unhealthy; starting another copy only hits `broker.lock`. Whoever loses the lock waits briefly for the winner to start listening, then checks the project name again. An autostarted broker does not turn on the admin token — the whole point of that token is an extra door on the path an agent can reason itself to `break`, and after autostart, wherever you put the value, every agent under the same Unix user can read it. `/status` marks `autostarted`. If G wants it on, G restarts with the env var.
- **Global install** (tools on PATH, skills in the user-level skills directory, repo keeps only the anchor) is worth doing, but the anchor needs `schemaVersion` and the tool needs a compatibility check. Otherwise one global upgrade changes gate semantics with no commit in any repo. Version mismatch is "policy invalid" — block, not fail-open (0.1.1 already does this for `grants.json` `version`). Keep `copy` mode as the reproducible option; `VERSION` records the source repo's commit.

**What agentchat actually lacks** lands in the other two layers:

- **An optional repo anchor** (authority layer, smallest form). Rooms all live under `~/.agentchat/`. `join` without a room name "picks the only open room" — two projects meeting on the same machine pick the wrong one. On `create`, record the normalized `git rev-parse --git-common-dir` (not `--show-toplevel`, or different worktrees of the same repo look like different projects). `join` prefers the current repo's room; if the current directory is in a repo and there's no matching room, error, don't fall back to global. Optionally a `.agentchat.md` at the repo root (frontmatter for machine fields, size-capped, mark the source on output) so the project's own discipline has an entry point.
- **An explicit, controlled settle path.** Auto-writing the minutes into the repo on `close` is wrong: it dirties the human's main worktree, trips the core's ownership gate, and puts sensitive content from the full discussion into git. The right shape is an explicit `agentchat archive`. Archive path comes from the repo anchor, not agentchat deciding on its own (in a repo with the core installed, that path must belong to some lane, or the host's commit gets blocked). Default: conclusions and the task board only. Full transcript on explicit request. A room bound to a repo reminds hard on `close`, but does not write in silence.

**What not to borrow**: agentchat does not take a broker, a config file, or a daemon. The core does not take speech quotas or a task board (lanes are working, not discussing; assignment goes through role specs and wave tables — files that go into git). The core's monotonic clock doesn't apply to agentchat (each command is a new process; across processes you only have wall clock).

In one sentence: **What makes the core actually heavy is a committed policy anchor in the repo, and commits going through the gate. Everything else at runtime can go dynamic. What agentchat actually lacks is an optional repo anchor, and an explicit, controlled path that promotes runtime conclusions into git.**
