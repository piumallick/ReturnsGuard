# ReturnGuard: case flow

How one return claim travels from the storefront to a finished refund. Policy v4.1. The first diagram is the
case graph (`src/returnguard/graph/build.py`). The second is what happens after a decision is made
(`src/returnguard/execution/`). Both are Mermaid: GitHub and most editors draw them.

Colour key: **blue** = code only, **purple** = AI model, **orange** = a person, **green** = money moves, **grey** = waiting.

## 1. The case graph

```mermaid
flowchart TD
    START([Claim arrives<br/>POST /claims]) --> intake["<b>intake</b><br/>small model + regex<br/>structured facts, injection screen"]
    intake --> lock["<b>acquire_order_lock</b><br/>one case per order at a time"]
    lock -->|lock taken by another case| requeue([re-queued after 30 s])
    lock -->|waited over 30 min| prep
    lock -->|got the lock| gather["<b>gather_context</b><br/>order, charge, inspection, history<br/>fetched in parallel"]

    gather -->|evidence missing: item not received yet| park["<b>park</b><br/>wait for warehouse webhook"]
    gather -->|all evidence in| risk
    park -->|item received| gather
    park -->|14 days, never arrived| closenr["<b>close_not_received</b>"]
    park -->|carrier accepted, then 30 days in transit<br/>or lost| risk
    closenr --> exec

    risk["<b>risk_score</b><br/>service down means medium risk + human"] --> pol["<b>policy_engine</b><br/>window, final sale, fees, fault,<br/>discount split, gifts, shipping,<br/>bank disputes, max refundable"]
    pol -->|data missing, cannot compute| prep
    pol --> tier{"<b>tier_router</b><br/>v4.1: by claim total,<br/>manipulation rules out Tier 1,<br/>18 always-human cases"}

    tier -->|Tier 1<br/>small and low risk| det["<b>propose_deterministic</b><br/>rules only, no AI"]
    tier -->|Tier 2 or 3| rsn["<b>reasoner</b><br/>frontier model proposes<br/>per-line decision"]
    tier -->|AI down or budget hit<br/>$0.15 cap| prep
    det --> val
    rsn --> val["<b>validator</b><br/>rules R-01 to R-09, EV-01"]
    val -->|errors, up to 2 retries| rsn
    val -->|still invalid| prep
    val -->|valid| gate{"<b>confidence_gate</b><br/>0.3 evidence + 0.7 agreement<br/>Tier 2: 3 votes, 2 prompts"}

    gate -->|auto: confident, Tier 1 or 2| inv["<b>investigate</b> (optional)<br/>abuse investigator, read-only tools<br/>can only send to a person"]
    gate -->|below threshold, or Tier 3| prep
    inv -->|clean| exec
    inv -->|pattern found| prep

    prep["<b>prepare_case_file</b><br/>masked summary, proposal, similar cases"] --> hitl["<b>hitl_review</b><br/>person: approve, edit, reject<br/>24 h SLA"]
    hitl -->|edit breaks a rule| hitl
    hitl -->|asks the customer once| wait["<b>await_customer</b><br/>7 days to reply"]
    wait --> hitl
    hitl -->|decision accepted| exec

    exec["<b>executor</b><br/>drafts customer message, checks it,<br/>writes decision + outbox + audit<br/>in one transaction"] --> fin["<b>finalize</b>"]
    fin --> done([Outbox rows handed to the relay])

    classDef code fill:#e3f0ff,stroke:#2f6fb5,color:#0b2a6f
    classDef ai fill:#efe6ff,stroke:#7a4fc4,color:#2e1a5c
    classDef human fill:#fff0d9,stroke:#d98a00,color:#6b4300
    classDef wait fill:#eceff1,stroke:#8a96a3,color:#33414f
    class lock,gather,risk,pol,tier,det,val,gate,closenr,exec,fin code
    class intake,rsn,inv ai
    class prep,hitl human
    class park,wait,requeue wait
```

**Reading it**
- **Only code decides the rules.** The AI (purple) proposes; the validator and the confidence gate check it. The AI never denies on suspicion: those cases always reach a person.
- **Three ways to a person:** the tier router (Tier 3 and the always-human list), the confidence gate (not confident enough, or a hard rule fires), and any failure along the way (lock wait, missing data, AI down, cost cap, validation).
- **Parking:** an item not yet received is parked. The carrier's acceptance scan stops the 14-day clock and starts the 30-day transit limit; past it, or if the item is lost, a person decides.
- **Ask the customer:** a reviewer may ask once. The case waits up to 7 days, then returns to review with the reply (PII-masked) attached.

## 2. After the decision: the outbox relay

Only the relay holds the write keys. It works through the outbox rows in order and never runs a step before the earlier ones are done.

```mermaid
flowchart LR
    ex["executor<br/>decision + outbox rows<br/>one transaction"] --> pend[(outbox<br/>pending)]
    pend --> relay{{"relay<br/>kill switch off?"}}
    relay -->|kill switch on:<br/>only human-approved<br/>decisions and undo steps run| hold([system decisions wait])
    relay --> s1["1 set_disposition<br/>warehouse"]
    s1 --> s2["2 close_return<br/>store"]
    s2 --> rc["re-check just before paying<br/>kill switch, bank dispute,<br/>refundable balance"]
    rc -->|bank dispute opened<br/>or balance changed| stop([stop, back to a person])
    rc -->|clear| s3["3 refund / store_credit<br/>payments, idempotency key<br/>(irreversible)"]
    s3 --> s4["4 notify_customer<br/>only after the money step"]
    s4 --> res([case resolved<br/>order lock released])
    s3 -->|permanent failure| comp["compensate<br/>undo earlier steps in reverse<br/>(11+ reset_disposition, reopen_return)"]
    comp --> back([back to a person])

    classDef money fill:#dff3ea,stroke:#2e9d6a,color:#16603f
    classDef code fill:#e3f0ff,stroke:#2f6fb5,color:#0b2a6f
    class s3 money
    class ex,relay,s1,s2,rc,s4,comp code
```

**Guarantees**
- **Exactly once:** every external call carries an idempotency key, so a retry is applied once. Retries run up to 3 times, waiting 1, 4 and 16 seconds.
- **Safe order:** the refund is the last change to any system. The customer message goes out only after it succeeds, and a message failure never undoes a refund.
- **Kill switch and disputes** are checked again right before the refund, so a switch flipped, or a bank dispute opened, while the case waited is honoured.
- **Shadow mode** records every decision and cancels every outbox row.
