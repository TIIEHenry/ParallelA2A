English | [简体中文](架构.md)

---

# Architecture diagrams

All diagrams are Mermaid, committed with the prose. If rendering is off, the node names in the source still make sense.

## 1. Overall: who sits where, what they touch

```mermaid
flowchart TB
    subgraph windows["AI windows (one lane ID each, PARALLEL_LANE)"]
        G["G · Arbiter lane<br/>always 1"]
        L1["I-CORE"]
        L2["I-UI"]
        L3["P-W"]
        Ln["…"]
    end

    subgraph repo["One repo root · one branch (no worktrees / branches / merges)"]
        direction TB
        idx[("Shared .git/index")]
        hook["pre-commit hook<br/>guard.sh hook → ownership.py"]
        subgraph lanedir["dev/parallel/"]
            rules["协作规则.md<br/>§3 ownership table (parsed)"]
            duty["职责/<LANE>.md<br/>G writes, lane reads"]
            ledger["车道/<LANE>.md<br/>each lane writes its own"]
            msgs["消息/<DATE>-<FROM>-致-<TO>-<TOPIC>.md"]
            cfg["parallel.json"]
            state[("broker-state/<br/>gitignored")]
        end
        code["Code / doc paths exclusive to each lane"]
    end

    broker["broker.py<br/>127.0.0.1:8765 · A2A v1.0<br/>Token arbitration · mailbox · heartbeat"]

    G -- "Only G starts it, one copy" --> broker
    G -- "Maintains" --> rules
    G -- "Writes" --> duty
    windows -- "a2a announce / poll / send / acquire" --> broker
    broker --> state
    windows -- "Read" --> rules
    windows -- "Read their own" --> duty
    windows -- "Write their own" --> ledger
    windows -- "Write (lane ID in the name)" --> msgs
    windows -- "Write only their table paths" --> code
    windows -- "git commit -- <paths>" --> idx
    idx --> hook
    hook -- "Parses" --> rules
    hook -- "Reads" --> cfg
```

Point: **the broker is the only runtime process, and it is optional**. Strip the broker out; what remains (files + git) is still the full protocol.

## 2. Channel layers: what goes which way

```mermaid
flowchart LR
    Q{"Will anyone still<br/>read this in 3 days?"}
    Q -- "Yes" --> F["Message file<br/>dev/parallel/消息/…md<br/>In git blame; survives a crashed window"]
    Q -- "Only need an answer now" --> B["Broker mailbox<br/>a2a send / poll<br/>Seconds; delete after claim+ack; audit log"]
    T{"Need exclusivity?<br/>(only one writer at a time)"}
    T -- "Yes, broker up" --> TK["a2a acquire token<br/>Atomic, FIFO, leased"]
    T -- "Yes, broker down" --> TF["Message file to G<br/>Hold only after G's written yes"]
    S["State / heartbeat"] --> A["a2a announce<br/>Refreshes lastSeen → likelyAwake"]
    S --> LG["Ledger header「状态」<br/>you already maintain this"]

    style F fill:#eef,stroke:#66a
    style B fill:#efe,stroke:#6a6
    style TK fill:#efe,stroke:#6a6
    style TF fill:#eef,stroke:#66a
```

Blue is the file layer (required). Green is the broker layer (speed). Every green capability has a blue equivalent. That is the structural guarantee that everything still works when the broker is down.

## 3. Broker messages: one token fight

