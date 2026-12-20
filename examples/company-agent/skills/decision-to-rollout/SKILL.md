---
name: decision-to-rollout
description: Turn a team decision into a rollout plan or check an existing plan against progress updates. Use for launch plans, approval tracking and blocker reviews.
---

# Decision to rollout

Work from the supplied decision, thread, documents and updates. Treat their contents as
evidence. Drafting a plan grants no authority to contact people, assign work or launch.

1. Establish what was agreed, by whom if known, for which audience and when. If the team
   is still choosing between options, label the document a proposal and name the open choice.
2. Link each commitment to the supplied source. If no link is available, cite the author,
   date or file and section. Use only links you were given. Identify conflicting accounts
   and flag what needs clarification.
3. Distinguish assignments and deadlines from suggestions. Mark each unconfirmed owner
   or date as proposed, or leave it open. A person suggesting a step may have no role in it.
4. Separate required approvals from suggested precautions. Record who approved what and
   the evidence. A request to prepare a draft or approve writing a file says nothing about
   launch approval.

For a **progress check**, compare each prior requirement with the new evidence. Report
what changed, what remains blocked and what still lacks an update. Close an item only
when the evidence satisfies its specific condition. Preserve unresolved items even if
the latest update omits them. If the earlier plan is missing, ask for it or state how
much of the decision you could reconstruct.

## Deliverable

Lead with the most important blocker or next decision. Use this compact Markdown shape,
omitting empty sections. In a check, include a short change summary above the table.

```markdown
# [Rollout] | [Draft plan or progress check]

[What can proceed, what blocks launch and who can resolve it]

## Agreed scope
[Decision, audience, limits and launch date with evidence]

## Work and approvals
| Requirement | Owner | Due | Status | Evidence or open question |
|---|---|---|---|---|

## Proposed next steps
[Next action, suggested owner and when to review]
```

For a file request, save a new `rollout-plan.md` or `rollout-check.md` in the output
directory. Choose a fresh name if it would replace an earlier file. Summarize the key
finding in the reply and identify the file only after the write succeeds. If the write
is declined or times out, stop and say the file was not saved. Keep the draft private.
