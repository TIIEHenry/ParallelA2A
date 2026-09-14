English | [简体中文](模型分配.md)

---

# Model allocation: speed, quality, cost

A single window only has to pick "which one". In parallel you split the same budget across a dozen seats, and those seats are not equal in this mechanism: some seats slow and the whole floor stops; some slow and only they are slow. Some seats err and every later lane inherits it as fact; some err and the next round overturns it. So you don't allocate by "which model is best". You allocate by **how far that seat's slowness and errors propagate**.

No model IDs on this page. IDs change every few months; the criteria below come from the shape of the mechanism. Concrete IDs are what you fill in the "Model" column of `职责/总表.md` at integration. When the ID changes, change that column only.

## 1. What the three dimensions mean here

### Speed = how long others wait on you

In a single window, speed only costs you. In parallel it is **structural**, from where the seat sits on the chain:

- **Arbiter lane `G`** is always 1 ([Design principles](design-principles.md) §7). Landing proposals, deciding what to bounce on a red test, changing the ownership table: all of that goes through this one seat. If it's slow, floor throughput is its throughput. That's the only bottleneck in this setup you cannot relieve by opening more windows.
- **Long-term token holders.** A token is a queued resource; default lease is 2 hours. If the holder is slow, waiting lanes either wait (`acquire` queues up to `broker.maxWaitSeconds`) or, per the rules, don't wait and do something else. Both are lost capacity.
- **Wave-prerequisite lanes** (Collaboration rules §9). The slowest in wave 1 decides when wave 2 can start.
- **Lanes that cross many rows on the ownership table.** More crossing means more message round-trips. Every "ask → wait for their next turn → answer" is wall-clock time.

Conversely: **leaf lanes with no prerequisite** and **`P-*` / `R-*` that only write their own file** only delay themselves. Those seats are the first that should give up speed for quality or cost.

### Quality = how far an error travels, and which kind it is

Propagation first. `G` writes the source of truth. Its errors are inherited as fact by every later lane, and under a shared directory there is no merge review: a commit is on main, no second human gate. An implementer's error stops at its own paths, caught by tests and `verifyCommand`. Proposal / review output still goes through `G`, and is the easiest to stop.

Then the kind of error. This setup has three failure modes, and "strong" is not the same thing for each:

| Failure mode | What it looks like | Which kind of strength |
| --- | --- | --- |
| **Miss** | Changed one place, three other call sites didn't follow; an implicit cross-file convention wasn't noticed | Domain breadth, retrieval accuracy in a long context |
| **Miscompute** | Numbers, state, protocol compatibility, concurrency: the code runs, the result is wrong | Reasoning depth |
| **Won't follow the rules** | Commits without `-- <paths>`, writes outside the table, blocks waiting on someone, doesn't enter the standby loop after delivery | Stable instruction following |

The third is unique to parallel, and the easiest to underestimate. In a single window, not following the rules is at worst a style issue. In a shared directory it is **overwriting someone else's work**. The ownership gate only stops some of it (it fails open, it has an escape hatch, and with no `PARALLEL_LANE` in the shell the only remaining test is the span check). The rest is the model actually following the rules. The line in [Troubleshooting](troubleshooting.md) ("if it keeps happening, switch to a model that follows instructions more stably") is this dimension. **Don't fix this class by adding prompts.** The rules are already in `协作规则.md`. Repeating them in the prompt just creates a second copy.

### Cost = unit price × number of seats × standby time

Parallel multiplies unit price by two coefficients people miss:

- **Number of seats.** Put the most expensive tier on all thirteen lanes and the bill is thirteen times a single window, and output isn't: the bottleneck is the one `G` seat. Spending more on a leaf lane will not make `G` faster.
- **Standby time.** After delivery the lane doesn't end the turn; it enters the `announce → poll 90 → …` loop waiting for mail ([Design principles](design-principles.md) §6). Idle cost is context, not CPU: every round reloads rules, role, and ledger into the model. A window that delivered and then stands by for half a day can burn more on standby than it did on the work.

