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


def validate_observed_target(payload: dict[str, Any]) -> tuple[bool, str, float | None]:
    """Validate provenance, geometry, observed membership, and stored R/R."""
    if payload.get("target_model_version") != TARGET_MODEL_VERSION:
        return False, "wrong or missing target model version", None
    if payload.get("target1_source") != TARGET1_SOURCE:
        return False, "Target 1 is not sourced from observed resistance", None

    entry = _number(payload.get("entry"))
    stop = _number(payload.get("stop"))
    target1 = _number(payload.get("target1"))
    if entry is None or stop is None or target1 is None:
        return False, "entry/stop/target1 could not be parsed", None
    if not stop < entry < target1:
        return False, "levels must satisfy stop < entry < target1", None

    raw_levels = payload.get("observed_resistance_levels")
    if not isinstance(raw_levels, list):
        return False, "observed resistance levels are missing", None
    observed_levels = [number for value in raw_levels if (number := _number(value)) is not None]
    eligible_levels = [level for level in observed_levels if level > entry]
    if not eligible_levels:
        return False, "no observed resistance exists above entry", None
    nearest_level = min(eligible_levels)
    if not math.isclose(target1, nearest_level, rel_tol=0.0, abs_tol=0.011):
        return False, "Target 1 is not the nearest observed resistance above entry", None

    computed_r = (target1 - entry) / (entry - stop)
    stored_r = _number(payload.get("r_to_target1"))
    if stored_r is None:
        return False, "stored R/R is missing", computed_r
    if not math.isclose(stored_r, computed_r, rel_tol=0.03, abs_tol=0.05):
        return False, "stored R/R does not match the recorded levels", computed_r
    return True, "validated observed-resistance target", computed_r
