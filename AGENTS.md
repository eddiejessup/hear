# Agent Guidelines

## Keeping `ARCHITECTURE.md` Up to Date

* When a change alters the high-level architecture, core data flow, state machines, prompt/caching strategy, or design invariants, update `ARCHITECTURE.md` as part of the change.
* Keep `ARCHITECTURE.md` **high-level and conceptual**: focus on *how* the system works and *why* key design choices exist.
* **Err on the side of omitting details** that are easy to look up directly in the code and don't affect overall understanding (e.g., exact function signatures, minor constants/thresholds, internal helper names, or edge-case branches). Avoiding unnecessary detail prevents doc drift and churn.

## Code Style

* Use enums rather than bare strings when there is a closed universe of values.
* Put short explanations of data fields on enums, dataclasses, Pydantic models, in docstrings of `__init__` methods, and on module constants.
* Avoid `Any` wherever possible.
* Put comments on the line preceding the code they reference, unless the comment is short (up to two words).
* Use docstrings and inline comments to explain complicated or non-obvious logic.