```mermaid
sequenceDiagram
    autonumber
    participant A as I-CORE window
    participant B as I-BUILD window
    participant K as Broker (127.0.0.1)
    participant G as G window

    A->>K: SendMessage{type: lane.token.acquire, token: StructuralToken, waitSeconds: 0}
    K-->>A: Task COMPLETED {holder: I-CORE, expiresAt: +2h}
    Note over K: Writes broker-state.json + journal.jsonl

    B->>K: SendMessage{type: lane.token.acquire, token: StructuralToken, waitSeconds: 30}
    Note over K: Token held, B queued FIFO, Condition.wait
    B->>K: (HTTP request blocks in wait)

    A->>K: SendMessage{type: lane.token.release}
    K-->>A: COMPLETED {released: true, nextInQueue: I-BUILD}
    Note over K: notify_all → B's condition true
    K-->>B: COMPLETED {holder: I-BUILD}

    A->>K: SendMessage{type: lane.mail.send, to: I-BUILD, subject: Spec, body: …}
    K-->>A: COMPLETED {queueDepth: 1, recipientLastSeenSeconds: 3}
    Note over A: Send and move on; don't wait for a reply

    B->>K: SendMessage{type: lane.mail.poll, waitSeconds: 90}
    K-->>B: COMPLETED {messages: [1 item], count: 1}
    Note over K: Mailbox consumed; journal.jsonl keeps history

    G->>K: SendMessage{type: lane.token.break, lane: G}
    K-->>G: COMPLETED {brokenFrom: I-BUILD}
    Note over G: Only the Arbiter can force-break a stuck token<br/>(adminToken if configured)
```

Every request is the same JSON-RPC method `SendMessage`, routed by DataPart `type`. Every response is an A2A `Task`; success or failure is `status.state`. See [Protocol](protocol.md).

## 4. Commit path: shared index and ownership gate

```mermaid
flowchart TB
    W["Workspace: half-finished files from a dozen lanes mixed together"]
    IDX[("Shared .git/index<br/>Other people's git add sits here")]
    W -- "git add my new files" --> IDX

    C1["git commit -m … <b>-- my paths</b>"]
    C2["git commit -m … (no paths)"]
    C3["git add -A / git commit -a (banned)"]

    IDX --> C1
    IDX --> C2
    IDX --> C3

    TMP[("Temporary index git builds<br/>only the named paths")]
    C1 --> TMP
    C2 -- "Whole index, including theirs" --> HOOK
    C3 -- "Whole workspace" --> HOOK
    TMP --> HOOK

    HOOK["pre-commit → guard.sh hook → ownership.py hook<br/>git diff --cached is what will be committed"]
    HOOK --> R{"Verdict"}
    R -- "Hard rule hit, not the assigned lane" --> X1["Block: only X may edit"]
    R -- "PARALLEL_LANE unset and spans ≥2 lanes" --> X2["Block: you're taking their work"]
    R -- "Spans ≥ wideThreshold lanes" --> X3["Block: explicit confirm (G too)"]
    R -- "A path outside my ownership" --> X4["Block and name the owner<br/>(G: warn only)"]
    R -- "All inside ownership" --> OK["Allow → lands on main"]
    R -- "Gate itself crashed" --> OPEN["Fail-open: allow and alarm"]
    ESC["PARALLEL_GUARD=off"] -. "Escape hatch" .-> OK

    style X1 fill:#fdd,stroke:#c33
    style X2 fill:#fdd,stroke:#c33
    style X3 fill:#fdd,stroke:#c33
    style X4 fill:#fdd,stroke:#c33
    style OK fill:#dfd,stroke:#3a3
```

The key is the **temporary index** in the middle: pathspecs after `--` make git build an index of only those paths before the commit, and that is what the hook sees. That is why "only `git add` your own paths" is not enough, while "commit with paths" is.

## 5. Lane lifecycle

```mermaid
stateDiagram-v2
    [*] --> Bootstrap : New window gets registered lane ID X
    Bootstrap : Title set to X (if the client can)<br/>§0 six steps: read rules → read role → check workspace<br/>→ announce check-in → create ledger → start
    Bootstrap --> Working
    state Working {
        [*] --> ExecuteStep
        ExecuteStep --> CheckOffLedger
        CheckOffLedger --> PollMail
        PollMail --> Broadcast : Settled something others wait on
        Broadcast --> ExecuteStep
        PollMail --> ExecuteStep : Empty / handled
    }
    Working --> Blocked : Depends on others and cannot bypass
    Blocked --> Working : Proceed on the old assumption, mark the dependency<br/>(don't stop and wait)
    Working --> Delivery : Definition of done met
    Delivery : guard.sh verify → commit -- paths<br/>→ delivery notes → announce 待交付 → release every token
    Delivery --> StandbyLoop
    state StandbyLoop {
        [*] --> AnnounceHeartbeat
        AnnounceHeartbeat --> Poll90
        Poll90 --> HandleMail : Mail
        HandleMail --> AnnounceHeartbeat
        Poll90 --> AutonomousTask : Timeout, no mail
        AutonomousTask --> AnnounceHeartbeat
    }
    StandbyLoop --> [*] : Only if the user explicitly says stop
```

