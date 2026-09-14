English | [简体中文](README_zh.md)

---

# ParallelA2A · Parallel collaboration for multiple AI windows sharing one repository

> First time here? Start with the [plain-English version](docs/plain-english.md) — it walks through the whole setup with a shared-kitchen analogy, no jargon.

Let a dozen AI coding windows (Cursor, Claude Code, or any agent that reads `AGENTS.md`) **work in the same folder, on the same branch, at the same time** without overwriting each other. No worktrees, no branches, no merges — it relies on three things:

1. **Ownership table**: one file, one writer. Write scopes live in a Markdown table the tools can parse.
2. **File protocol**: everything across windows goes through files stamped with a lane ID (role specs, ledgers, messages). Filenames are unique so they never collide; nobody is allowed to block waiting on anyone else.
3. **Broker** (optional speed layer): an A2A v1.0 endpoint on loopback (`127.0.0.1`). It handles the three things the file protocol does poorly — atomic token arbitration, durable mailboxes, bounded rendezvous. If it's unreachable, everything falls back to files; no work depends on it.

Plus an **ownership gate** installed as a `pre-commit` hook: share a working directory and you share `.git/index`. Files someone else `git add`ed ride along on your `git commit`. At commit time the gate checks the ownership table, blocks anything out of bounds, and names the owner.

Distilled from a high-intensity run with a dozen lanes working at once; every pit that run hit became a rule (see [Design Principles](docs/design-principles.md)).

```mermaid
flowchart LR
    subgraph win["AI windows × N (each sets PARALLEL_LANE)"]
        G["G Arbiter"]
        A["I-CORE"]
        B["I-UI"]
        C["P-W …"]
    end
    subgraph repo["One repo root · one branch"]
        F["File protocol<br/>Rules §3 ownership table<br/>Roles / ledgers / messages"]
        H["pre-commit ownership gate<br/>Parses the table · blocks out-of-bounds"]
    end
    K["Broker (optional speed layer)<br/>127.0.0.1 · A2A v1.0<br/>Tokens · mailbox · heartbeats"]
    win -- "Read rules / write own paths" --> F
    win -- "git commit -- <paths>" --> H
    H -- "Parse" --> F
    win -. "a2a announce/poll/send/acquire" .-> K
    G -- "Starts exactly one" --> K
```

Dashed lines are optional: remove the broker and what's left is the full protocol. More diagrams (message timing, commit path, lane lifecycle, fallback) in [Architecture](docs/architecture.md).

