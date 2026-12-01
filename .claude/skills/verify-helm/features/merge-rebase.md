# Merge after the base moved

When `main` moved on after a task branch was cut, a plain merge refuses
because it cannot fast-forward; `merge --rebase` replays the approved commits
and keeps the approval only if every patch is unchanged.

## Sub-features

- `ff-refused`: plain `task merge` exits 2 with `cannot fast-forward`.
- `rebase`: `task merge --rebase` prints `Rebased ... with an unchanged patch` and merges.
- `linear`: `main` history ends with both task commits in merge order.

## How to get to it (user POV)

- `helm task merge <task>` and `helm task merge <task> --rebase`.

## Driving it with helm_verify.py

Preconditions: a sandbox from `new`.

- Whole journey: `flow <dir> rebase`. It creates two small tasks (the second with `--new`), works, reviews and approves both, merges the first, then the second.
- End state: `alpha.txt` and `beta.txt` in `root/projects/demo`; `git log --format=%s -2 main` is `add beta.txt`, `add alpha.txt`.

## Gotchas

- Both tasks must be approved before the first merge, so the second's approval predates the base move; that is the case `--rebase` exists for.
- A conflicting patch is refused, not merged; this flow uses disjoint files.