So the two most effective cuts are not "drop everyone's tier together": **shorten standby** (a lane that's done and has no downstream dependency: take it down; reopen when needed) and **cut idle rounds** (`poll` long-polls instead of short-polling over and over).

## 2. Tier by seat first

| Seat | Speed | Quality | Cost | Why |
| --- | --- | --- | --- | --- |
| Arbiter `G` | High | **Highest** | Yield | Bottleneck that is always 1 + sole writer of the source of truth, both dimensions at the ceiling. There's only one such seat; it can afford to be expensive |
| Wave-prerequisite / long-term token holder | **Highest** | High | Mid | An hour slow, the whole following wave is an hour late |
| Ordinary implementer `I-*` | Mid | High (pick the type by its failure mode) | Mid | Errors stop at its own paths; tests catch them |
| Proposal / review `P-*`, `R-*` | Low | High (the "miss" kind) | Mid | Nobody waits on it; but what it misses, `G` probably misses too |
| Mechanical work (rename, move directories, fill in tests) | Mid | Low | **Lowest** | Done is mechanically decidable; wrong lights up red on the spot |
| A window on standby with no in-flight work | — | — | **Lowest** | Each round only decides "is this mine"; a wrong call costs one message |

Two that cut across seats:

- **A review lane should not share a model family with the lane it reviews.** The same model's miss points are correlated. Use it to review what it wrote and it misses the same things. The value of `R-*` is uncorrelated failure modes, so rather a same-tier model from another house than the same one everywhere.
- **Don't put the whole floor on the same strongest tier.** Besides cost, it kills the line above.

## 3. Then tilt by the host project

Tiers set, tilt by the project's own traits. Each row is "the project has this → which dimension's weight moved":

| Project trait | How to tilt | Why |
| --- | --- | --- |
| A read-only `verifyCommand` that finishes in seconds and can run concurrently, and test coverage is real ([Integration spec](integration-spec.md) S1 / S2) | Implementer quality can drop a tier; move budget to speed and `G` | Errors get caught mechanically. Cost is rerunning a round, not landing broken code on main |
| No automated tests, only human reading | Implementer quality cannot drop; rather open fewer lanes | Quality is the only line of defense. More cheap lanes just produce unverified code faster |
| Ownership table is clean; lanes barely cross | Speed weight down, cost weight up | Nobody waits on anybody; slow is just slow |
| Shared packages, lots of interface layer, frequent message round-trips (see the monorepo layouts in the [Ownership guide](ownership-guide.md)) | Speed weight up on the coupled lanes | Every round-trip waits on the other side's next turn |
| Many serial points in the wave table | Speed at the ceiling on those serial-point lanes | A serial point is the floor's metronome |
| Many lanes (ten+) | Cost weight up across the board; cut read-only lanes and standby windows first | The multiplier is here |
| Large codebase, heavy cross-file coupling, an uncommon language or framework | Quality of the "breadth + long context" kind | The main failure mode is miss |
| Numeric consistency, state hashes, concurrency, protocol compatibility | Quality of the "reasoning" kind | The main failure mode is miscompute |
| Many `ownership.hardRules`, a complicated ownership table, a long §6 prohibition list | Raise the floor-wide minimum on instruction following | Every extra rule is another place a non-compliant model steps through |
| Commit lands on main, no CI gate | `G` quality at the ceiling, and turn `ownership.wideThreshold` down | There is no second gate |

## 4. Whether the allocation is right: these signals

Model allocation is something the integrator can change at any time ([Design principles](design-principles.md) §8). After a round or two, look at ledgers and broker state and retune:

| You see | It means | What to do |
| --- | --- | --- |
| Ledgers generally stuck on "waiting for `G` to land" | `G` is the bottleneck and already saturated | Put more speed on `G`; or take work other than "land, arbiter, run tests, write status back" off it |
| `acquire` on some token often queues to timeout, and `holderIdleSeconds` in `a2a tokens` is not large | The holder is working, just too slow | Put more speed on that lane; or cut the token's coverage smaller |
| A lane keeps getting blocked by the gate, keeps going out of bounds, keeps omitting `-- <paths>` | Instruction following isn't enough | Change tier. Don't add prompts |
| Test-red bounce-backs concentrate on one lane | That lane's quality isn't enough, or the role spec's definition of done isn't mechanically decidable | Check the role spec first, then consider changing tier |
| A read-only lane's proposals `G` almost takes as-is | That seat is over-provisioned | Drop a tier; move budget to the bottleneck |
| Standby windows dominate the bill | Standby is too long | Take down lanes with no in-flight work; reopen when needed |

## 5. Where to write it

The "Model" column of `职责/总表.md`, one cell per lane, two things: **why this tier** (bottleneck / source of truth / breadth / reasoning / mechanical) and **the current model ID**. The why is derived above, and stable. The ID will change; when it does, change that column only. Write the reason for a tier change into `车道/<LANE>.md` or `G`'s ledger. Next time you integrate another project, that's the experience.
