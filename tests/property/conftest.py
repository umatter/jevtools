"""Hypothesis profiles for the property tests of the safety invariants (docs/THREAT_MODEL.md).

``default`` is derandomized, so CI and a contributor's first run see the same examples and a failure reproduces.
``explore`` draws fresh random examples, many more of them: run it to hunt for counterexamples, e.g.
``HYPOTHESIS_PROFILE=explore python -m pytest tests/property -q``.
"""

from __future__ import annotations

import os

from hypothesis import HealthCheck, settings

_SLOW = [HealthCheck.too_slow, HealthCheck.data_too_large, HealthCheck.filter_too_much]

settings.register_profile("default", max_examples=60, deadline=None, derandomize=True, suppress_health_check=_SLOW,
                          print_blob=True)  # fmt: skip
settings.register_profile("explore", max_examples=1500, deadline=None, suppress_health_check=_SLOW, print_blob=True)
settings.load_profile(os.environ.get("HYPOTHESIS_PROFILE", "default"))
