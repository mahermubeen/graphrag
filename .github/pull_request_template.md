## What and why
<!-- The problem, and what this changes. Link the issue. -->

## How it was verified
<!-- Commands run and results. Paste the scripts/check.sh --full summary. Screenshots/GIF for UI. -->

## Checklist
- [ ] Tests added/updated (a failing-first test for bug fixes)
- [ ] `scripts/check.sh --full` passes; skipped checks listed above
- [ ] Self-reviewed against `docs/standards/REVIEW.md`
- [ ] No secrets, personal data or local paths in the diff
- [ ] Security impact considered (`docs/standards/SECURITY_CHECKLIST.md`); `SECURITY.md` updated if a new risk
- [ ] New tables have RLS + policies + policy tests (`docs/standards/DATABASE.md`), or no schema change
- [ ] Paid / secret-keyed services called only from the backend, with rate limits and budget caps
- [ ] Docs / `.env.example` / `EVALS.md` / `ARCHITECTURE.md` / ADR updated where relevant
