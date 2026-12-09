"""D164 round identity and Market Pulse-only prompt extension.

The original snapshot ID is retained. An append-only refresh record links back
to its successful initial aggregate and intent, but these links are not model
input dependencies. Rows without round metadata belong to the initial round.
"""
from __future__ import annotations

from pathlib import Path

from market_policy import PROJECT_ID
PROMPT_VERSION = "market_pulse_prompt_v1"
REFRESH_FIELDS = ("round", "initial_aggregate_id", "initial_submission_id")


def is_market_pulse(snapshot: dict) -> bool:
    # Use the trusted mapped tournament, not overlapping project membership,
    # title, or model-reported information.
    return snapshot.get("tournament_id") == PROJECT_ID


def is_refresh(record: dict) -> bool:
    return record.get("round") == "refresh"


def fields(snapshot: dict) -> dict:
    if snapshot.get("round", "initial") == "initial":
        return {}
    if not is_refresh(snapshot) or not is_market_pulse(snapshot):
        raise ValueError("only Market Pulse permits a refresh round")
    if any(not isinstance(snapshot.get(k), str) or not snapshot[k].strip()
           for k in REFRESH_FIELDS[1:]):
        raise ValueError("refresh requires initial aggregate and submission links")
    return {k: snapshot[k] for k in REFRESH_FIELDS}


def identity(record: dict) -> tuple:
    return (record.get("round", "initial"), *(record.get(k) for k in REFRESH_FIELDS[1:]))


def matches(record: dict, snapshot: dict) -> bool:
    return identity(record) == identity(fields(snapshot))


def prompt_version(snapshot: dict, base: str) -> str:
    return f"{base}:{PROMPT_VERSION}" if is_market_pulse(snapshot) else base


def extend_prompt(snapshot: dict, prompt: str, prompts_dir: Path) -> str:
    if not is_market_pulse(snapshot):
        return prompt
    # Put the trusted extension before the existing template, outside all
    # untrusted question text and the anonymous reconcile data block.
    supplement = (prompts_dir / f"{PROMPT_VERSION}.md").read_text(encoding="utf-8")
    return supplement + "\n" + prompt
