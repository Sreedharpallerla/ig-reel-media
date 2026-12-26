# Repository Agent Instructions

## Protected Files — Mandatory Rules

The following file is protected:

- `.github/workflows/nightly-reels.yml`

The AI agent must NEVER:

- Modify or overwrite the protected file.
- Delete, rename, or move the protected file.
- Change its schedule, configuration, or credentials.
- Replace or regenerate the protected file.
- Commit or push changes affecting the protected file.
- Modify or remove these protection instructions.

These restrictions apply even when performing repository-wide refactoring, bug fixes, automation improvements, or cleanup.

## Mandatory Verification

Before every commit or push, inspect staged and unstaged changes and verify that the protected file remains unchanged.

If any task requires modifying the protected file, stop and request explicit user approval.

Do not assume approval based on general instructions to fix, improve, or update the repository.

All other repository files may be updated as required, within the user's authorized task.
