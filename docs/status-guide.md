English | [简体中文](上线情况.md)

---

# Status: `bin/status` — how to run it, how to read it

A dozen AI windows open, you can't click through them to see who's alive. This script answers one sentence: **how many windows are working, where the rest are stuck, and which of those you have to handle yourself.**

```bash
bash dev/parallel/bin/status            # one look
bash dev/parallel/bin/status --watch    # stay on it; refreshes every 30s; Ctrl-C to quit
```

No env vars. Doesn't ask any window. **Ask now, get the answer now.**

## 1. How it knows "who never started"

Worth saying first: it decides whether you can trust this output.

The broker (the walkie-talkie) only remembers lanes that **checked in**. A window you never opened, or opened with the wrong first sentence, is not "offline" to the broker: it **does not exist**. So `a2a lanes` will never list it.

`status` therefore doesn't ask the broker "who's here". It builds an **expected roster** itself, then compares that to the broker's **actual roster**. Expected comes from two things you already have to maintain:

- lane rows in `协作规则.md` §3 ownership table
- filenames in `职责/<LANE>.md`

So the two numbers on the second line mean:

```
Expected 4    Actual 3    broker online
```

- **Expected** = unique lanes from those two sources (`总表.md` and `_模板.md` in `职责/` don't count; they aren't lane IDs).
- **Actual** = how many of those the broker has seen check in.

The two sources disagreeing is itself a problem. That's reported separately as "table inconsistency" (below).

## 2. Two columns, split by "who can fix it"

Not by severity. By **whether you have to act**.

### You have to act

Only three kinds land here. Common point: the Arbiter lane (`G`) can do nothing. Only you can.

| This line | Meaning | What you do |
| --- | --- | --- |
| **Not started** | On the roster, broker has never seen it | Open a window, first message just `<LANE>`; if the client can, the title becomes that ID |
| **Stalled** | Checked in once, no heartbeat for a long time | `@` `dev/parallel/待命循环.md` at that window. Nothing else |
| **Awaiting decision** | That lane's ledger contains `待用户裁决` | Read "Decision Record" in its ledger, decide, reply to it |

**"Stalled" is a hard cutoff**, not a guess. After delivery a lane enters the standby loop and checks in every 90 seconds; a working lane checks in after every step. So >10 minutes of silence means that window's conversation has ended, not that it's busy. Change the threshold with `--idle <seconds>`.

**Read the rest of a "Not started" line.** "Ledger not created" = that window never ran at all. "Ledger exists, but the broker never got an announce" = it read the rules and didn't finish bootstrap — usually the broker wasn't up, or config was wrong. Same step twice in a row, look in that window for the error.

**"Awaiting decision" is triggered by an exact phrase.** When a lane is stuck and only you can unstick it, the rules say write the five characters `待用户裁决` in the ledger, as-is. That's what gets recognized. "Needs user confirmation" is not recognized, and that blocker sits in the ledger waiting for an answer that never comes. That constraint is in Collaboration Rules §4 and Standby Loop §3 — the lane's job, not yours. Knowing the mechanism is why some blockers land in this column and some don't.

### G handles it

Listed so you know. You don't act. The Arbiter sees the same list each round and deals with it.

| This line | Meaning |
| --- | --- |
| **Self-reported blocked** | Lane announced `阻塞`, ledger has no `待用户裁决` — usually waiting on `G` |
| **Waiting for a token** | Someone is queued for an exclusive token; shows holder and how long since their last heartbeat |
| **Stuck token** | Holder is gone, or entered delivery/standby still holding it — those states don't renew the lease, so it just blocks everyone else until expiry |
| **Mailbox backlog** | A lane that isn't around has unconsumed mail piling up |
| **Unclosed message** | A message file to `G` isn't marked `(Resolved)` yet; filename attached |
| **Table inconsistency** | Role spec with no ownership row (any commit will be blocked) or ownership row with no role spec (window starts and doesn't know what to do) |
| **Stale Arbiter heartbeat** | `G` itself hasn't checked in — other lanes will treat it as asleep |

### Active

Working lanes, one line each: lane ID, state, time since last heartbeat, the one-sentence note they wrote.

Only five state words, as announced (the templates use Chinese): `进行中`, `阻塞`, `待交付`, `已交付`, `待命`. `待交付` = "work done, waiting for `G` to run integration tests". `已交付` only after `G` replies "tests green". A cluster of `待交付` is normal, not stuck.

When everything is fine, last line:

```
All lanes active, zero anomalies (heartbeat threshold 600s).
```

## 3. Flags

| Flag | What it does |
| --- | --- |
| `--watch [sec]` | Refresh the screen every N seconds. Ctrl-C to quit. Default 30 — shorter than the 90s heartbeat, so a stalled window doesn't look alive |
| `--idle <sec>` | How long without a heartbeat counts as "that window stopped". Default 600 |
| `-C <repo>` | `cd` there first. Use when you aren't in the repo |
| `--json` | Raw verdict, for your own scripts |
| `--write [path]` | Also write a file. Default `broker-state/点名.md`. Mainly `G` |

Exit codes (only if you're scripting): `0` all fine · `1` you have to act · `2` bad usage · `3` broker isn't up.

So:

```bash
bash dev/parallel/bin/status >/dev/null || echo "look at this"
```

## 4. Relation to `点名.md` and to `G`

The Arbiter runs the same check every round (`guard.sh roster --write`) and overwrites `dev/parallel/broker-state/点名.md` (that directory is gitignored).

**Same verdict; difference is freshness:** that file is what `G` saw last round. You running `status` is now. If they disagree, that's not a contradiction.

Why this roundabout? AI windows have a built-in limit: **the moment `G` talks to you, that round ends.** If it interrupted itself to report every finding, the round would get nothing done. So:

- Normal: write the file, don't say a word to you, turn continues.
- Only if something is in "you have to act": **finish the round's work**, then tell you once.
- When everything is fine, **do not** say "everything is fine". That sentence's only effect is ending the turn.

Don't want to wait for G's round? Run `status`. That is why this script exists.

## 5. Common cases

**Says the broker is down, but you remember starting it**
Two possibilities. One: that port is **another project's** broker (common with several integrated repos on one machine). The output names the project it claims to be; change `broker.port` in `parallel.json`. Two: G's window closed and took the broker with it. Have `G` start one (`python3 dev/parallel/bin/broker.py`, exactly one, don't start your own).

When the broker is down it **will not** say "all clear". "Who's online" is something only the broker knows; there's no file substitute. Reporting green here would mean a window that never started stays undiscovered. It says "actual presence unknown" and lists only what the file side can still tell.

**"Not a repository integrated with ParallelA2A"**
Wrong directory. `cd` to the repo root, or `bash <repo>/dev/parallel/bin/status -C <repo>`.

**"Expected" doesn't match how many windows you opened**
Trust Expected, not memory. Too small: a lane is in neither the ownership table nor the role specs — even if you opened the window, it can't commit anything (the gate blocks). Too large: the table still has a lane you don't plan to open. Have `G` delete that row.

**A bunch of lanes show "Stalled"**
Did they all stall at the same time? You probably just closed the IDE or switched workspace. One or two: normal (agent delivered and didn't enter the standby loop). Same fix either way: `@` `待命循环.md` back at them.

## See also

- What each bucket is, how `G` uses this each round: [Arbiter Manual](arbiter-manual.md)
- Why the exit code is "bother the user?" not "is anything abnormal?": [Design Principles §7](design-principles.md), [Protocol](protocol.md)
- Terms: [Plain English](plain-english.md)
- Something else broke: [Troubleshooting](troubleshooting.md)
