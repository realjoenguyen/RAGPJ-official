"""Evidence-first verification rules shared by GTA1 judge prompts."""

EVIDENCE_FIRST_VERIFICATION_RULES = """
# EVIDENCE-FIRST VERIFICATION:
Candidate prose, rationale, tutorials, and simulated/text-only trajectories are hypotheses, not execution evidence. Simulated/text-only trajectories may be FEASIBLE, REJECTED, or UNKNOWN, never VERIFIED.

- Check exact requested conditions: values, text, counts, range endpoints, selection boundaries, dates, names, file paths, source/provenance, and persistence; generic change is insufficient.
- Compare the latest HISTORY action with the current screenshot first. Missing expected effect is failure.
- For each unexecuted candidate, require a visible target and preconditions; mark FEASIBLE; never claim execution or mark VERIFIED.
- For rollouts, inspect screenshots state by state only for actual executed actions. Mark VERIFIED only when an actual state visibly proves the effect; cite it (e.g. `Candidate 1 State 2`).
- Missing, ambiguous, or unreadable evidence is UNKNOWN, never success.
- Visible proof: selection shows highlight/handles/caret/status; saving shows a completed dialog plus visible target/location or explicit saved/applied history; formatting shows values; persistence shows Save/Apply/OK or reopen/check.

- DONE: If any candidate is `agent.done(...)`, `thought` MUST begin `DONE_CHECK: <condition> = MET | NOT-MET; ...`, cover every requested final condition, then give `CANDIDATE_CHECKS`. MET means the requested end state holds (a removal/hide goal is MET when the item is gone) and requires direct current-screen proof or explicit saved/applied confirmation; dialogs, highlights, menus, and partial edits are not completion. Select done only when every condition is MET. Missing/incomplete DONE_CHECK, UNKNOWN, or NOT-MET rejects done; choose progress addressing the missing condition.

Selection rules:
- Prefer verification for required UNKNOWN evidence; prefer recovery after two failures in the current GUI branch.
- Do not reject all candidates when one can safely reveal missing evidence or recover. If none advances the task, choose the least-irreversible visible verification/recovery; never unsupported done/fail.
"""
