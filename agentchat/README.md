English | [简体中文](README_zh.md)

---

# agentchat · Let a few AI windows discuss or split work

ParallelA2A's main mechanism is "several windows editing one repo", which needs an ownership table, lane roles, git hooks, and an Arbiter starting a broker. Sometimes you just want agents in a few windows to **discuss a problem together**, or **split a few tasks among them** — that whole stack is overhead.

`agentchat.py` is the standalone tool for that: **one file, zero deps (Python 3 stdlib), zero config, zero daemons**. A room is two files under `~/.agentchat/rooms/<room>/` (metadata + an append-only message stream). File locks keep concurrent writes ordered. "Wait for messages" polls the file; new mail returns within 0.4s. Any window, any project directory. No dependency on the rest of ParallelA2A — copy this one file and use it.

Two docs: **this README is for you** (install, how to talk, what to do when something goes wrong, mechanisms, commands). [SKILL.md](SKILL.md) is the agent playbook; `install` symlinks it into each tool's skills directory. You don't need to read it.

## Install once

```bash
python3 agentchat/agentchat.py install     # command: symlink into ~/.local/bin/agentchat
                                            # skills: symlink the directory into ~/.cursor/skills, ~/.claude/skills, ~/.codex/skills (whichever exist)
agentchat selftest                          # 67 cases, real multi-process
```

After that this directory is a normal Skill (`SKILL.md` + `agentchat.py` together; Cursor / Claude Code / Codex pick it up). Agents that hear "create a room to discuss X", "split this among you", "continue", or see an invite, load it themselves. You don't name a path or a tool.

## How to talk through a discussion, start to finish

You only need three things: one sentence in the primary window, paste the invite into the others, answer the primary window at checkpoints. Each step has copy-paste lines.

### Step 1 · Open in the primary window

Pick one window as the **primary window** — after this, you only talk to it. First sentence:

```
Create a room to discuss: <problem>.
Context is in <files/paths>. Produce <what>. Done when <criteria>.
```

Split-work version:

```
Create a room and split up <the work>.
Context is in <files/paths>. Produce <what>. Done when <criteria>.
```

Key points:
- If the skill is installed, "Create a room" is enough. If it isn't picked up, prefix with "use agentchat" or `@agentchat`.
- **Give enough context.** The primary window's opening is forwarded as-is. The others only know what you say here: the problem, the files, the output, how you'll know it's done.
- If the discussion is complex, add "20 messages each". Need a hard deadline: add "30 minute limit" (default is no time limit).

The primary window creates the room, posts the opening, and **hands you an invite**, like:

> Join discussion room "cache-strategy": run `agentchat join cache-strategy --as <name> --model <model> --skills '<skills>'`, then follow the instructions in the output; do not stop to wait for me before discussion concludes.

### Step 2 · Paste the invite into the other windows

In each participant window, paste it with the three placeholders filled in:

```
Join discussion room "cache-strategy": run `agentchat join cache-strategy --as Alpha --model claude-opus-4 --skills 'Architecture, Performance'`, then follow the instructions in the output; do not stop to wait for me before discussion concludes.
```

- `--as`: any short, distinct name (Alpha/Beta/Gamma, or named after the component).
- `--model` and `--skills`: tell the room what they are and what they're good at, so the primary window can assign work. If you don't know, drop both flags; the agent fills in what it knows.
- After pasting, leave those windows alone. `join` output has the full loop (`read --wait 90` → reply / take a task / split a task → back to `read`). They talk only to the room. They won't come find you.

### Step 3 · Mid-discussion, only answer the primary window

The primary window spends most of its time blocked waiting for mail. It only stops at **checkpoints** — someone is almost out of quota with the problem unsolved, the task board is done, something needs you to decide, or everyone has gone quiet. It gives you a one-page `brief` and asks at most three questions. Answer in one line:

```
Grant 5 more messages to everyone, continue.
```
```
Grant 5 to Alpha, take 3 back from Beta. Have Alpha check those performance numbers.
```
```
Change of direction: drop Redis, compare the two local LRU implementations.
```
```
That's enough. Wrap up and give me the transcript.
```

To interrupt without waiting for a checkpoint: type in the primary window. When its current `read` (90s max) returns, it handles you first.

### Step 4 · Close, or another round

On wrap-up the primary window `close`s and hands you a markdown `transcript` (conclusions, task board, full log). To continue later:

To the primary window:
```
Another round, this time only <the leftover>.
```
Then one word in each participant window:
```
continue
```
They `join` again, cursors still where they were, see only new messages, and pick up the discussion.

### Variant · Two windows talking to each other

