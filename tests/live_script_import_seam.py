"""Let tests import the live refresh scripts.

``update_signal_outcomes.py`` and ``update_pattern_stats.py`` import
``reliability_observations``, ``next_open_plans``, and
``generate_signals.STRUCTURAL_BUY_NOTES``. Those live on VPS2 and are not in
this repository. A clean checkout must keep failing those imports: a stand-in
plan engine could write a plan book. This module installs stand-ins only
inside the test process.
"""
from __future__ import annotations

import sys
import types


def install() -> None:
    _install_reliability()
    _install_structural_notes()
    _install_plans()


def _install_reliability() -> None:
    try:
        import reliability_observations  # noqa: F401
    except ImportError:
        module = types.ModuleType("reliability_observations")
        module.XNYS_EARLY_CLOSES = frozenset()
        sys.modules["reliability_observations"] = module


def _install_structural_notes() -> None:
    import generate_signals

    if not hasattr(generate_signals, "STRUCTURAL_BUY_NOTES"):
        # Empty on purpose. The live generator's set is not in this repo, and an
        # invented set would drop the wrong blocker notes from the history buckets.
        generate_signals.STRUCTURAL_BUY_NOTES = frozenset()


def _plan_engine_missing(*_args, **_kwargs):
    raise AssertionError("next_open_plans.py is not in this repository")


def _apply_default_plan_api(module) -> None:
    module.SIGNALDESK_TEST_SEAM = True
    module.RULE_VERSION = "test-seam"
    module.ACTIVE_STATUSES = frozenset()
    module.FINISHED_STATUSES = frozenset()
    for name in (
        "parse_day",
        "session_open_utc",
        "session_close_utc",
        "has_torn_tail",
        "read_events",
        "apply_events",
        "advance_plan",
        "commit_proposals",
        "score_plan",
        "append_events",
        "book_started_at",
    ):
        setattr(module, name, _plan_engine_missing)
    module.plans_section = lambda _plan_latest: {"source": "test-seam"}
    module.scoreboard = lambda _plans, _outcomes: {"source": "test-seam"}


def _install_plans() -> None:
    try:
        import next_open_plans as module
    except ImportError:
        module = types.ModuleType("next_open_plans")
        sys.modules["next_open_plans"] = module
        _apply_default_plan_api(module)
        return
    if getattr(module, "SIGNALDESK_TEST_SEAM", False):
        _apply_default_plan_api(module)
