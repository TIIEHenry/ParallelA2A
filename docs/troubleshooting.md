English | [简体中文](故障排查.md)

---

# Troubleshooting

Look up by what you see. Each item: symptom → cause → what to do.

## broker / a2a

**`a2a` prints "连不上 broker … 退出码 3", but you're sure the broker is running**
The address `a2a` reads comes from `parallel.json` `broker.host:port` (or env `PARALLEL_BROKER`). Check: `a2a up` prints which address it's connecting to; `curl -s http://127.0.0.1:<port>/status`. Common: you changed the port in config and didn't restart the broker, or `PARALLEL_CONFIG` points at another project.

**`a2a` returns `FAILED` + "项目不匹配：这是「X」的 broker，你的配置是「Y」"**
You connected to **another project's broker**. Two projects on this machine share a port. The broker rejected the request and wrote no state, so the other project wasn't polluted, but none of your announce / send / acquire took effect. `a2a up` prints the project name the other side reports. Change this project's `broker.port` in `parallel.json`, restart this project's broker. `init.py` hashes the project name for the default port, so a collision is unusual; when it happens someone probably passed the same `--port` by hand.

**`a2a` returns `FAILED` + "未知消息类型 lane.xxx", and the `known` list has a different prefix**
Same as above, but the other side is an old broker on an incompatible protocol version: it doesn't recognize the `lane.` prefix and doesn't check project. Same fix: change port.

**Broker start prints `Address already in use`**
Same: the port is taken. The broker now prints a hint; follow it and change port.

**`a2a poll` is empty, but the other side says they sent**
Three possibilities: they addressed the wrong recipient lane ID (casing and hyphens must match exactly); you already `poll`ed once and acked (`a2a poll` acks on read; for history, grep `mail.sent` in `dev/parallel/broker-state/journal.jsonl`); they connected to a different broker (see above).

**A few words vanished from the body; lane IDs like `P-W` became empty**
`a2a send G "topic" "body containing \`P-W\`"`: backticks inside double quotes are command substitution to bash. **Quote the body with single quotes.** If the body itself needs a single quote, splice with `'\''`, or write a message file instead.

**`a2a poll 90` in an IDE terminal "looks like it returned immediately" — it didn't**
The terminal tool's block budget defaults to 30 seconds, short of 90, so the command was moved to the background. Set the budget 10 seconds above the wait (`block_until_ms: 100000`). If it's already in the background, `sleep 95` until it finishes, then read the terminal file; **don't** go on to other work.

**Others say I'm "asleep", but I've been `poll`ing**
`poll` does not refresh the heartbeat. Only `announce` does. Each round: `announce` first, then `poll`.

**Can't get a token; `a2a tokens` shows the holder's window closed long ago**
The default 2-hour lease reclaims it automatically. Can't wait: message `G`, `G` runs `a2a break <token>`. You cannot break it yourself.

**Broker restarted; I was in the queue and didn't get it**
The queue is in-process state, gone on restart; token holdings are restored. `acquire` again.

**`a2a` says "未设置车道号"**
`export PARALLEL_LANE=<LANE>`. A newly opened shell needs it again. Putting it in that terminal's rc also works, but several windows sharing one rc will overwrite each other. Better each window exports by hand.

## Ownership gate / commits

