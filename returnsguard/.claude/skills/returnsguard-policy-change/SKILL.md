---
name: returnsguard-policy-change
description: Use when changing a ReturnsGuard policy rule, the policy handbook (docs/policy.md), the policy engine, the validator, the confidence gate, a reasoner prompt, or the golden labels. Gives the order of edits and the checks that keep the document, code, prompts, tests and labels in agreement.
---

# Changing a policy rule

`docs/policy.md` is the single source of truth. The engine, the validator, the prompts, the tests and the golden labels must each agree with it. A change that skips one of them is how RC00541 happened: the engine exempted `not_received` from the final-sale rule, but the policy text, the prompt and the validator did not.

Work from the repo root `returnsguard/`. Use a branch, never `main`.

## 1. Write the rule in words first
Edit the section in `docs/policy.md` (each `##`/`###` heading with an ID is one chunk). Rules:
- If the rule changes how another section reads, add the cross-reference by ID ("see CAT-ELECTRONICS"). The policy assistant adds sections named by ID to what it retrieves, so a missing cross-reference means a wrong answer.
- Keep `Applies: v4+` markers on v4.1-only sections.

## 2. Find every place that encodes the rule
Search before editing code: `grep -rn "<rule id or key term>" src tests evals docs`. Check each of these, because they can disagree:
- `src/returnguard/policy/engine.py` and `policy_v4.1.yaml`: what the engine computes
- `src/returnguard/guardrails/validator.py`: what the validator rejects
- `src/returnguard/policy/tiers.py`: what needs a person (`human_required`; a denial runs on its own only if the engine found the same fact for that line)
- `src/returnguard/llm/prompts/`: the reasoner and resample prompts

## 3. Prompts: new version, never edit in place
Copy the prompt to the next version (`reasoner_v5.md` -> `reasoner_v6.md`) and point `PROMPT_VERSION_V4` in `src/returnguard/llm/router.py` at it. Old files stay, so earlier eval runs stay reproducible.

## 4. Tests
- Quote the policy with `says("R-03", "exact sentence")` from `tests/policy_doc.py`. It fails if the document later changes the sentence, which is the point. Use it only with real section IDs.
- Add one test that the engine and the validator agree on the case, and one for the gate if the rule affects what runs without a person.
- `pytest -q` and `ruff check .` must both pass. Update the test count in `README.md` if it changed.

## 5. Labels
The golden labels are an independent check. `scripts/relabel_v4.py` works them out from the handbook formulas and the raw CSVs, and imports nothing from `returnguard`. If a rule changes an expected answer, change the relabel script, regenerate `data/truth/golden_v4.jsonl`, and say so in the commit. Never edit labels to make a failing eval pass.

## 6. Checks, cheapest first
1. `pytest -q && ruff check .`
2. Offline gate against the right labels: `python -m evals.offline --policy-version v4.1 --out <scratch path>/scorecard_offline.md`. The default policy version is v3, which compares v4.1 behavior to v3 labels and shows a false failure. Always pass `--out`, or it overwrites `evals/scorecard_offline.md`.
3. Policy assistant eval, only if `docs/policy.md` changed: `python -m evals.policy_rag --answer` (about $0.02, live). A miss that appears once and does not repeat is variance; re-run before changing anything.
4. The live full-stack eval: use the `returnsguard-live-eval` skill. Run it when a prompt, the gate or the validator changed.

## 7. Report honestly
State what was run, what was not, and any variance seen. Do not commit or push until asked.
