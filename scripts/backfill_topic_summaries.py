#!/usr/bin/env python3
"""Backfill `messages.topic_summary` for existing narration turns using Gemini.

Runs in dry-run mode by default so proposed summaries can be inspected before
modifying the database. Pass `--apply` to persist the generated summaries.
"""

from __future__ import annotations

import argparse
import asyncio
import time
from dataclasses import dataclass
from pathlib import Path

from hear.auth import EnvReader
from hear.db import HearDB, NarrationTopicCandidate
from hear.gemini import GeminiClient
from hear.models.gemini import GeminiContent, GeminiPart
from hear.paths import AppPaths
from hear.session import MAX_TOPIC_SUMMARY_CHARS, NEARBY_TOPICS_LOOKBACK_DAYS

# Default lightweight Gemini model used to summarize existing narrations
DEFAULT_SUMMARY_MODEL = "gemini-3.5-flash-lite"
# System instruction for generating terse, headline-style topic summaries
_SUMMARY_SYSTEM_PROMPT = (
    "Summarize the single main local subject, landmark, street, or historical story "
    "covered in the walking commentary below as a terse 6-10 word headline phrase. "
    "Output ONLY the headline phrase with no quotes, markdown, or trailing period."
)


@dataclass(frozen=True)
class ProposedTopicUpdate:
    # Candidate narration row from SQLite
    candidate: NarrationTopicCandidate
    # Generated headline summary ready for persistence
    topic_summary: str


def _clean_summary(raw_text: str) -> str:
    first_line = raw_text.strip().splitlines()[0] if raw_text.strip() else ""
    cleaned = " ".join(first_line.strip().strip("`*_\"'.").split())
    return cleaned[:MAX_TOPIC_SUMMARY_CHARS]


def _format_age(age_seconds: float) -> str:
    clamped = max(0.0, age_seconds)
    if clamped < 3600.0:
        return "<1h ago"
    if clamped < 86400.0:
        return f"{int(clamped // 3600.0)}h ago"
    return f"{max(1, int(clamped // 86400.0))}d ago"


async def _summarize_candidate(
    gemini: GeminiClient,
    candidate: NarrationTopicCandidate,
    *,
    model: str,
    semaphore: asyncio.Semaphore,
) -> ProposedTopicUpdate | None:
    location_line = f"Location: {candidate.short_label}\n" if candidate.short_label else ""
    lens_line = f"Lens: {candidate.lens_id}\n" if candidate.lens_id else ""
    prompt = f"{location_line}{lens_line}\nCommentary:\n{candidate.text.strip()}"
    contents = [GeminiContent(role="user", parts=[GeminiPart(text=prompt)])]

    async with semaphore:
        result = await gemini.generate_text(
            contents=contents,
            system_prompt=_SUMMARY_SYSTEM_PROMPT,
            model=model,
            enable_google_search=False,
            thinking_level=None,
        )

    summary = _clean_summary(result.text)
    if not summary:
        return None
    return ProposedTopicUpdate(candidate=candidate, topic_summary=summary)


async def _summarize_all(
    *,
    candidates: list[NarrationTopicCandidate],
    paths: AppPaths,
    model: str,
    concurrency: int,
) -> list[ProposedTopicUpdate]:
    env = EnvReader(paths.dotenv_path)
    gemini = GeminiClient(audio_dir=paths.audio_dir, env=env)
    semaphore = asyncio.Semaphore(max(1, concurrency))

    try:
        tasks = [
            _summarize_candidate(gemini, candidate, model=model, semaphore=semaphore)
            for candidate in candidates
        ]
        proposals = await asyncio.gather(*tasks)
    finally:
        await gemini.close()

    return [item for item in proposals if item is not None]


def _run(args: argparse.Namespace) -> int:
    paths = AppPaths.from_env()
    db_path = Path(args.db).expanduser().resolve() if args.db else paths.db_path
    if not db_path.exists():
        print(f"Database not found: {db_path}")
        return 1

    store = HearDB(db_path)
    now = time.time()
    max_age_seconds = args.days * 86400.0 if args.days > 0 else None
    candidates = store.list_narrations_missing_topic_summary(
        max_age_seconds=max_age_seconds,
        owner_id=args.owner or None,
        limit=args.limit if args.limit and args.limit > 0 else None,
        now=now,
    )

    if not candidates:
        print("No narration messages missing topic_summary matched the filter.")
        return 0

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(
        f"[{mode}] Found {len(candidates)} narration(s) in {db_path} "
        f"(model={args.model}, days={args.days if args.days > 0 else 'all'})."
    )

    valid_updates = asyncio.run(
        _summarize_all(
            candidates=candidates,
            paths=paths,
            model=args.model,
            concurrency=args.concurrency,
        )
    )
    print()
    for idx, update in enumerate(valid_updates, start=1):
        c = update.candidate
        age = _format_age(now - c.ts)
        label = c.short_label or "Unknown location"
        print(f"{idx:>3}. [{c.message_id}] {age:>7} | {label}")
        print(f"     -> {update.topic_summary}")

    if not args.apply:
        print(
            f"\nDry-run complete: {len(valid_updates)}/{len(candidates)} summaries proposed. "
            "No database changes were made. Re-run with --apply to persist."
        )
        return 0

    updated_count = 0
    for update in valid_updates:
        if store.update_topic_summary(update.candidate.message_id, update.topic_summary):
            updated_count += 1
    print(f"\nApplied {updated_count}/{len(valid_updates)} topic summaries to {db_path}.")
    return 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Preview (default) or apply backfilled topic summaries for existing narrations."
        )
    )
    parser.add_argument(
        "--db",
        type=str,
        default="",
        help="Path to hear.db (defaults to HEAR_DATA_DIR/hear.db or ./data/hear.db).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=NEARBY_TOPICS_LOOKBACK_DAYS,
        help=(
            f"Only include narrations from the last N days "
            f"(default: {NEARBY_TOPICS_LOOKBACK_DAYS}; 0 = all time)."
        ),
    )
    parser.add_argument(
        "--owner",
        type=str,
        default="",
        help="Optional owner_id filter (e.g. profile:elmo).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Optional max number of narrations to process (0 = no limit).",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=DEFAULT_SUMMARY_MODEL,
        help=f"Gemini model used for summarization (default: {DEFAULT_SUMMARY_MODEL}).",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=4,
        help="Max concurrent Gemini summarization calls (default: 4).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Write generated summaries to SQLite (omit for dry-run preview).",
    )
    return parser.parse_args()


def main() -> int:
    return _run(_parse_args())


if __name__ == "__main__":
    raise SystemExit(main())