> **Just want a few windows to discuss a problem, or split a few tasks?** Use standalone [`agentchat/`](agentchat/README.md): one zero-dependency file (`python3 agentchat/agentchat.py install`). In any window, say "Create a room with agentchat to discuss X". Invited windows run one `join`; the output includes the rest of the instructions. Rooms give each person a message quota so discussion can't run forever (no time limit by default; an optional hard deadline), plus an atomic task board for when windows reply at different speeds. No dependency on anything below.
>
> **Want each window in its own git worktree, each on its own branch, merge later?** That's also agentchat, not this repo's main mechanism: add `--worktree <path>` to a task and that directory is exclusive. Paths that land in your main worktree are rejected (see [agentchat README · one worktree each](agentchat/README.md#variant--one-worktree-each-own-branch-optional)). This repo's main mechanism solves shared-directory work with **no git-conflict safety net**. In worktree mode, git conflicts themselves are the safety net, so the ownership table and gate are useless there — which is why the main mechanism doesn't get a worktree copy. See [Design Principles §1](docs/design-principles.md#1-why-share-one-folder-and-one-branch).

## Plug it into a project (three steps)

`<ParallelA2A>` is this repo's root (where this README lives).

```bash
# 1. One command into the target repo (default lane dir: dev/parallel, arbiter: G)
python3 <ParallelA2A>/bin/init.py /path/to/your-repo \
    --project YourProject \
    --tokens "StructuralToken,DocToken" \
    --verify "bash tools/check.sh"        # your project's own read-only check; optional

# 2. Fill three tables (Arbiter lane does this): dev/parallel/协作规则.md
#    §3 ownership table, §5 token table, §9 wave table;
#    one dev/parallel/职责/<LANE>.md per lane.

# 3. Self-test, install the hook, start
bash dev/parallel/bin/guard.sh selftest && python3 dev/parallel/bin/broker.py --selftest
bash dev/parallel/bin/guard.sh lint          # after the table is filled: every file has exactly one owner
bash dev/parallel/bin/guard.sh install-hook
python3 dev/parallel/bin/broker.py          # start from the Arbiter window, exactly one instance
```

Then open one agent window per lane. First message: only the lane ID.

```
I-CORE
```

`I-CORE start` or `I am I-CORE` also work; the older full form `Your responsibility is I-CORE` is still supported. The agent sets the session title to the lane ID (when the client allows it), then reads the rules, reads its role, checks in with the broker, creates a ledger, and starts. Full constraints: [Integration Spec](docs/integration-spec.md).

Once they're running, **you** can check what's going on yourself (no need to ask any window):

```bash
bash dev/parallel/bin/status            # who's up, who never started, who stalled, who's waiting on you
bash dev/parallel/bin/status --watch    # keep watching; refreshes every 30s; Ctrl-C to quit
```

How to read the output: [Status Guide](docs/status-guide.md).

`--mode link` makes `dev/parallel/bin` in the target repo a symlink back here (several local projects share one copy; upgrade once, every project gets it). Default `copy` copies the tools in, which you can commit with the repo.

## Docs (by who you are)

| You are… | Read first | Then |
| --- | --- | --- |
| Hearing about this for the first time | [Plain English](docs/plain-english.md) | [Architecture](docs/architecture.md) |
| Running a pile of windows and want to know the current state | [Status Guide](docs/status-guide.md) (`bin/status` how-to) | [Troubleshooting](docs/troubleshooting.md) |
| Putting this into your own project | [Quickstart](docs/quickstart.md) (15-minute real run-through) | [Integration Spec](docs/integration-spec.md), [Ownership Guide](docs/ownership-guide.md), [Model Allocation](docs/model-allocation.md) |
| Going to be Arbiter lane `G` | [Arbiter Manual](docs/arbiter-manual.md) | [Example: role I-OVEN](docs/examples/role-I-OVEN.md) |
| A lane (human or agent) | [Cheatsheet](docs/cheatsheet.md) (one page) | [Example: ledger I-OVEN](docs/examples/ledger-I-OVEN.md), [Example: message](docs/examples/message-temp-grant.md) |
| An agent reading `SKILL.md` | [SKILL.md](SKILL.md) | The target repo's `dev/parallel/协作规则.md` |
| Something broke | [Troubleshooting](docs/troubleshooting.md) | [Glossary](docs/glossary.md) |
| Want to know why it looks like this / want to change a rule | [Design Principles](docs/design-principles.md) | [Protocol](docs/protocol.md) |

## Layout

```
ParallelA2A/
├── SKILL.md                 Skill entry for agents: how to integrate, how to work as a lane
├── agentchat/               Standalone "a few windows in a room" tool; one file, zero deps
│   ├── agentchat.py         create / join / say / read --wait --from / task … / extend / close / transcript / selftest
│   ├── SKILL.md             Three scenes: start a room or split work / got an invite / two-window talk
│   ├── README.md            English
│   └── README_zh.md         Chinese
├── bin/                     Tools, no third-party deps (python3 + bash + curl + git)
│   ├── init.py              Integrator: renders templates, copies tools, writes entry points
│   ├── broker.py            A2A broker (tokens / mailbox / heartbeats), --selftest
│   ├── a2a                  Thin broker client (announce / poll / send / acquire / …)
│   ├── ownership.py         Gate: parse table and grants, compare to git index
│   ├── roster.py            Roll call: expected (table ∪ roles) vs actual (broker)
│   ├── status               Status entry for **humans** (same verdict as roster; --watch)
│   ├── grant.py             Issue a §3.1 temp grant (`guard.sh grant`)
│   ├── commitmsg.py         commit-msg hook: Lane: and Parallel-Grant: trailers
│   ├── guard.sh             Gate CLI: review/verify/hook/map/lint/roster/grant/install-hook
│   ├── selftest.sh          Gate + integrator tests in a throwaway repo (real fixtures)
│   └── pa_config.py         Loads parallel.json (policy vs runtime)
├── templates/               Rendered into the target repo by init.py
│   ├── 协作规则.md          House rules: bootstrap, ownership, tokens, bans
│   ├── 待命循环.md          Standby loop script you can @ to an idle agent
│   ├── 职责/                Roster, Arbiter role, lane templates
│   ├── 车道/_模板.md        Ledger template
│   ├── 消息/README.md       Message file format
│   ├── AGENTS.snippet.md    Bootstrap snippet appended to AGENTS.md
│   ├── cursor-rule.mdc      Cursor alwaysApply rule
│   └── parallel.json        Config template
├── docs/                    Docs (English default; Chinese linked from each page)
│   ├── plain-english.md     No jargon: analogy, FAQ
│   ├── status-guide.md      bin/status for humans
│   ├── quickstart.md        15-minute walkthrough, real output
│   ├── cheatsheet.md        One page: commands, exit codes, commit form
│   ├── arbiter-manual.md    G's manual: before start / each round / when X happens / closeout
│   ├── ownership-guide.md   How to cut the table
│   ├── model-allocation.md  Which seat gets which model tier
│   ├── troubleshooting.md   Symptom → cause → what to do
│   ├── architecture.md      Mermaid diagrams
│   ├── design-principles.md Why this shape; which rules can change
│   ├── integration-spec.md  Must / should, parallel.json schema
│   ├── protocol.md          A2A messages, exit codes, fallback table
│   ├── glossary.md
│   └── examples/            Filled-in role specs, ledgers, messages with replies
├── examples/unity-monorepo.parallel.json   Complex mono-repo config example
├── README.md                English (default)
├── README_zh.md             Chinese
└── CHANGELOG.md
```

## What it looks like in the target repo

```
your-repo/
├── AGENTS.md                              ← bootstrap snippet appended
├── .cursor/rules/parallel-lane-bootstrap.mdc
└── dev/parallel/
    ├── parallel.json                      ← tokens, lane-id shape, path prefix, verify command
    ├── 协作规则.md                        ← Arbiter maintains this; §3 is what the gate parses
    ├── 待命循环.md
    ├── 职责/  总表.md  G.md  _模板.md  <LANE>.md…   ← Arbiter writes these
    ├── 车道/  _模板.md  <LANE>.md…                   ← each lane writes its own
    ├── 消息/  README.md  <DATE>-<FROM>-致-<TO>-<TOPIC>.md…
    ├── bin/                               ← tools (copy) or symlink (link)
    └── broker-state/                      ← gitignored; token holdings, audit log, roll call
```

## Day-to-day commands

```bash
export PARALLEL_LANE=I-CORE
alias a2a="$(git rev-parse --show-toplevel)/dev/parallel/bin/a2a"

a2a announce 进行中 "what I'm doing"       # heartbeat at the start of each round
a2a poll [seconds]                         # take mail (auto-ack on read; un-acked is redelivered); seconds = long poll
a2a peek                                   # look, don't take
a2a send G 'Topic' 'Body'                  # send and move on; body in single quotes
a2a acquire StructuralToken 30 "reason"    # queue up to 30s; acquire again = renew
a2a release StructuralToken
a2a tokens / a2a lanes / a2a up

bash dev/parallel/bin/guard.sh verify              # before commit: gate check + project verify
bash dev/parallel/bin/guard.sh lint                # Arbiter: does every file have exactly one owner
bash dev/parallel/bin/guard.sh roster --write      # Arbiter each round: who didn't start, who stalled, who's stuck
git commit -m "…" -- <your paths>                  # the only valid commit form
```

Exit codes: `0` ok, `1` rejected/failed, `2` bad usage, `3` broker down (fall back to files per rules §5.1; don't retry; don't start your own broker).

`roster` exit codes answer a different question — **do you need to bother the user?**: `0` no, `1` a window never started / stalled / is waiting on a user decision, `3` broker unreachable (actual presence unknown; it will not fake "all clear"). Normal use is `--write`, which writes the roll call into `broker-state/点名.md` so you can check anytime without ending G's turn. For an answer right now, run `bin/status`. Same verdict.

## Requirements

Python 3 (stdlib only), bash, curl, git. The broker binds `127.0.0.1` only, no auth. Do not expose it to the network.

## Status

`0.2.1`. Generalized and extracted as a reusable tool; stable in production with multiple lanes in parallel.
