# Review method

With `skills.sets` and `review.skill_set` set to `pstack`, a reviewer on the
claude runtime gets a REVIEW METHOD line and a scratch repository to write in.

## Sub-features

- `context`: the reviewer's context contains REVIEW METHOD naming the scratch path.
- `scratch`: `state/reviews/<task>/scratch` exists during the review, on no branch, with no remote.
- `isolation`: a commit there leaves the author's tip, branch and checkout unchanged.
- `cleanup`: the scratch is gone after the review; the outcome prints `review method: pstack`.

## Driving it with helm_verify.py

- Whole journey: `flow <dir> review-method` (reviewer profile `fake-method-reviewer`, runtime claude).
- Evidence: `<sandbox>/evidence/method-report.json` is what the fake reviewer saw.

## Gotchas

- The fake reviewer's profile must declare `"runtime": "claude"`, or the set does not reach it.
