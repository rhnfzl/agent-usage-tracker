"""Shared Hypothesis profile for the property tests that pin past bug fixes.

Each example runs real file and parser code, so the default 200 ms deadline is too tight on a
loaded CI runner. Function-scoped fixtures such as ``tmp_path`` are shared by every example of a
``@given`` test; a property that writes files must make its own directory per example instead.
"""

from __future__ import annotations

from hypothesis import HealthCheck, settings

settings.register_profile(
    "aut-properties",
    deadline=None,
    max_examples=100,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
settings.load_profile("aut-properties")
