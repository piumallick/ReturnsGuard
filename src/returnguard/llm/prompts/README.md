# Prompts

Each file is one version of one prompt, named `<task>_v<N>.md`. A version is never edited once an eval run has used it. A change is a new file, and `src/returnguard/llm/router.py` points to it. That keeps old eval runs reproducible and makes a prompt change a one-line diff.

## Which version is live

The router picks the version (`PROMPT_VERSION`, and `PROMPT_VERSION_V4` for policy v4+). If this table and the router disagree, the router is right.

| Task | Policy v3 | Policy v4.1 | What it does |
|---|---|---|---|
| reasoner | `reasoner_v3` | `reasoner_v5` | proposes a resolution for each returned line |
| resample | `resample_v4` | `resample_v6` | independent second opinion for the confidence gate |
| resample_alt | `resample_alt_v3` | `resample_alt_v5` | third opinion, worded differently |
| intake | `intake_v1` | same | turns the claim text into structured facts |
| injection | `injection_v1` | same | flags manipulation attempts in the claim |
| investigator | `investigator_v2` | same | looks for abuse patterns in the customer's history |
| case_file | `case_file_v1` | same | writes the case file for the reviewer |
| customer_message | `customer_message_v1` | same | drafts the message to the customer |
| reviewer_qa | `reviewer_qa_v1` | same | answers reviewer questions about a case |
| policy_qa | `policy_qa_v1` | same | answers questions about the policy, citing sections |
| judge | `judge_v2` | same | grades the explanations (eval only) |

## Older versions

Everything not in the table is history: `reasoner_v1`, `v2`, `v4`; `resample_v1` to `v3` and `v5`; `resample_alt_v1`, `v2`, `v4`; `investigator_v1`; `judge_v1`. Nothing in the code or tests loads them. They are kept because eval records name the prompts they ran on. `reasoner_v4`, `resample_v5` and `resample_alt_v4` produced the first live v4.1 run (`evals/scorecard_live_v41.md`).

## Changing a prompt

1. Copy the live file to the next number (`reasoner_v5.md` to `reasoner_v6.md`) and edit the copy.
2. Point the router at it, and update the table above.
3. If the change follows a policy change, see the `returnsguard-policy-change` skill.
4. `policy_qa_v1` is deliberately strict. A looser `policy_qa_v2` raised in-scope answers but made out-of-scope refusals fall from 3/3 to 1/3, so it was dropped (see the README).
