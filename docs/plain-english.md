English | [简体中文](通俗版.md)

---

# Plain English: what this solves, and how to use it

No jargon — what happens first, then the names. After this, [README](../README.md) and [Architecture](architecture.md) will be much easier.

## 1. The problem

You opened a dozen AI coding windows and want them working on the **same** project at the **same** time — one on weapons, one on UI, one reviewing map design, one wiring CI.

The trouble: they're all editing in the **same folder**. If you leave them alone, three things happen:

1. **They overwrite each other.** A changes a file. Ten seconds later B changes the same file. A's work is gone. Nothing warns you.
2. **A commit takes someone else's half-finished work with it.** Git's staging area is shared for the whole folder. A just `git add`ed a half-written file. B runs `git commit`, and A's half-finished file lands in history under B's message. Later the log looks like B did it.
3. **They wait on each other, then everyone stalls.** A waits for B to pick a field name, B waits for C's API, C waits for A's data shape. Three windows "waiting". Nobody moves.

ParallelA2A is a set of rules so those windows **don't overwrite, don't mis-commit, don't wait on each other** — plus two small tools that turn the rules into hard constraints.

## 2. An analogy

Picture a **shared kitchen**: a dozen cooks working at once, no partitions.

- **Ownership table** = each cook gets a cutting board. You only cut on yours; don't touch so much as a scallion on someone else's. The split is on a wall chart; only the head chef can change it.
- **Arbiter lane (G)** = the head chef. There's one. The head chef doesn't cook. Three jobs: divide the boards, plate finished dishes onto the table (land conclusions in official docs), and decide who a dish goes back to when something's wrong.
- **Message files** = sticky notes on the wall. Need to tell someone something? Write a note, sign it, stick it up, and **go back to cooking** — don't stand there waiting for a reply. Only use notes for things someone might still need to read in three days.
- **Broker** = a walkie-talkie. Want to ask "you done with the salt?" — use the walkie-talkie; it's faster than a note. If the walkie-talkie dies, the kitchen still runs; fall back to notes.
- **Tokens** = a key that only exists once. Some things exist once in the kitchen and touching them affects everyone (the main breaker). Take the key, return it the moment you're done. Can't get it? Do something else. **Don't pick the lock.** The walkie-talkie hands out keys — two people reaching at once, only one gets it, so someone has to decide on the spot.
- **Ownership gate** = the checker at the pass. Before a plate leaves (every `git commit`), they look: is anything on this plate from someone else's board? If yes, it stays, and they tell you whose it is.
- **Ledger** = each cook's own checklist. Finish a step, tick it. Want to know how far they are? Read the list; don't ask them.
- **Standby loop** = when the dish is done, don't take the apron off. Stay at your station. Every 90 seconds check the walkie-talkie and the note wall; something to do, do it; nothing, recheck the dish you just made. Leave only when the head chef says "closing for today".

## 3. The same words, formally

| In this page | Formal name in the docs | What it is |
| --- | --- | --- |
| A window / a cook | Lane, IDs like `I-CORE`, `P-W` | An AI chat window. To start, it only needs the lane ID `I-CORE` |
| Head chef | Arbiter lane `G` | Also a window. There's one. Highest authority |
| Board chart | `协作规则.md` §3 ownership table | A Markdown table: which lane may write which paths. Tools read it |
| Checklist | Ledger `车道/<LANE>.md` | That lane writes it; everyone else reads |
| Job sheet | Role spec `职责/<LANE>.md` | Head chef writes it: what to do, what "done" means |
| Sticky note | Message file `消息/<date>-<from>-致-<to>-<topic>.md` | Sender in the filename, so names never collide |
| Walkie-talkie | Broker + `a2a` | A small service on this machine. `a2a send` / `poll` |
| Key | Token | `a2a acquire StructuralToken` to take, `a2a release` to return |
| Checker at the pass | Ownership gate (`guard.sh`, a git pre-commit hook) | Runs at commit. Out of bounds → blocked |
| Keep the apron on | Standby loop | After delivery, don't end the chat. Keep `a2a poll 90` |

## 4. How a day goes

**Before service (head chef, 5 minutes)**