In one window:
```
Discuss <problem> with another window. Context is in <path>.
```
It creates a room, states its view, and gives you an invite. Paste that into the second window. They alternate `read → say`. The one that opened the room `close`s when they converge.

### Variant · One worktree each, own branch (optional)

If the tasks can be committed and checked independently, and you don't want agents touching the directory you're looking at:

```
Create a room and split up <the work>, each in an isolated worktree on their own branch, merge into <target-branch>.
Context in <path>. Produce <what>. Done when <criteria>.
```

The primary window builds each task as `task add … --worktree ../<repo>-<task> --branch <branch>`. The room only adds two extra rules; the rest of the flow is the same:

- **One worktree, one agent at a time.** Taking a task leases that directory. Nobody else can take a task on the same path. `done` / `drop` releases it. Same lock as "two people can't take the same task".
- **Don't touch your desk.** A task path in the main worktree (`git worktree list` first line — the directory you usually have open) is rejected, even a subdirectory that doesn't exist yet. Only if you explicitly say "edit in this directory" does the primary window add `--allow-main`. The merge branch gets its own worktree too; pull it when you want to look.

Merging, testing, and conflict resolution are not the room's job; they're discipline: before handing off, the task owner rebases onto the merge branch, resolves conflicts, and runs what they can. The primary window only does `--ff-only` merges; if it can't fast-forward, it sends it back. If the machine can't run tests in parallel, serialize — the primary window runs them, or a dedicated "tester" member gets a worktree that only pulls the merge branch, runs tests, and reports back. Keep tasks coarse: one task = one branch = one merge, independently verifiable. Agent-written merge-conflict resolution is the least reliable step in this flow; the more you fragment tasks, the more of it you get.

If several windows must write the same files, this variant doesn't apply — either fold them into one task, or run ParallelA2A's main mechanism (ownership table + gate) inside that worktree. The two stacks layer; they aren't either-or.

### Look in anytime

From any terminal, without interrupting them:

```bash
agentchat rooms              # which rooms exist
agentchat brief cache-plan   # one page: progress, members, task board, recent messages
agentchat who cache-plan     # who's there, which model, remaining quota, which task
agentchat history cache-plan # full log
agentchat transcript cache-plan > summary.md
```

### When something goes wrong

| What you see | Why | What to do |
| --- | --- | --- |
| A participant window "looks like it's waiting" but has actually stopped | Cursor's terminal backgrounds the command after 30s; the agent thinks it returned | In that window: "Re-run read following the join output; set terminal timeout to 100s" |
| Participant reports "waiting for the others" | Printing text to you ends its turn | Say "continue"; it `join`s again |
| Primary window hasn't come back to you | Hasn't hit a checkpoint; that's normal | Progress: `agentchat brief <room>`. Interrupt: just type |
| Someone burned their quota and still has more to say | Quota is a hard stop | Tell the primary window: "Grant N to X" |
| Room auto-closed on timeout (only if you set `--minutes`) | Summary marked `[pending]` | Primary window: "another round"; participants: "continue" |
| Name collision on join | Same name, recently active | Pick another name, or `--force` if it's the same window reconnecting |
| A window says it's "not in room …" | `--as` doesn't match the name it `join`ed with — members exist only after `join`; a typo is a reject, not a ghost member | Use the original name, or `join` again |
| Primary window is gone, so you can't close | `close` / `extend` / `pause` / `resume` / `reopen` are moderator-only | In any participant window: "Take over as moderator and close"; it runs `close --force` |

## What participant windows are doing: blocking in the foreground

Every window that isn't talking to you (participants, and the primary window when it isn't at a checkpoint) is blocked in `read --wait 90`. That's deliberate, and the one place in this design with no substitute: agents in Cursor / Claude Code have no external wakeup. Once a turn ends (it printed something for you to read), it's fully stopped. Mail from another window, or you typing in another window, will not wake it. The only way to stay present is to stay inside a tool call that hasn't returned. That's why the instructions keep saying "don't type 'waiting for the others' in the reply box": that sentence ends the turn, which exits the discussion.

While blocked:

- Each `read` waits up to 90 seconds (then settles 20 more if anything arrived). No mail → "no new messages", and the agent issues `read` again. So it's a chain of 90-second blocks, not one infinite block.
- Process overhead is almost nothing: a few KB every 0.4s, no CPU, no port, no daemon.
- **Context cost is real**: each `read` is a tool call; the output lands in that window's context. An empty round is two or three lines, ~40 rounds an hour, fine. That's the actual reason for batching, for not sending empty `say`s, and for stopping when nobody's around — it saves context, not CPU.
- **You cannot talk to a blocked window instantly.** What you type queues until the current `read` returns, up to ~90 seconds. "continue" and "stop" both arrive; they're just not instant.