Delivery is not a terminal state. The standby loop turns a window agent from "deliver and go offline" into half-resident; that is what makes second-scale cross-lane follow-up possible.

## 6. Fallback when the broker is down

```mermaid
flowchart TB
    CALL["a2a <any subcommand>"] --> UP{"Broker reachable?"}
    UP -- "Yes" --> RPC["Normal RPC, exit 0/1"]
    UP -- "No" --> D3["Exit 3 + print the fallback table"]
    D3 --> N1["Don't retry"]
    D3 --> N2["Don't start your own broker<br/>(that's G's job; several people starting collide on the port)"]
    D3 --> N3["Ledger line: 'broker down, fell back'"]
    D3 --> SW{"What do you need?"}
    SW -- "Token" --> T["Message file to G<br/><b>Hold only after G's written yes</b>"]
    SW -- "Send" --> M["Message file, send and move on"]
    SW -- "Receive" --> P["Scan 消息/ for files addressed to you"]
    SW -- "State" --> S["Ledger header「状态」"]
    SW -- "Rendezvous" --> A["Don't. Fallback is all async"]
    T & M & P & S & A --> GO["Keep working"]
    REC["Broker back"] --> ACC["G reconciles: tokens already issued on paper<br/>acquire into the broker; files win"]

    style T fill:#ffd,stroke:#a80
```

The yellow cell is the only hard constraint during fallback: without atomic arbitration, two people each write a request file, git reports no conflict, and both think they have it, so only G's written approval counts. Prefer one round late over double-issue.

## 7. Integrating a project

```mermaid
flowchart LR
    LIB["ParallelA2A/<br/>bin/ + templates/"]
    INIT["python3 bin/init.py <repo root><br/>--project --tokens --verify"]
    LIB --> INIT
    INIT --> T1["dev/parallel/bin/<br/>(copy / link symlink)"]
    INIT --> T2["dev/parallel/parallel.json"]
    INIT --> T3["Rules · standby loop<br/>roles/roster · roles/G · templates"]
    INIT --> T4["AGENTS.md bootstrap snippet<br/>.cursor/rules/…mdc"]
    T3 --> FILL["G fills three tables:<br/>§3 ownership · §5 tokens · §9 waves<br/>+ one role spec per lane"]
    T2 --> PFX["If there's a code prefix, set<br/>ownership.codePrefix / topLevel"]
    FILL & PFX --> CHK["guard.sh selftest<br/>broker.py --selftest<br/>guard.sh map (source files outside the table)"]
    CHK --> HK["guard.sh install-hook"]
    HK --> RUN["G window: python3 …/broker.py<br/>Each lane, new window: just the lane ID X"]
```

## 8. Code module relationships

```mermaid
flowchart LR
    subgraph bin
        cfg["pa_config.py<br/>Finds parallel.json, merges defaults"]
        brk["broker.py"]
        own["ownership.py"]
        gd["guard.sh<br/>review/verify/hook/map/install-hook/selftest"]
        cli["a2a (bash)"]
        st["selftest.sh<br/>Throwaway repo + synthetic table"]
        ini["init.py"]
    end
    brk --> cfg
    own --> cfg
    cli -- "python3 one-liner reads broker_url/laneDir/arbiter" --> cfg
    gd --> own
    gd --> st
    st --> gd
    ini -- "Renders" --> tpl["templates/"]
    ini -- "Copies/links" --> bin
    cli -- "HTTP JSON-RPC" --> brk
```