**Hook didn't run (no `==> ownership-gate` line on commit)**
`cat "$(git rev-parse --git-path hooks)/pre-commit"` should contain `ParallelA2A` (don't hardcode `.git/hooks/`: when `core.hooksPath` is set, git only runs hooks in that directory, and nothing in `.git/hooks/` runs — `git config --show-origin core.hooksPath` shows who set it). Missing: `bash dev/parallel/bin/guard.sh install-hook`, which installs into the directory git actually runs. If `hooksPath` points outside the repo (global hooks) it refuses and gives two ways out. Present but didn't run: `git commit --no-verify` (don't); or a path inside the hook went stale (after a repo move, `copy` mode relative paths still work; `link` mode needs the symlink target still there).

**Hook calls my own file "unclaimed"**
Most often `codePrefix` / `topLevel` is wrong: `codePrefix: "src/"` but `topLevel` doesn't list `docs/`, so a table row `docs/**` is prefixed to `src/docs/**`. Run `bash dev/parallel/bin/guard.sh map` for global ownership, then fix the config against the table. Next: path casing; the table says `Foo/*.cs` and the file is in a subdirectory (`*` does cross `/`, so that actually matches; but `Foo/*.cs` does not match `Foo/Bar/x.py` — different suffix).

**Hook says "the ownership table has no row for `X`"**
That row's first column doesn't match `laneIdPattern` (default `^(G|[A-Z]+-[A-Z0-9]+)$`). Lowercase lane ID, leading digit, or first column not wrapped in backticks.

**`git commit -- <path>` says the pathspec matched no file known to git**
That's a new file, not tracked yet. `git add <the same paths>` first, then `commit -- <the same paths>`.

**`index.lock` error**
Another window is committing (git holds the lock for the whole hook). Exit 128, first line `fatal: 无法创建 index.lock`: **the ownership gate did not run**. Don't treat this as a block and add `PARALLEL_GUARD=off`. Wait 2 seconds and retry. Your changes are intact in the working tree and the index. **Never delete `.git/index.lock` by hand.**

Two failures to tell apart: exit 128 + `index.lock` = collision, retry; exit 1 + first line `==> ownership-gate（拦截）` = the gate blocked, look at the output for which path belongs to whom.

**I committed, and `git show --stat HEAD` has someone else's files**
Your `commit` had no `-- <paths>`, or the path was too wide (a directory that contained someone else's files). Don't `reset`. Tell `G`; `G` records the ownership mapping in the ledger. The swept content is intact. Next time, pass paths.

**`PARALLEL_LANE` unset, and committing someone else's file went through**
Known design trade-off: with no lane ID the gate can't tell who you are, so a single-lane commit can only name the owner and leave it to you. So `export PARALLEL_LANE` is not optional. Cross-lane still blocks.

**`G`'s commit blocked "spans 3 lanes"**
Deliberate. `G` has to confirm too. Narrow the paths and commit in several shots; if you really need one commit that wide, `PARALLEL_GUARD=off git commit …`.

**Gate says "闸判不了（退出码 N），本次放行"**
The gate failed open. This is **not** "you went out of bounds". Don't change the commit paths. Read the Python traceback on stderr: usually `parallel.json` isn't valid JSON, `python3` isn't on PATH, or the collaboration-rules file was moved. Fix, then run `guard.sh selftest`.

Out-of-bounds is exit `10`; only that blocks. `1` (uncaught Python exception), `127` (`python3` not found), `141` (output closed early by `| head`) all allow and print this warning.

**Gate keeps printing "HEAD 尚无 parallel.json，本次按工作区配置判定（仅用于首次接入）"**
That line should only appear during integration. If it stays, `parallel.json` is not in the repo (gitignored, or omitted from the integration commit). Then `hardRules`, `wideThreshold`, `arbiterLane` all come from the workspace, and any lane can change a line and change the gate. `git add <laneDir>/parallel.json` and commit it.

**`G` approved a temp grant, and the lane's commit is still blocked**
Same reason as the ownership table: the gate reads `grants.json` from HEAD; `guard.sh grant` only writes the workspace. `G` needs `git add <laneDir>/grants.json && git commit -- <laneDir>/grants.json`. The first issue is still an untracked file; `commit -- <path>` won't see it, so skip `add` and it doesn't land.

**The same lane edits that file a second time and is blocked again**
That's how it's designed: a temp grant lets you through once. When the requester commits, the `commit-msg` hook writes `Parallel-Grant: <id>`, and the gate treats the grant as consumed. Need to edit again: request again. §3.1's wording is "during this change", not "it belongs to them from now on".

**The grant is written but doesn't take effect; the gate says "临时归属授权文件无效"**
`grants.json` is malformed (missing `id` / `lane` / `path` / `reason`, or `version` wrong, or `path` has a wildcard). Note this is a **block**, not fail-open: a bad grant file is "policy invalid". Silently treating it as "no grant" would show the requester "you don't have permission" rather than "the file is broken", which is the hardest class to debug. `guard.sh lint` reports which field is wrong, one by one.

**What if the `commit-msg` hook isn't installed**
The `Parallel-Grant:` trailer is never written, so a used grant is never reclaimed and stays in force. `guard.sh install-hook` installs `pre-commit` and `commit-msg` together; an old repo that only has the former: run it once more.

**Changed the ownership table, and the lane says it's still blocked**
The gate judges by the ownership table and `parallel.json` **already committed in HEAD**. A workspace edit that isn't committed does not exist for it (`lint` and `map` are what read the workspace). Deliberate: the working tree and the index are shared, anyone can write them; reading those is letting any lane change a line and grant itself. After `G` commits the table, the next commit from the affected lane takes it. In this situation the gate prints "the ownership table has uncommitted changes; this time judging by the committed copy in HEAD".

**`guard.sh lint` says some file has 「没有唯一写者」**
Two ownership entries of equal specificity cover the same file (e.g. two wildcards both cover it); the gate cannot decide who the writer is. This isn't some lane's fault. `G` changes the table: make one entry more specific (write the filename), or drop that path from the other row. "Exact path beating wildcard" is not ambiguity; `lint` doesn't report it.

**`guard.sh selftest` fails**
Selftest runs in a throwaway repo, independent of your project config. Failure means the tools themselves are wrong (mixed versions, or someone edited them). `copy` mode: re-run `init.py <repo root>` once (no `--force`, only refreshes `bin/`).

## Lane behavior

**New window, only the lane ID, and the agent asks what I want it to do**
First confirm `dev/parallel/职责/<LANE>.md` exists; a bare ID and a short start line only match a registered lane. If it exists, `AGENTS.md` has no bootstrap snippet, or the IDE rule isn't installed. `grep ParallelA2A AGENTS.md`, `ls .cursor/rules/`. Claude Code reads `CLAUDE.md` — symlink: `ln -s AGENTS.md CLAUDE.md`.

**Agent started, but the window title is not the lane ID**
Renaming the session is a client capability, not a shell capability. Confirm the client exposes a session-rename tool to the agent; if it doesn't, rename the title by hand. Collaboration itself still starts normally. Don't use OSC escapes to change the terminal title. That is not the chat-window title.

**Agent delivered and ended the conversation**
`@` `dev/parallel/待命循环.md` at it. It re-enters `announce` + `poll 90`. This is normal; that file is written for this. To see **which** windows stopped, don't flip through them: `bash dev/parallel/bin/guard.sh roster` lists them all at once.

**I don't know how many windows never came up / are stuck**
Run `bash dev/parallel/bin/status` yourself (`--watch` to keep looking). `a2a lanes` doesn't help: it only lists lanes that have `announce`d; a window never opened doesn't appear there at all. `status` takes §3 ownership table and `职责/` as the expected roster and compares it to who actually showed up. How to read the output: [Status](status-guide.md).

**`status` and `点名.md` disagree**
Not a contradiction: freshness. Each round `G` runs the same judgment (`guard.sh roster --write`) and writes it to `dev/parallel/broker-state/点名.md` — that's what it saw last round. You running `status` is now.

**`status` says "不是接入过 ParallelA2A 的仓库"**
Wrong directory. `cd` to the repo root, or `bash <repo>/dev/parallel/bin/status -C <repo>`.

**`roster` says the broker is unavailable, but you remember starting it**
Two possibilities. One: that port is **another project's** broker (the usual case with several projects on one machine). `roster` names the project it reports; change `broker.port` in `parallel.json`. Two: the port in `parallel.json` isn't the one that's actually up. `a2a up` prints the address it connects to and the other side's project name together.

**Agent in the standby loop writes me a summary every round**
Any text aimed at the user ends the turn. `@` `待命循环.md` again; section 4 is about this. If it keeps happening, switch to a model that follows instructions more stably.

**Two lanes each wrote a version of the same thing**
That thing has no unique writer. `G` picks one of three: give it to one lane, add a token, or change it to "one registry, one lander".

**A lane says "there's a bug in an out-of-table file, I can't fix it" and stops**
It did the right thing. It should message `G` for a temp grant (collaboration rules §3.1); move only after `G` approves. If it neither messaged nor went on to other work, `@` the standby loop.

**Tests are red, and the red is someone else's file**
Don't fix it. `a2a send <owner> 'tests red' '<file>:<line> what you see'`. Owner unknown: send `G`.

## Integration / config

**`init.py` says "keeping existing …" and didn't update my collaboration rules**
Deliberate: after integration, template products belong to `G`; re-running `init.py` only refreshes `bin/`. To reset one file, delete it and run again, or `--force` (overwrites **all** template products; use with care).

**Config not found (broker start line `config=（未找到配置，使用默认值）`)**
Search order (`a2a` / `broker.py` / `lint` / `map`): `PARALLEL_CONFIG` → `<repo>/dev/parallel/parallel.json` → `<repo>/.parallel/parallel.json` → `<repo>/parallel.json` → the unique "self-identifying" `parallel.json` within two levels (`laneDir` equals the directory it's in). Gate commands `hook` / `review` **do not look at `PARALLEL_CONFIG`**; order is `git config parallel.config` → the three fixed locations → unique self-identifying. `install-hook` pins the current config path into `git config parallel.config`. A project that changed `laneDir`: re-run `install-hook`.

**Commit says "HEAD 里的配置有歧义"**: HEAD has more than one self-identifying `parallel.json` (any lane can commit one on its own turf). The gate blocks rather than guessing. The Arbiter runs `guard.sh install-hook` and pins the right one.

**`link` mode, and the library directory was moved**
`dev/parallel/bin` in the target repo is a symlink, now stale. Re-run `init.py <repo root> --mode link --force`, or switch back to `copy`.

**Several projects on one machine**
Each its own port (`broker.port`); `PARALLEL_LANE` is per-shell, so windows of different projects don't affect each other; a global `PARALLEL_BROKER` / `PARALLEL_CONFIG` will cross projects. Better not set them globally.