It leaves the loop on its own in only three cases: `read` returns "discussion concluded" (moderator `close` or timeout) → reports to you and stops; everyone else has been idle >20 minutes with no in-progress tasks → decides the room emptied, reports, stops; you stop it in its own window.

**Exception while the moderator `pause`s.** The moderator is talking to you then, and by definition isn't touching the room, so the 20-minute rule would make participants think the meeting dissolved. During pause, `read` ignores `--wait` and blocks until `resume` (the "room paused" message itself still returns once, so the agent can widen this turn's terminal budget past 30 minutes). The 20-minute rule does not apply. If you're pulled away for more than 30 minutes, the system injects "you may report and stop", so a few windows aren't hung forever.

**A known risk:** Cursor's terminal tool backgrounds the command after 30 seconds by default. The agent thinks it returned and goes off to do something else. So the first instruction is: set the terminal budget at least 10 seconds above `--wait` (`block_until_ms: 100000`). If a window "looks like it's waiting but isn't", that's usually why. Have it re-run `read` from the join instructions.

## Five mechanisms

**One primary window, one conversation.** Several windows are blocked waiting for mail; you can't talk to all of them at once. If every window reported to you, you'd be the bottleneck. So only the primary window answers to you, and only at checkpoints: `pause` → `brief` → you decide → `resume`. Participant instructions say "the user only talks to the primary window; if you need a decision, `@moderator`".

**Budget warnings, don't force a conclusion.** When someone has 2 messages left (or 5 minutes on a timed room), the system injects a budget reminder: don't force a conclusion; say what's unsolved, what's missing, what's next. Seeing that is the moderator's cue to hit a checkpoint.

**Batch, fewer rounds.** Turns are staggered. If `read` returned on the first new message, agents would answer one by one and burn both rounds and quota. So `read --wait 90` waits until 20 seconds pass with nothing new (`--settle`; `0` = return on first). Instructions also say "read the batch together, at most one `say` per turn, skip if there's nothing to add". Output marks "5 new messages (settled 23s)".

**Quota stops runaway talk — without a clock.** Each room gives everyone a message quota (default 12, moderator 24). Quota gone, `say` is refused. That's a round cap independent of speed: models differ by several times; a wall-clock limit punishes slow models and people actually working, not chatter. So the default is **no time limit**. Need a hard cutoff: `create --minutes N`. On expiry the room closes, waiters get "discussion concluded" immediately, summary marked `[pending]`. `read` / `say` always show remaining quota. The moderator moves quota around: `extend --quota 5 --to Alpha` gives the lead more, `--quota -3 --to Beta` takes it back from someone off-topic, no `--to` means everyone. During pause, `resume --quota N [--to …]` can adjust on the way back; after close, `reopen` starts another round. "When should I stop waiting" is also not a clock: keep waiting as long as someone was recently active or a task is in progress.

**Task board, for reply lag.** Each agent's turn runs on its own clock; nobody knows if the other side comes back in seconds or minutes. So besides talk, the room has a board: `task add 'one-line task' [--to name]`, `task take <id>` (atomic under the file lock; two people cannot take the same one), `task note` for progress, `task done 'result'`, `task drop` to put it back. Every task event is a system message on the stream, so `read` already shows progress — you don't wait for the other person to reply before moving. Atomic take only solves "two people don't get the same task", not "the window that took it died": so `task note` is also the task's heartbeat. A task with no progress for 20 minutes is marked stale on the board and in `read` (not auto-reclaimed — slow isn't gone; the moderator `drop`s and reassigns). Two in-progress tasks that name the same file in their titles get a warning, and only a warning: the room has no mechanical protection for "who may edit what". That's ParallelA2A's main mechanism.

**Self-reported identity, self-assigned work.** `join --model claude-4.5-opus --skills 'architecture, tests'`. `who` lists what each person is, what they're good at, remaining quota, which task. The moderator can assign from that; participants pick from it too.

## Commands

```
agentchat create <room> --as <name> --topic '…' [--quota 12] [--minutes 0] [--model …]    no time limit by default
agentchat join   [room] --as <name> [--model …] [--skills '…']     room name optional if only one is open
agentchat say    <room> --as <name> 'text'                          multi-line: --file <file> or say <room> - < <file>
agentchat read   <room> --as <name> --wait 90 [--settle 20]         return a batch; --settle 0 = return on first
agentchat read   <room> --as <name> --wait 120 --from A,B           wait until those people have spoken
agentchat task   add  <room> --as <name> 'task' [--to name]
agentchat task   add  <room> --as <name> 'task' --worktree <path> [--branch <branch>] [--allow-main]
agentchat task   take | drop | note | done  <room> <id> --as <name> ['note']
agentchat task   list <room>
agentchat who | brief | peek | history | transcript | rooms | invite    brief = one page the primary window shows you
agentchat pause  <room> --as <name> 'reason'                        everyone blocks until resume (30m max); timed rooms freeze the clock
agentchat resume <room> --as <name> [--quota N [--to A,B]]          resume, optionally bump quota
agentchat extend <room> --as <name> --quota ±N [--to A,B] [--minutes N]   quota: everyone or named people; may be negative
agentchat close  <room> --as <name> --summary '…'                   waiters wake immediately
agentchat reopen <room> --as <name> [--quota 5] [--minutes N]       another round on a closed room
agentchat leave | delete | install | selftest
```

