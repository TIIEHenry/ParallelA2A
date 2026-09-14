English | [简体中文](仲裁车道手册.md)

---

# Arbiter Lane Manual (for the person or agent in `G`)

`G` is the one seat in the room. It doesn't cook. It makes sure a dozen cooks can cook in the same kitchen. This manual is organized by before start / each round / when something happens / closeout. Every item is something you can follow as written.

## Before start (once, ~20 min)

### 1. Start the broker. One copy only.

```bash
export PARALLEL_ADMIN_TOKEN=$(head -c 12 /dev/urandom | base64)   # only in this window
python3 dev/parallel/bin/broker.py        # own terminal, foreground
```

`PARALLEL_ADMIN_TOKEN` makes `a2a break` run only from **this window**. An agent stuck waiting on a token that sets `PARALLEL_LANE=G` still can't break it. Not a security boundary (same user can read everything anyway); just a door. Omit it and the broker still runs; it prints a hint.

The startup line prints project name, port, token list, state directory, and whether the admin token is on. If you get `Address already in use`, something else is on that port (most likely another project on this machine). Change `broker.port` in `parallel.json`. **Don't** use someone else's.

A broker restart restores who holds which token from `broker-state/`, but the wait queue is wiped. After restart, say in a broadcast: "queued lanes, acquire again".

### 2. Fill in the three tables

All in `dev/parallel/协作规则.md`:

- **§3 ownership table**: one row per lane. How to cut it: [ownership guide](ownership-guide.md). After filling, run `bash dev/parallel/bin/guard.sh map` (you want "zero missing source files") and `bash dev/parallel/bin/guard.sh lint` (must pass: every file has a unique canonical owner). **The table only counts after you commit it**. The gate judges against the published version in HEAD; `lint` and `map` read the working tree. So the order is fixed: edit table → lint → commit → tell the lanes.
- **§5 token table**: what each token covers, and why only one person can change it at a time. Token names also live in `parallel.json` `tokens`. Keep both in sync.
- **§9 wave table**: who can run together, who waits on whom. Fewer serial points are better; write why for each one.

### 3. One role spec per lane

`dev/parallel/职责/<LANE>.md`, follow `_模板.md`. A filled example: [examples/role-I-OVEN.md](examples/role-I-OVEN.md). A good role spec has five things:

1. **Goal** — cite specific items or task numbers. Don't write "optimize module X".
2. **Exclusive writes** — word-for-word the row you gave it in §3.
3. **Done when** — conditions a machine can check, e.g. "`guard.sh verify` all green", "tests X/Y/Z each with a counter-example".
4. **Lanes that cross it** — who is waiting on it to settle what, what it is waiting on others to settle, and what assumption it works under until they settle. This paragraph is what makes §0.1 "broadcast as soon as it's decided" work.
5. **Watch out** — pitfalls unique to this lane: generated files it must not touch, neighbor paths easy to edit by mistake.

