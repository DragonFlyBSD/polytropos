# Project Instructions for AI Agents

Polytropos — tooling for the DragonFly BSD ports overlay. See `README.md` for
the layout and `docs/` for design records.

The ports data this tool operates on lives in a **separate** repository,
DeltaPorts. Point the tool at a checkout with `--delta-root`, or set
`$DPORTS_DELTA_ROOT`. Never vendor ports data into this repo.

`compose` needs three input trees, not one: `--delta-root` (DeltaPorts),
`--freebsd-root` (a freebsd-ports checkout already on the branch matching
`--target`), and `--lock-root` (the DPorts checkout, for `type lock`
overlays). Only `--delta-root` has an environment variable. Omitting
`--lock-root` falls back to `<delta-root>/locked`, which does not exist —
see `docs/dportsv3-user-guide.md` for the full invocation.

## Build & Test

```sh
uv venv .venv
uv pip install --python .venv -e ".[tracker,agent,dev]"
.venv/bin/python -m pytest tests/ -q
```

`dev-env/` is a second distribution (`dports_dev_env`) that this package
depends on. The dependency points one way only — nothing in `dports_dev_env`
imports the generator back — and `bin/dportsv3` installs it into the generator
venv first, because it is a sibling source tree rather than a PyPI package.

## Where inputs come from

`dportsv3/paths.py` is the single resolver. Tool-owned data (agent playbooks,
config templates, the dsynth hooks, the snippet extractor) ships inside the
packages; site-owned inputs (the live config dir, the ports tree) are named via
`$DPORTSV3_CONFIG_DIR`, `--delta-root` / `$DPORTS_DELTA_ROOT`, and
`$DPORTSV3_CMD`. Do not reintroduce `Path(__file__).parents[N]` walks out of a
package — that coupling is what made this repo hard to separate, and the
resolver raises rather than degrading silently when something is missing.

## Settings: declare it, don't read the environment

Every configurable value is one entry in `dportsv3/settings.py` (or, for the
dev-env's own, `dev-env/dports_dev_env/config.py`). Read it with
`settings.get("section.key")`. The generated sample, `config show`'s
provenance column and the unknown-key warning all derive from that table, so
a setting the code reads and no file mentions cannot be written.

**Do not add an environment variable.** A value earns one only if it cannot be
known when the config file is written — a per-run debug switch, a credential a
secret store injects, something that has to cross into a chroot. If it earns
one, declare it as `env=` on the setting so the reader finds it next to what it
overrides. `tests/test_settings_unification.py` fails the build otherwise: it
scans for any `DP_`/`DPORTS_` name appearing as a bare literal anywhere in
either package.

Credentials are never settings. Each is a file named by a `*_file` setting, so
its mode can follow whichever service reads it — the runner is root, the
tracker is not.

## Built from a design? Name it, and compare before closing

An epic whose work comes from a mock, a wireframe or a click-through
**names that source in its description** — the URL *and* which version was
read, with the date. Not a reference at the bottom: the thing the work is
measured against.

Without the version, "does this match?" cannot be answered later. The
source moves.

**Closing such an epic requires the side-by-side.** Render the design and
the built views at the same width and put them next to each other —
headless Chrome and a two-column page is about ten minutes. Look at them.

This is not optional diligence. `poly-0e02` shipped all 22 planned children
and two of its three views were different applications from the design:
Pipeline was six cards where the design is a flow with a feedback loop,
Repairs was two pages where the design never leaves one. Every child was
built faithfully — the beads had dropped the design's structural ideas
without recording that they were dropping anything. Nothing downstream
could notice, because the audits measured contrast, overflow, landmarks and
touch targets across 26 pages and not one of them ever opened the design.
Fixing it took a second epic and seven more beads.

**Produce the pictures; do not assert on them.** A screenshot diff would be
noise — sample data differs and every deliberate divergence lights up
forever. The value comes from a person reading two images.

**A divergence that survives is a decision, and gets written down** — in
the bead, with the measurement or the reason behind it. Not absent. The
built views may be right to differ; what is not allowed is differing by
accident.

## Beads: look it up, don't recall it

Look bead IDs up (`bd list`, `bd search`) before citing one — never write an ID
from memory.

Read the bead before acting on it. A remembered summary is not the bead: notes
get corrected, and any line numbers they cite go stale as soon as the file moves.

## Working a bead

When asked to do a bead ("the usual process"), take these steps in this
order. Do not skip or reorder any.

1. **Read the bead.** Run `bd show <id>` and read all of it: description,
   design, acceptance and notes.
2. **Read the code** it touches, and the tests and docs around it.
3. **Revisit the bead.** If the code disagrees with the bead, or a design
   point is still open, update the bead (design, acceptance) before writing
   code. If a decision is the user's, ask. Then `bd update <id> --claim`.
4. **Implement**, with tests.
5. **Re-review, before committing.** Review all of the change, every time,
   not only the parts that felt risky:
   - Re-read the whole diff, file by file: code, tests and docs.
   - Go through the bead's acceptance criteria one at a time, and note in
     the bead whether each one is met.
   - Revert each part of the change in turn and check that a test fails.
     If no test catches a part, add one.
   - Run the full test suite, and mypy on the packages changed: no new
     errors in the files touched.
   - Fix what the review finds, then review the fixes the same way.
6. **Commit the code locally.** Working a bead this way gives the
   authority to commit. Never push. bd stages `.beads/issues.jsonl` by
   itself, so unstage it from the code commit. Message: subject
   `area: what changed`, at most 72 characters; body wrapped at 72 with
   the why, the bead ids, the facts checked and what was tested.
7. **Update the bead, then commit the export.** Add a note naming the
   commit. Close the bead when every acceptance criterion is met.
   Otherwise leave it open and say what is left (for example, a check on
   a builder). Then write the export with
   `bd export -o .beads/issues.jsonl` (the automatic one can lag behind)
   and commit it on its own.
8. **Summarize, briefly:**
   - what changed;
   - what the re-review found and what was fixed ("nothing" if nothing);
   - test results;
   - bead status;
   - what needs pushing (`git push`, `bd dolt push`).

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:970c3bf2 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Agent Context Profiles

The managed Beads block is task-tracking guidance, not permission to override repository, user, or orchestrator instructions.

- **Conservative (default)**: Use `bd` for task tracking. Do not run git commits, git pushes, or Dolt remote sync unless explicitly asked. At handoff, report changed files, validation, and suggested next commands.
- **Minimal**: Keep tool instruction files as pointers to `bd prime`; use the same conservative git policy unless active instructions say otherwise.
- **Team-maintainer**: Only when the repository explicitly opts in, agents may close beads, run quality gates, commit, and push as part of session close. A current "do not commit" or "do not push" instruction still wins.

## Session Completion

This protocol applies when ending a Beads implementation workflow. It is subordinate to explicit user, repository, and orchestrator instructions.

1. **File issues for remaining work** - Create beads for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **Handle git/sync by active profile**:
   ```bash
   # Conservative/minimal/default: report status and proposed commands; wait for approval.
   git status

   # Team-maintainer opt-in only, unless current instructions forbid it:
   git pull --rebase
   bd dolt push
   git push
   git status
   ```
5. **Hand off** - Summarize changes, validation, issue status, and any blocked sync/commit/push step

**Critical rules:**
- Explicit user or orchestrator instructions override this Beads block.
- Do not commit or push without clear authority from the active profile or the current user request.
- If a required sync or push is blocked, stop and report the exact command and error.
<!-- END BEADS INTEGRATION -->
