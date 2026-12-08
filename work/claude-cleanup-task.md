# Claude Code Cleanup Task

Work in the current project directory only:

`C:\kerjaan\Self-Healing DevOps & Incident Response Platform`

## Objective

Finish the repository cleanup before the next implementation phase.

## Required actions

1. Verify that `work/claude-task.md` exists and is non-empty.
2. Verify that `docs/architecture.md` exists.
3. Remove only the stale build artifact directory `core-api/target/` if it exists.
4. Remove the now-empty `core-api/` directory if it contains nothing else.
5. Leave `graphify-out/` untouched.
6. Initialize a Git repository with `git init` if `.git` does not exist.
7. Do not create a commit.
8. Do not modify application source code.

## Validation

Run and report:

```powershell
Test-Path work/claude-task.md
Test-Path docs/architecture.md
Test-Path core-api/target
Test-Path graphify-out
git status --short --branch
```

## Final report

Report the exact files/directories changed, confirm that `graphify-out/` was preserved,
and confirm that no commit was created.