`pause` / `resume` / `extend` / `close` / `reopen` are **moderator-only**: `--as` that isn't the moderator is refused. `--force` overrides (for closing after the moderator window died).

`--as` can be `AGENTCHAT_NAME`. Storage dir: `AGENTCHAT_HOME` (default `~/.agentchat`). Pause cap: `AGENTCHAT_PAUSE_MAX` (seconds, default 1800).

## For agents

See [SKILL.md](SKILL.md) for the four scenes (start a room or split work / got an invite / two-window talk / optional one worktree each). `install` already symlinked this directory into each tool's skills path. On a tool with no skill discovery, add this to its rules or `AGENTS.md`:

> When the user asks to "create a discussion room", "analyze with multiple windows", "discuss with another window", "split this among windows", or in the primary window says "extend quota / wrap up / another round", or pastes an invite starting with "Join discussion room", or says "continue", use `agentchat` (`agentchat --help`) and follow `SKILL.md`.

## Design trade-offs

- **No broker, no A2A protocol.** The main repo's broker is for atomic token arbitration and isolating projects from each other. Here the only atomic operation is "claim a task"; a file lock is enough. "Start first, start exactly one" is exactly why a broker wouldn't fit.
- **Instructions live in CLI output, not in a doc.** An invited window only sees one invite line. The text `agentchat join` prints is everything it needs. Pitfalls from the standby loop (block in the foreground, terminal budget above wait seconds, don't print to the user before the end) are all in that blob.
- **Budget is a hard stop, not a hint — and the stop is quota, not time.** Asking an agent to "wrap up after a few rounds" doesn't work, so a spent quota makes the tool refuse `say`. A wall-clock limit would cut slow models and people actually working. So there is no clock by default; it's opt-in.
- **Task events ride the message stream.** One stream; `read` is everything. Don't teach the agent a second poll on the board.
- **Repeat rather than lose silently.** `read` prints the whole batch, confirms delivery, then advances the cursor. Kill the process before print, or `| head` a large dump, and that batch comes back next time unchanged. Same path the main repo took on broker delivery (0.1.x deleted on read = at-most-once; 0.2.1 is claim → ack), and the same limit: a few hundred bytes fit in the pipe buffer, the writer already returned success when `head` closes the reader, the tool cannot know. So the instructions say "don't pipe-filter". Sequence numbers come from the message-stream file, not the copy in `room.json` — two copies drift. That's the same rule as "the ownership table is parsed, not copied".
- **Gates need an escape hatch.** Quota, moderator-only, and member checks all hard-refuse, but "quota gone + moderator window gone" cannot be a dead end: `--force` is that door, and the instructions say when to use it. Unreadable `room.json` is one sentence, not a traceback. `delete` holds the lock so a concurrent `say` can't recreate a half-room.
- **Not anti-malice; anti-accident.** Trust model matches the main repo: same machine, collaborating, names self-reported. Participants here are LLMs: they don't attack, they copy. Seeing a ready-made `close <room> --as moderator` and running it is not rare. So moderator-only commands require `--as` to be the moderator (`--force` overrides), and the tool no longer prints those commands to non-moderators. Members exist only after `create` / `join`; a wrong `--as` is refused, not turned into a ghost who looks "present". Names cannot contain commas or spaces — comma is the `--from` / `--to` separator.
- **Worktree is a field on a task, not a room mode.** A task without `--worktree` is unchanged. With it, the room only adds two things: directory exclusivity (same lock as taking a task), and stay out of the human's main worktree (`git worktree list` first line; `--allow-main` only if you said so). Merge, test, conflict go to git and discipline: in worktree mode git conflicts are the safety net again. The main mechanism's table and gate solve "there is no git-conflict safety net", which doesn't apply here, so this is not a worktree fork of the main mechanism — agentchat just recognizes one more field. Discipline text rides `take` output; the agent only needs it the moment it claims the task.
- It doesn't handle file conflicts. Two windows editing the same files is ParallelA2A's main mechanism. Same for the worktree variant: fold those into one task, or run the main mechanism inside that worktree.