1. Start the walkie-talkie in the head-chef window: `python3 dev/parallel/bin/broker.py`.
2. Confirm the wall chart is filled: one row per lane, each board one owner (if two names claim the same board equally, the machine can't tell who wins, and both get blocked).
3. Checker on duty: `bash dev/parallel/bin/guard.sh install-hook`.

**Start each cook (you, one sentence each)**

Open a new Agent window in the IDE and say only:

```
I-CORE
```

No need to say more. `I-CORE start` or `I am I-CORE` also work. That triggers the bootstrap in `AGENTS.md`. When the client supports it, the window sets the session title to `I-CORE`, then reads the rules, reads the job sheet, checks in on the walkie-talkie, makes a checklist, and starts.

**How a cook works (automatic)**

- Finish a step → tick the checklist → `a2a poll` for mail → continue.
- Settled something others are waiting on (field name, API shape) → **immediately** `a2a send`. Don't save it for the end.
- Need the one-of-a-kind thing → `a2a acquire <key> 30 "reason"`. Wait at most 30s. Don't get it? Do something else.
- Bug on someone else's board → sticky note to the head chef asking to borrow it. Don't touch it until the head chef writes yes on the note.
- Commit: `git commit -m "one line" -- your/file/paths`. The paths after `--` **are the most important detail in the whole setup** — git commits only what you named, so other people's staged half-finished work isn't taken along. The checker looks again at that moment.

**When a cook is done (automatic)**

Write delivery notes → return keys → `a2a announce 已交付` → **don't end the chat**. Enter the standby loop: every 90 seconds check the walkie-talkie, handle mail, otherwise self-check. When you come back, read their checklist; don't scroll the chat.

**The head chef's loop**

Roll call (next section) → read everyone's checklist and the note wall → answer notes, hand out keys → write conclusions into official docs → run the full test suite. Red? Send it back to the cook who owns those files (**the head chef does not fix other people's dishes** — on a shared board, the original cook's next save would overwrite the fix).

## 4.5 How you know what's going on

You're running a dozen windows; you can't click through them one by one. Run this:

```bash
bash dev/parallel/bin/status            # one look
bash dev/parallel/bin/status --watch    # keep watching; refreshes every 30s; Ctrl-C to quit
```

It tells you who's up, who **never started**, whose window **stopped**, who's waiting on you to decide, and after each line what you should do. Two columns:

- **You have to act** — three things only you can fix: you haven't opened a window, a conversation already ended (`@` `dev/parallel/待命循环.md` to put it back), a cook is waiting on your decision.
- **Head chef handles it** — stuck key, unanswered note, tables don't match. Listed so you know; you don't have to do anything.

"Never started" is invisible to the walkie-talkie: a window you never opened leaves no trace there, so this script compares against the **expected roster** (board chart + job-sheet directory). That's how it catches "you thought you opened 13 windows; window 7's first sentence was wrong".

The head chef runs the same check every round and writes it to `dev/parallel/broker-state/点名.md`. The difference is freshness: that file is what the head chef saw last round; you running the script is **right now**.

One thing worth knowing: **the moment the head chef talks to you, that round ends** (an AI-window limit, not a design choice). So normally it only writes the file and doesn't interrupt itself. Only if something is in "you have to act" does it finish the round, then tell you once. Don't want to wait? Run the command above.

What each line means, flags, common cases: [Status Guide](status-guide.md).

## 5. The six most common questions

**Walkie-talkie (broker) died. Now what?**
Do nothing. `a2a` returns exit code 3 and prints a "fall back to notes" table: send = write a file, receive = scan a directory, need a key = write a note to the head chef. The one hard rule: **until the head chef writes approval, you do not have the key**. Don't retry. Don't start the broker yourself — that's the head chef's job. Several people starting it just collide on the port.

**Why not a branch per window, merge later?**
Too many windows, too many commits. The head chef would merge dozens of times an hour, and AI merge-conflict resolution is the least reliable step in this whole flow. More important is **instant collaboration**: A just picked a field name, B needs it in ten minutes. Shared folder: B reads A's file. Branches: wait for a merge. The cost is no git-conflict safety net, so the board chart has to be hard, and the checker has to be there.

**Will the checker lock me out?**
No. Three safeguards: it only blocks when it's sure the path is out of bounds; if it itself errors (Python missing, table format changed) it lets the commit through and warns; if you really need to commit across boards, `PARALLEL_GUARD=off git commit …` is the escape hatch — using it means you signed "I know what I'm doing".

**Is the head chef (G) under these rules too?**
Yes. The head chef has to land things across boards, so per-file the checker warns G instead of blocking. A commit that spans three or more lanes still blocks — G asked for that. G's commits still need `-- paths`.

**Why can't a cook end the chat when the dish is done?**
Follow-up questions, the head chef sending work back, rule changes — they often arrive *after* delivery. End the chat and those messages sit in a mailbox until you wake the window by hand; you lose the instant collaboration. The standby loop wakes every 90 seconds and checks the mailbox; the cost is low. There's a script you can `@` at a stopped window (`待命循环.md`); it re-enters the loop.

**When is this the wrong tool?**
Two people must edit the same file at once (split the file first). Across machines (the walkie-talkie is local, no login). A process that needs a code-review gate (there's no merge step here; a commit lands on the main branch; quality is the boards, the verify command, and the head chef's integration tests).

## 6. Put it in your project

One command:

```bash
python3 <ParallelA2A>/bin/init.py /path/to/your-repo --project MyProject --tokens "StructuralToken,DocToken"
```

It creates `dev/parallel/` in your repo (rules, templates, tools), appends "when you get a lane ID, do this" to `AGENTS.md`, and installs a Cursor rule. What's left is the head chef's job: fill the board chart, write a job sheet per lane. Then run `guard.sh selftest` and `broker.py --selftest` to confirm both tools work on this machine.

Full config: [Integration Spec](integration-spec.md). Which accident each rule came from: [Design Principles](design-principles.md).
