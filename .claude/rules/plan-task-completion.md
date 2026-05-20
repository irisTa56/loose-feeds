# Plan Task Completion Marker

Applies to: `plan/**/*.md` (implementation plan files with task tables).

## Marker

- The `Completed` column uses **`✅` (U+2705 WHITE HEAVY CHECK MARK)** — one glyph, no alternatives.
  - NG: `✓` (U+2713), `Yes`, `[x]`, `done`, `x`.
- The `Date` column uses `YYYY-MM-DD` (ISO 8601, no time component).
- Both columns are filled on the same edit. A row with `Completed` set but `Date` blank (or vice versa) is invalid.

## When to mark

- Mark a task `✅` only after the work it describes has landed in `HEAD` and `mise run pre-commit` has passed (CON-004).
- For plans with a post-completion note, the historical `✅` marks stay even if the referenced files have since been deleted — the marks record what happened at completion time, not the current repo state.

## When to normalise existing drift

- When editing a plan file for any reason, normalise its task rows to `✅` as part of the same change.
- Do NOT open a sweep PR that rewrites unrelated plans solely to swap glyphs. The cost of the diff exceeds the benefit; drift is corrected opportunistically.

## Rationale

- The `Completed` column drives a quick visual scan of plan progress. Multiple glyphs (`✅` / `✓` / `Yes`) defeat the scan and make `grep` brittle (you have to remember every variant).
- `✅` is the dominant existing glyph across `plan/`, so picking it minimises churn.