Register in `职责/总表.md`, and pick a model tier in the "model" column. Decide on three axes: **speed** looks at who is queued behind this seat (`G`, a wave predecessor, a token's usual holder — slow by an hour and the whole room is late by an hour; a leaf lane slow only delays itself), **quality** looks at its failure mode (missed facts / wrong math / breaking rules each need a different kind of strength), **cost** looks at seat count times idle time. Criteria, per-seat tiers, and how to tilt by project: [model allocation](model-allocation.md).

### 4. Install the hook. Self-check.

```bash
bash dev/parallel/bin/guard.sh install-hook
bash dev/parallel/bin/guard.sh selftest
python3 dev/parallel/bin/broker.py --selftest     # temp port; leaves the running broker alone
bash dev/parallel/bin/guard.sh roster             # once before start: should be "all not started"
```

That last one should now report every lane "not started" — that's right; windows aren't open yet. It also tells you if the roster is complete: ownership row with no role spec, or role spec with no ownership row, both show up here.

### 5. Commit the integration, then open lanes

```bash
export PARALLEL_LANE=G
git add dev/parallel AGENTS.md .cursor
git commit -m "接入 ParallelA2A 并行车道协作机制" -- dev/parallel AGENTS.md .cursor
```

Then open one Agent window per lane. First message is only `<LANE>`; short forms like `<LANE> start` also work. When the client supports it, the agent sets the session title to that ID. **Don't repeat the rules in the prompt**. It reads them itself; repeating just gives it two versions.

## Each round (loop until closeout)

Roll call first, then mail, then four jobs:

```bash
export PARALLEL_LANE=G
a2a announce 进行中 "integrating"        # refresh the heartbeat so others know you're awake
bash dev/parallel/bin/guard.sh roster --write     # roll call: who never started, who stalled, who's stuck where
f=/tmp/g-poll-$(date +%s).txt; a2a poll > "$f"; cat "$f"   # write to disk first, then look. Writing the file is the ack; only read this file, don't cat history
```

### 0. Roll call

`a2a lanes` **only lists lanes that have announced**. A window never opened, or opened but didn't finish §0 bootstrap, doesn't show as "offline": it isn't there at all. So the broker can't tell you who never started; you need an expected list to compare against. `roster` builds that list from two places you already maintain: lane rows in the §3 ownership table, and filenames `职责/<LANE>.md`. The two disagreeing is itself an anomaly (a lane with a role spec and no ownership row gets every commit blocked by the gate).

It splits results into two buckets. The split is **whether you can fix this yourself**:

| Bucket | What lands here | Why |
| --- | --- | --- |
| **User has to act** | Window never started, window stalled, ledger says `待用户裁决` (awaiting user decision) | Only the user can open a window, `@` the standby loop back in, or decide |
| **You handle it** | Self-reported blocked, stuck token, mailbox backlog, unclosed message, tables out of sync, your own heartbeat gone stale | All inside your reach |

"Stalled" is a hard cutoff: the standby loop announces every 90 seconds; a working lane also refreshes after each step (§0 step 6). So more than 10 minutes with no heartbeat (`--idle` to change it) means that window's turn has ended, not that it's busy.

Exit code answers one question: **do we bother the user**. `0` no, `1` yes, `3` broker unreachable (actual roster unknown, roll call incomplete — get the broker up first). When the broker is down it will never say "all present": a check that always reports green is worse than no check, and the cost of reporting green here is that windows that never started stay invisible.

### Report, but don't end the turn to do it

You are the user's only conversation partner, and **any text aimed at the user ends this turn**. So two paths:

- **Default: write a file.** `roster --write` each round overwrites `dev/parallel/broker-state/点名.md` (gitignored: not in the repo, not on the ownership table). The user opens that file anytime and sees current state; you don't say a word; the turn continues. **Tell the user once at start**: that file is what you saw last round; if they want an answer right now they run `bash dev/parallel/bin/status` themselves (`--watch` to stay on it) — same judgment, no waiting on you; how to read it: [status guide](status-guide.md). After that sentence, don't bring it up again.
- **Exception: exit code 1, spend one turn.** Window never started, window stalled, something waiting on a user decision — nothing you do helps; the user has to see it. **Finish this round's work first**, then say it once at the end (which windows, where each is stuck, what the user should do). Don't interrupt yourself the moment you notice. Batch it: cost is one turn. Speak as you find them, and this round gets nothing done. **At most three questions**, each one the user can answer in a sentence (open which window? this decision, A or B? close out or not?). More than three means you haven't settled what you can settle yourself.

Conversely, exit code `0`, **don't tell the user "all good"**. That sentence's only effect is ending your turn.

### 1. Answer mail

Three most common:

| Type | When | How you reply |
| --- | --- | --- |
| Token request (degradation) | Nobody holds that token right now; requester said what they will change | In the message file's "Reply" section write "approved, held by X from <time>"; log a line at the end of your role spec under "token ledger". After the broker is back, `a2a acquire` registers it |
| Change request (ownership table / rules) | The change doesn't make two lanes' paths overlap | Edit the table, edit the rules, cite which line you changed in the reply |
| Temporary grant (§3.1) | Requester **already is** the writer of the mechanism that owns the defect | Yes → written approval in the reply, then `guard.sh grant … --ref <this message filename>` and commit `grants.json` (not committed = not granted; the grant is consumed on one use and taken back). No → patch the §3 table so the file has a real owner |

After you reply, append `(Resolved)` at the end of the message file's title line. **Short questions: reply with `a2a send`.** Write a file only if someone will still read it in three days.

### 2. Land conclusions

Proposals, reviews, decisions from the lanes: you write them **item by item** into the source of truth (the formal design docs). A proposal usually has a "knock-on" section listing which chapters to change — do those, then strike them in the proposal (`~~item~~ → landed`). Miss one and the next review finds it again as a new problem.

If the source of truth has an index generator, only you run the version without `--check`.

### 3. Run tests, send red lights back

Pick a moment when every relevant lane has announced `待交付` (`a2a lanes` for state). When you're waiting for several delivery notes, use `a2a poll 90 --from I-CORE,I-UI`: they all arrived (and then 10 seconds quiet) → it returns; time's up and they're not all there → it tells you who's missing. Don't loop `lanes`. Don't wait on a bare `poll`. **One test pass at a time.** Green: send each related lane "tests green, you may announce 已交付". A lane does not flip to `已交付` itself; that's after you reply. Red:

1. Error path → §3 ownership → find the writer.
2. `a2a send <writer> 'tests red' '<file>:<line> <one-line what happened>'`; if someone will still read it in three days, write a message file.
3. **Don't edit their code.** You change a file in a shared directory, they write the same file next, both of you wasted it.
4. Writer unknown (file not on the table) → patch the table or assign under §3.1.

### 4. Write task status back

Update the master task board from each lane's ledger "delivery notes". Hottest file in the repo. **Only you write it.**

### End of each round

```bash
bash dev/parallel/bin/guard.sh verify
git commit -m "…" -- <paths you changed this round>     # you also have to use --
git show --stat HEAD
```

The ownership gate warns you file by file and does not block. A commit spanning ≥3 lanes still blocks. You asked for that: rather `PARALLEL_GUARD=off` and step over it explicitly than let "a G commit" become a hole nobody looks at.

## When something happens

### You need a new lane

1. First confirm every path for the new lane has a **unique canonical owner** (`guard.sh lint` must pass; `guard.sh map` for coverage as it stands). Overlap with an existing lane is allowed, but only "exact path beats glob". Two equally specific rows on the same file is ambiguity; the gate blocks both.
2. Write `职责/<NEW_LANE>.md`.
3. Add a row to §3; if it depends on someone, add a row to §9.
4. Register in `职责/总表.md`.
5. `bash dev/parallel/bin/guard.sh map` — the new paths should move from "unclaimed" onto the new lane; run `lint` again to confirm you didn't introduce ambiguity.
6. **Commit the ownership table before the new lane starts** — the gate judges against the table published in HEAD; uncommitted edits don't exist for it.
6. Commit (`-- dev/parallel/协作规则.md dev/parallel/职责/…`), then open the window.

### Someone crossed a boundary (hook bypassed, or you found it later)

- `git show --stat <commit>` first. See whose what got taken.
- **Don't `reset`. Don't `revert` other people's files.** What's swept in is usually fine; the commit just named the wrong owner.
- Add a line in your ledger under "commit ownership map": `<commit> actually has X's a.cs, Y's b.md` — later readers of `git log` use it to correct.
- Tell the swept lane: their work is already on main, don't redo it.
- If it keeps happening, check whether the hook isn't installed (`cat "$(git rev-parse --git-path hooks)/pre-commit"` — repos with `core.hooksPath` are not in `.git/hooks/`) or someone leaves `PARALLEL_GUARD=off` on.

### A token is stuck (holder's window closed)

Lease defaults to 2 hours then auto-reclaim, and the holder renews it every turn they `announce` and name it, so a lane that is **alive and using it** doesn't drop a token. Stuck looks like: holder hasn't heartbeated in a long time, or state is already `delivered` and they still hold it. Can't wait:

```bash
a2a tokens                      # holder, holderIdleSeconds, holderState
a2a break StructuralToken       # only G, and only in the window that started the broker (PARALLEL_ADMIN_TOKEN)
```

`holderIdleSeconds` in the thousands, or `holderState` is `已交付` → break. Holder `likelyAwake` and state `进行中`: message them first, then break. Message the old holder once before the break and once after explaining.

### Broker died

- You restart it (only you). After restart the queue is empty; broadcast "queued lanes, acquire again".
- Token requests people sent you while it was down are **message files**; after it's back, register the ones you already approved with `a2a acquire` from your ledger / token ledger — **the file record wins**.

### A lane stalled (turn ended, never entered the standby loop)

`roster` puts it in "user has to act" because you can't `@` someone else's window. Tell the user: `@` `dev/parallel/待命循环.md` at that window — don't add anything else. It will `announce` + `poll` again.

### A lane never started

"Not started" in `roster` = on the roster (§3 ownership table ∪ `职责/`) but the broker has never received its `announce`. Usually one of three: the user hasn't opened that window; they opened it but the first message wasn't a registered lane ID; they opened it, said the right ID, then bootstrap failed before §0 step 4 (config unreadable, `a2a` not found). The third one you can see from "ledger not created" — `职责/` has it, `车道/` doesn't: it read the rules and didn't finish. Have the user open a new window, first message only `<LANE>`; same step twice in a row, look in that window for the error.

### Two lanes each wrote a version of the same thing

That's a hot spot with no unique writer. Pick one of three: give it a unique writer (edit §3); give it a token (edit §5 and `parallel.json`); or make it "one registry, one lander" (you keep the list, one lane lands it).

## Closeout

1. Roll call one last time: `bash dev/parallel/bin/guard.sh roster`. Still "not started" or awaiting decision? Tell the user before you close — that work starts over tomorrow.
2. Broadcast: `a2a send <each lane> 'closeout' 'that's it for today; if you're in the standby loop you can stop'` — or just say "stop" in each window.
3. `a2a tokens`: nothing still held. If something is, have the holder `release`.
4. One last full test pass, verify, `git push` (only you push).
5. Update your own ledger "delivery notes".
6. `a2a transcript --since <today's start time> > dev/parallel/broker-state/纪要-<date>.md`: this wave, who held which token, who sent what to whom, who flipped state when — one Markdown page for the user, so they don't dig through lane ledgers, the message directory, and the journal. Works with the broker offline.

## A few rules that apply to you too

- Commits must carry `-- <paths>`.
- No `stash` / `checkout` / `reset` / `restore` / `clean`.
- Don't edit other people's code.
- Don't dump a "full sync" — one commit spanning several lanes, message written "sync X, Y, Z". Even you: only the paths you changed this round.
