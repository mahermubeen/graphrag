# Contributing

1. Read `AGENTS.md` (applies to humans too) and the relevant file in `docs/standards/`.
2. Set up: `<install command>`, copy `.env.example` to `.env` with your own values.
3. Enable hooks once: `git config core.hooksPath .githooks`.
4. Make a small, focused change with tests.
5. Run `scripts/check.sh --full` and make sure it passes.
6. Open a PR using the template; conventional commit titles (`feat:`, `fix:`, `docs:`, ...).

Security issues: see `SECURITY.md`; please don't open public issues for them.
