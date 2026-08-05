#!/usr/bin/env python3
"""Shared observed-resistance target integrity contract."""
from __future__ import annotations

import math
from typing import Any

TARGET_MODEL_VERSION = "observed_resistance_v2"
TARGET1_SOURCE = "observed_resistance"


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def classify_observed_target(payload: dict[str, Any]) -> tuple[str, str, float | None]:
    """Classify a target as valid, legitimately unavailable, or invalid."""
    if payload.get("target_model_version") != TARGET_MODEL_VERSION:
        return "invalid", "wrong or missing target model version", None

    entry = _number(payload.get("entry"))
    stop = _number(payload.get("stop"))
    target1 = _number(payload.get("target1"))
    raw_levels = payload.get("observed_resistance_levels")
    if entry is None or stop is None:
        return "invalid", "entry/stop could not be parsed", None
    if not stop < entry:
        return "invalid", "levels must satisfy stop < entry", None
    if not isinstance(raw_levels, list):
        return "invalid", "observed resistance levels are missing", None

    observed_levels = [number for value in raw_levels if (number := _number(value)) is not None]
    eligible_levels = [level for level in observed_levels if level > entry]

    # A blocked setup may honestly have no Target 1 when every observed
    # resistance level is at or below entry. It remains visible in the feed,
    # but must not enter the outcome ledger because there is nothing to score.
    if payload.get("target1") is None and payload.get("target1_source") is None:
        if eligible_levels:
            return "invalid", "Target 1 is missing even though observed resistance exists above entry", None
        if payload.get("target2") is not None or payload.get("target2_source") is not None:
            return "invalid", "Target 2 cannot exist without an observed Target 1", None
        stored_r = _number(payload.get("r_to_target1"))
        if stored_r not in (None, 0.0):
            return "invalid", "stored R/R must be zero when Target 1 is unavailable", None
        return "unavailable", "no observed resistance exists above entry", None

    if payload.get("target1_source") != TARGET1_SOURCE:
        return "invalid", "Target 1 is not sourced from observed resistance", None
    if target1 is None:
        return "invalid", "target1 could not be parsed", None
    if not entry < target1:
        return "invalid", "levels must satisfy stop < entry < target1", None
    if not eligible_levels:
        return "invalid", "no observed resistance exists above entry", None
    nearest_level = min(eligible_levels)
    if not math.isclose(target1, nearest_level, rel_tol=0.0, abs_tol=0.011):
        return "invalid", "Target 1 is not the nearest observed resistance above entry", None

    computed_r = (target1 - entry) / (entry - stop)
    stored_r = _number(payload.get("r_to_target1"))
    if stored_r is None:
        return "invalid", "stored R/R is missing", computed_r
    if not math.isclose(stored_r, computed_r, rel_tol=0.03, abs_tol=0.05):
        return "invalid", "stored R/R does not match the recorded levels", computed_r
    return "valid", "validated observed-resistance target", computed_r


def validate_observed_target(payload: dict[str, Any]) -> tuple[bool, str, float | None]:
    """Validate provenance, geometry, observed membership, and stored R/R."""
    status, reason, computed_r = classify_observed_target(payload)
    return status == "valid", reason, computed_r
