# Agent Guidelines

## Keeping `ARCHITECTURE.md` Up to Date

* When a change alters the high-level architecture, core data flow, state machines, prompt/caching strategy, or design invariants, update `ARCHITECTURE.md` as part of the change.
* Keep `ARCHITECTURE.md` **high-level and conceptual**: focus on *how* the system works and *why* key design choices exist.
* **Err on the side of omitting details** that are easy to look up directly in the code and don't affect overall understanding (e.g., exact function signatures, minor constants/thresholds, internal helper names, or edge-case branches). Avoiding unnecessary detail prevents doc drift and churn.
