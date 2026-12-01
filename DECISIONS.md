# opsledger decisions

Record a decision when it changes an important trade-off. Use date, context, alternatives, choice, reason, consequences and evidence. Prefer a short ADR under docs/adr for durable architecture decisions. Do not fabricate historical decisions or rewrite failures as planned successes.

Initial intended choices are in SPEC.md and shared/CONVENTIONS.md. Exact versions become decisions only after compatibility is verified.

## 2026-12-01 — O00 command scope

The command contract describes the full release, while O00 precedes migrations, domain logic and the end-to-end approval slice. O00 uses the installed PostgreSQL client for read-only diagnostics and implements the shared HTTP health routes. The authenticated inventory receiver, writes and job processing depend on later tasks, so their command names return explicit unavailable errors. This keeps the database and receiver transaction work with O01 and O04.

The dependency locks cover the code O00 runs. The frontend lock contains TypeScript for the readiness client. React and Vite enter with the UI implementation. The foundation `verify` manifest records the gate, checks and pending product verification. The release gate adds actual browser and recovery journeys.
