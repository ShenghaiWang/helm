# Skill sets

A root enables engineering skill sets with `prefs set skills.sets`; a task
may then name one with `--skill-set`, and Helm records the choice on the task.

## Sub-features

- `refuse-disabled`: `--skill-set pstack` exits 2 naming `prefs set skills.sets` until enabled.
- `enable`: `prefs set skills.sets pstack` writes `preferences.json` in the root; `prefs show` lists it.
- `record`: a task created with `--skill-set pstack` carries it.
- `unset`: `prefs unset skills.sets` removes it.

## How to get to it (user POV)

- `helm prefs set|show|unset`, `helm task create --skill-set`.

## Driving it with helm_verify.py

Preconditions: a sandbox from `new`.

- Whole journey: `flow <dir> skillsets`.
- End state: `root/preferences.json` exists and names `pstack` while enabled.

## Gotchas

- Preferences are root-only writes; running `prefs set` as a worker is refused.
- Known set names come from Helm (`helm prefs keys`); an unknown name is refused.
