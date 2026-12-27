# Agent instructions

## Agent skills

### Issue tracker

Issues, specs and Wayfinder maps live in this repository’s GitHub Issues. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default labels: needs-triage, needs-info, ready-for-agent, ready-for-human, wontfix. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` and `docs/adr/` at the repo root. See `docs/agents/domain.md`.

## Working in this repository

- Tests: `python3 -m unittest discover -s web/tests -t .`, `python3 -m unittest discover -s nzp_supervisor/tests -t .` (needs `python3-flask`), `python3 -m unittest discover -s verification/tests -t .` and `python3 -m unittest discover -s build/tests -t .` (the build scripts and map repacking); the image build runs the first two. Write the failing test first.
- Pick checks with `python3 verification/lanes.py select --git-diff origin/main` (or `--paths <changed files>` / `--baseline <candidate MANIFEST.json>`) and run the cheap ones with `lanes.py fast`. Docs-only changes need none. Integration and browser steps go through `lanes.py integration`, which waits for the game's start budget; see "Choosing checks" in `docs/verification.md`.
- Architecture and decisions: `docs/architecture.md`, `docs/adr/`. Verification commands and results: `docs/verification.md`.
- Never add anything that queries the game server's status outside the supervisor's limited readiness probe: FTE bans the address for 24 hours after 15 queries in 30 seconds.
- Keep the repository generic: no real host names, addresses, origins, passwords, personal names or host paths in code, tests, docs or examples. Use `example.com`, `192.168.1.20`, `localhost`. Verification output, browser profiles and secrets go to ignored paths (`verification/out/`, `verification/lobby-browsers/out/`) or outside the repository.
- Only files listed in `.dockerignore`'s allowlist reach the image build; add new runtime files there deliberately.
