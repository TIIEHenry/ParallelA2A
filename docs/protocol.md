English | [简体中文](协议.md)

---

# Protocol: broker messages, client exit codes, fallback table

The broker follows the JSON-RPC binding of [A2A protocol v1.0](https://a2a-protocol.org/v1.0.0/specification/). `a2a` is a thin wrapper; any HTTP client can talk to it. Sequence for one token fight and a mail delivery: [Architecture §3](architecture.md#3-broker-messages-one-token-fight). Fallback flow: [Architecture §6](architecture.md#6-fallback-when-the-broker-is-down).

## Endpoints

| Path | Method | Use |
| --- | --- | --- |
| `/.well-known/agent-card.json` | GET | Agent card: name, ten skills, JSON-RPC endpoint |
| `/status` | GET | Human-readable overview: `project` (which project this broker belongs to) + token holdings + each lane's state |
| `/a2a/v1` | POST | JSON-RPC 2.0, only `SendMessage` |

## Request shape

```json
{
  "jsonrpc": "2.0", "id": "any",
  "method": "SendMessage",
  "params": {
    "message": {
      "messageId": "uuid", "role": "ROLE_USER",
      "parts": [{"data": {"type": "lane.token.acquire", "lane": "I-CORE",
                          "token": "StructuralToken", "waitSeconds": 30, "reason": "change the hasher"},
                 "mediaType": "application/json"}]
    },
    "configuration": {"returnImmediately": true}
  }
}
```

`parts` must contain one DataPart (`data` is an object), dispatched on `data.type`.

**`data.project`** (optional; `a2a` always sends it): the client's project name (from `parallel.json`). Before dispatch the broker compares it to its own `project`; mismatch → `FAILED` "项目不匹配", **no state written** — a safeguard when two projects on the same machine collide on a port. A hand-written curl that omits the field is allowed through.

Wait duration: `data.waitSeconds` if given; otherwise `configuration.returnImmediately=true` → 0, `false` (the spec default) → `broker.defaultBlockingWait`. Any wait is clamped by `broker.maxWaitSeconds`.

## Response shape

```json
{"jsonrpc": "2.0", "id": "…", "result": {"task": {
  "id": "uuid", "contextId": "uuid",
  "status": {"state": "TASK_STATE_COMPLETED", "timestamp": "…Z"},
  "artifacts": [{"artifactId": "uuid", "name": "lane.token.acquire.response",
                 "parts": [{"data": {…}, "mediaType": "application/json"}]}],
  "history": [], "metadata": {"parallel.messageType": "lane.token.acquire"}
}}}
```

Success or failure is `result.task.status.state`: `TASK_STATE_COMPLETED` / `TASK_STATE_REJECTED` (business reject: token held, non-holder release, non-Arbiter break) / `TASK_STATE_FAILED` (bad params: unknown token, missing lane, unknown type, project mismatch). Result is in `result.task.artifacts[0].parts[0].data`.

## Message types

| `type` | Required | Optional | Returns |
| --- | --- | --- | --- |
| `lane.token.acquire` | `lane`, `token` | `waitSeconds`, `leaseSeconds`, `reason` | `holder`, `leaseSeconds`, `expiresAt`; on reject: `holder`, `heldSince`, `queue` |
| `lane.token.release` | `lane`, `token` | | `released`, `nextInQueue` |
| `lane.token.break` | `lane` (must be the Arbiter), `token` | `adminToken` (required when the broker has an admin token on) | `brokenFrom` |
| `lane.token.list` | | | `tokens{name: {holder, since, reason, expiresAt, holderIdleSeconds, holderState, queue}}` |
| `lane.mail.send` | `to` | `from` (default `lane`), `subject`, `body`, `ref` | `messageId`, `queueDepth`, `recipientLastSeenSeconds` |
| `lane.mail.poll` | `lane` | `waitSeconds`, `settleSeconds` (default `broker.settleSeconds`), `fromLanes[]` | `messages[]` (each with `claimId`, `attempts`), `count`, `redelivered`, `ackWithinSeconds` (**claim-style**, below); `events[]` (others' token/state changes since last poll), `emptyPolls` (consecutive empty rounds); with `fromLanes` also `waitedFor[]`, `missing[]`; when a batch settled, `settledSeconds` |
| `lane.mail.ack` | `lane`, `claimIds[]` | | `acked`, `stale` (count that didn't match the current claim), `remaining` (idempotent) |
| `lane.mail.peek` | `lane` | | `messages[]` (claimed-not-acked flagged `claimed: true`; **no** `claimId`, so you cannot ack off a peek), `count` (does not consume) |
| `lane.lane.announce` | `lane` | `state`, `note`, `heldTokens[]` | `pendingMessages` (includes claimed-not-acked); with `heldTokens` also `renewed[]`, `notRenewed{}`; tokens you hold but didn't name are in `holdingUnannounced[]` |
| `lane.lane.list` | | | `lanes{id: {state, note, idleSeconds, likelyAwake, pendingMessages, emptyPolls}}` |

List fields (`heldTokens`, `claimIds`, `fromLanes`) take a JSON array or a comma-separated string; whitespace around elements is stripped.

Semantics:

- **poll batches**: a `poll` with `waitSeconds > 0` does not return on the first message. It waits until `settleSeconds` (default `broker.settleSeconds` = 10) with no new mail, then hands over the batch; `0` returns as soon as there is any. Lanes' turns are staggered: A's mail arrives, you wake at once, B's mail arrives 3 seconds later, and the agent burns two full rounds for two messages — this shape came from agentchat. A `waitSeconds = 0` peek does not batch.
- **poll directed wait**: with `fromLanes`, it is satisfied only when **all** those lanes have sent (and then been quiet `settleSeconds`); at `waitSeconds` if they haven't all arrived, it returns whatever it has and `missing[]` names who's absent. This does not break "don't block on a reply" — the block is bounded, and at the deadline it says who's missing, so a deadlock degrades to one wasted wait. The Arbiter waiting until several lanes are in before running integration tests uses this instead of polling `lanes` over and over.
- **events ride with poll**: `events[]` is what **someone else** did since this lane's last `poll` — a token taken / released / expired / broken, a lane changing state (heartbeats don't count; no state change, not recorded). Events themselves **do not wake** a waiting poll — burning a round for "someone released a token" isn't worth it; they hitch a ride on mail or timeout. Your own actions are not sent back; already-sent events are not sent again (cursor is on the broker; no ack). One stream; the agent does not have to remember to go look at `tokens` / `lanes`.
- **empty-round count**: `emptyPolls` = how many consecutive `waitSeconds > 0` `poll`s this lane came back empty, with no send / acquire or release / state or note change in between. Any of those resets it. `lane.lane.list` has it too, for the Arbiter to see who's spinning in place. It's the mechanical version of "two consecutive zero-output rounds is not allowed": the number sits on the last line of `a2a poll`; nobody has to count in their head.

- **acquire is FIFO**: waiters get it in arrival order; a wait that times out leaves the queue. A holder acquiring again is a **renewal**. Inside the queue it's **one ticket per request**; the `queue` field reported outward is lane names, deduped in arrival order. The same lane firing `acquire` twice (an agent that thinks the command hung and reruns it) takes two tickets; the first to return does not take the other's place.
- **lease**: `leaseSeconds` defaults to `broker.leaseSeconds` (2 hours); on expiry it's reclaimed and a `token.expired` journal line is written. **Waiters wake at the moment the lease expires**, rather than sleeping until their own `waitSeconds` times out and then discovering the token is free.
- **heartbeat renews**: `heldTokens` named in `announce` that this lane actually holds push the lease out a full period (length is the `leaseSeconds` from the original acquire). Both conditions required, otherwise no renew: **must name it** (not naming = you don't even remember you're holding it; the broker reminds you in `holdingUnannounced`), and `state` **exactly equal, whole string**, to any item in `broker.noRenewStates` does not renew (default `"待交付"` / `"已交付"` / `"待命"`). The second is so a token forgotten after delivery expires on the lease, instead of being renewed forever by a standby-loop heartbeat every 90 seconds. Exact match means **`state` should be one word**; put the sentence in `note`. Written as "in progress, first batch delivered" it will not be mistaken for a no-renew state; written as "done" it also will not — synonym bypass is the inherent cost of free text, constrained only by the rules and the wording in `a2a help`.
- **delivery is claim → ack, not delete-on-read**: `poll` only **claims** — the message stays in the mailbox, stamped with claim time and a new `claimId`. The client actually deletes it by `ack`ing that `claimId` within `broker.ackSeconds` (default 60); no ack, the next `poll` redelivers as-is, `attempts` +1, `redelivered` counted, a new `claimId`. **Ack is by `claimId`, not `messageId`**: otherwise a late ack from the first claimer would delete the copy the second claimer is reading; an ack that doesn't match the current claim is a no-op (`stale`). The same message **may arrive twice, but will not vanish** — that direction was deliberate: `poll` used to empty and persist before returning the HTTP response, and a curl drop at that moment (the terminal tool moved the command to the background and killed it, `--max-time` fired) left only a journal line. A waiting `poll` also wakes at the moment someone else's claim expires.
- **when `a2a poll` acks**: automatically, after a complete print. That stops "the response arrived but the process was killed before printing"; **it does not stop `a2a poll | head`** — a small payload fits in the pipe buffer in one `write`, `printf` returns success, `head` closes the read end, the kernel drops the rest, and the writer never knows. So "write fully to disk, then filter" still stands. To own the ack timing (confirm after handling; handling may exceed `ackSeconds`) use `a2a poll --no-ack` then `a2a ack <claimId,…>`. Broker dropping during ack is a warning only, not exit 3 — you already have the mail.
- **mailbox persists**: in `stateDir/broker-state.json`, claim state with it; after restart, expired claims redeliver as usual. `journal.jsonl` (append-only) keeps the full `mail.sent / mail.claimed / mail.acked` trail.
- **wait queues do not persist**: after a broker restart, token holdings are restored, the queue is empty, waiters must `acquire` again.
- **no auth**: the `lane` field is self-reported; each window is expected to set `PARALLEL_LANE` itself. Bind loopback only.
- **admin token** (optional): the window that started the broker `export PARALLEL_ADMIN_TOKEN=<random>`; after that `lane.token.break` must carry the same `adminToken`, and "I am the Arbiter" is no longer enough. **It is not a security boundary** — under the same Unix user `/proc/<pid>/environ` is readable — just one more door so an agent stuck waiting on a token cannot reason its way to `PARALLEL_LANE=G a2a break`. Not committed, not written to a file, not in the journal; `a2a` feeds the payload to curl on stdin, so the token does not appear in `ps` argv. Unset: fall back to checking the self-reported lane ID; the broker prints a line at startup.

## `a2a` client

| Subcommand | Type |
| --- | --- |
| `announce <state> [note] [tokens…]` | `lane.lane.announce` (after the note come `heldTokens`; if the second argument happens to be a token name, it's treated as a token) |
| `poll [sec] [--no-ack] [--from A,B] [--settle sec]` | `lane.mail.poll`, then automatic `lane.mail.ack` after print; `--no-ack` skips that. On stderr, a final plain-language line lists events, `missing`, consecutive empty rounds |
| `brief [lane]` | Does not go through the broker (only GET `/status`; skip if offline): this lane's one-pager — its ownership-table row, where role/ledger live, the commit command, token usage, how to wait each round, discipline; the Arbiter gets two extra checkpoint lines |
| `transcript [--since ISO]` | Does not go through the broker: `broker.py --transcript`, renders the journal as a Markdown minutes (token table, message table, full trail) |
| `ack <claimId>[,…]` | `lane.mail.ack` (with `poll --no-ack`) |
| `peek` | `lane.mail.peek` |
| `send <lane> <subject> <body>` | `lane.mail.send` |
| `acquire <token> [sec] [reason]` | `lane.token.acquire` |
| `release <token>` | `lane.token.release` |
| `break <token>` | `lane.token.break` (sends env `PARALLEL_ADMIN_TOKEN`) |
| `tokens` / `lanes` | `lane.token.list` / `lane.lane.list` |
| `card` / `up` | GET agent card / GET `/status` liveness check |

Output is two lines or more: first line is the state with the `TASK_STATE_` prefix stripped, then the JSON of `data`.

Exit codes:

| Code | Meaning | What to do |
| --- | --- | --- |
| `0` | COMPLETED | Continue |
| `1` | REJECTED / FAILED | Read `data`. Token held → do something else, don't go out of bounds |
| `2` | Usage error / `PARALLEL_LANE` unset | Fix the command |
| `3` | Broker unavailable | **Fall back to files** (table below). Don't retry. Don't start a broker yourself |

## Roll-call exit codes (`guard.sh roster` / `bin/status`)

Both entry points run the same judgment. The difference is who runs it: the Arbiter uses `guard.sh roster --write` (once a round, result lands in `broker-state/点名.md`); a human uses `bin/status` (on demand; `--watch` stays on it; how to read the output: [Status](status-guide.md)).

Roll call is not the gate. Its exit code answers a different question: **should we bother the user?** So it does not use the gate's fail-open mapping "anything but `10` is allow".

| Code | Meaning | What the Arbiter should do |
| --- | --- | --- |
| `0` | Nothing the user has to do | `--write` the file only. **Don't** tell the user "all clear" — that sentence's only effect is ending the turn |
| `1` | A window never came up / stopped / a ledger says `待用户裁决` | Finish this round's work, say it once at the end of the turn |
| `2` | Usage error | Fix the command |
| `3` | Broker unavailable | Actual roster unknown, roll call incomplete — get the broker back first |

What the three `1` cases share: **nothing the Arbiter does helps**. Only the user can open a window, `@` the standby loop back, or decide. Everything else (whether to break a token, unclosed mail, tables incomplete) is inside the Arbiter's authority — it goes into the output, not the exit code.

On exit `3` it **will not** report "全员在岗". The actual roster is unique to `lane.lane.list`; there is no file equivalent (see the last row of the table below). Fake green here means a window that never started stays undiscovered.

## Fallback table (broker down)

| Capability | Broker up | Fall back to files |
| --- | --- | --- |
| Token | `acquire` | Message file to the Arbiter; **wait for written approval before you touch anything**. Do not assume you hold it |
| Short message | `send` | Message file, send and move on |
| Receive | `poll` / `peek` | Scan `<laneDir>/消息/` for files addressed to you |
| State | `announce` | Ledger header "状态" field |
| Who's awake | `lanes` | Can't see; during fallback everything is async |

After the broker is back, the Arbiter reconciles: `acquire` into the broker the tokens already issued on paper. The file record wins.
