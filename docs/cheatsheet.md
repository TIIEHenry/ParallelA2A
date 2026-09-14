English | [简体中文](速查卡.md)

---

# Cheatsheet (one page, for a lane)

```bash
cd "$(git rev-parse --show-toplevel)"
export PARALLEL_LANE=<LANE_ID>                      # without this, the hook can't tell who you are
alias a2a="$PWD/dev/parallel/bin/a2a"
```

## Starting a new window

First message: only the registered lane ID, e.g. `I-CORE`. `I-CORE start` or `I am I-CORE` also work. The full form `Your responsibility is I-CORE` is still supported. When the client can rename the session, the agent sets the title to `I-CORE`; if it can't, that doesn't block starting.

## Six bootstrap steps (协作规则 §0)

1. Read `dev/parallel/协作规则.md`.
2. Read `dev/parallel/职责/<LANE_ID>.md`.
3. `git status --short` — other people's changes are normal. **Don't touch them.**
4. `a2a brief` (your one-pager) → `a2a announce 进行中 "one sentence"` → `a2a poll`.
5. `cp dev/parallel/车道/_模板.md dev/parallel/车道/<LANE_ID>.md`, fill goals and plan.
6. Work: each step → tick the ledger → `a2a announce 进行中 "…" [tokens you hold]` → `a2a poll` → the moment you settle something others are waiting on, `a2a send`.

## Broker

| What you want | Command | Notes |
| --- | --- | --- |
| Heartbeat / status | `a2a announce 进行中 "…" [tokens…]` | Each round. `poll` does not refresh heartbeat. Named tokens renew. Status is one word from the templates: `进行中` / `阻塞` / `待交付` / `已交付` / `待命` |
| Take mail | `a2a poll` / `a2a poll 90` | Number only. After mail arrives, quiet 10s and batch. Ack on print. `attempts: 2` is a redelivery, not a new letter. If piping, write to disk first. Last line has others' token/status changes and your empty-poll count |
| Wait for several replies | `a2a poll 90 --from I-CORE,I-UI` | Bounded: returns when all have replied; on timeout names who's missing. The only allowed "wait for a reply" |
| Look, don't take | `a2a peek` | |
| Who am I, what can I edit | `a2a brief` | Read-only. Your ownership row, role/ledger, commit command, tokens, how to wait each round |
| Transcript | `a2a transcript [--since ISO]` | Markdown of tokens, messages, status changes. Works with the broker offline |
| Short message | `a2a send G 'Topic' 'Body'` | **Body in single quotes.** Send and move on |
| Take a token | `a2a acquire StructuralToken 30 "reason"` | Don't get it → do something else. Don't go out of bounds |
| Return a token | `a2a release StructuralToken` | Return all of them at delivery |
| Tokens / who's awake | `a2a tokens` / `a2a lanes` | Check `likelyAwake` before blocking |
| Ping | `a2a up` | |

Exit codes: `0` ok · `1` rejected · `2` bad usage · `3` **broker down → files, don't retry, don't start your own**

## Will anyone still read this in three days?

- Yes → write a file `dev/parallel/消息/<YYYY-MM-DD>-<FROM>-致-<TO>-<TOPIC>.md` (format in `消息/README.md`)
- No → `a2a send`

Both are **send and move on**. Replies go in the "Reply" section at the end of the same file.

## Commits (the only valid form)

```bash
bash dev/parallel/bin/guard.sh verify              # gate check + project verify
git add <new files>                                # only untracked new files need this
git commit -m "what landed and what that establishes" -- <my paths...>
git show --stat HEAD                                # should be only my files
```

`index.lock` error → wait 2 seconds and retry. The change isn't lost. **Never delete the lock by hand.**

## Absolutely never

`git add -A` · `git add .` · `git commit -a` · `commit` without `--` · `push` · `stash` · `checkout` · `reset` · `restore` · `clean` · any byte outside your ownership · other people's test assertions · drive-by rename/format · stop and wait for a reply · assume you have a token during fallback · start the broker yourself

## Bug in a file you don't own?

Don't edit it. Message `G` for a temp grant: which file, what change, why you. Move only after `G` replies yes **and** `grants.json` is in HEAD (`git log -1 -- dev/parallel/grants.json` shows it). A reply without a commit still gets blocked by the gate.

## Delivery (stay online)

```bash
bash dev/parallel/bin/guard.sh verify && git commit -m "…" -- <paths>
# write Delivery Notes in the ledger
a2a announce 待交付 "what I delivered"             # announce 已交付 only after G says tests are green
a2a release <each token you hold>
# standby loop:
a2a announce 待交付 "standby"                      # status follows the ledger: 待交付 / 已交付 / 阻塞
a2a poll 90                                        # terminal block budget 100s; mail → handle; none → one self-directed task; back to announce
```

Only one stop condition: **the user explicitly says stop**. Want to report progress? Write it in the ledger, not to the user.

## Stuck, and only the user can unstick it

`a2a announce 阻塞 "<waiting for what>"`. In the ledger's Decision Record, write the exact five characters **`待用户裁决`**, then one sentence. Message `G`. Keep looping — don't stop and wait, don't speak to the user. Those five characters are what `G` reads at roll call: write them and G puts it in front of the user. A paraphrase ("needs user confirmation") isn't recognized, and that blocker never gets handled.
