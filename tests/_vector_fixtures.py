"""Shared helpers for tests that construct synthetic vectors and article ids.

Lives alongside `_site_fixtures.py` so consumers import explicitly. Two test
files independently re-implemented these (one in `tests/domain/test_prefilter.py`,
one inline in `tests/mcp/test_tools.py`); centralizing avoids drift the next
time a clusters-mode integration test is added.
"""

from __future__ import annotations

import numpy as np


def aid_hex(n: int) -> str:
    """Deterministic 32-hex article id from a small integer seed."""
    return f"{n:032x}"


def axis_unit_vector(seed: int, *, axis: int, dim: int, perturb: float = 0.0) -> list[float]:
    """Deterministic axis-aligned unit vector with optional Gaussian perturbation.

    Two `axis_unit_vector(_, axis=0, dim=d)` calls produce vectors with
    cosine similarity ≈ 1 (modulo perturb); two with different `axis`
    arguments give similarity ≈ 0. `seed` only matters when `perturb > 0`.
    """
    v = np.zeros(dim, dtype=np.float32)
    v[axis] = 1.0
    if perturb:
        rng = np.random.default_rng(seed)
        v = v + rng.standard_normal(dim).astype(np.float32) * perturb
    v = v / np.linalg.norm(v)
    return v.tolist()
