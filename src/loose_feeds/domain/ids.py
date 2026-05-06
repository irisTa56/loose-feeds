"""Article-id validation (PAT-004).

Article ids are the first 32 hex chars of `SHA-256(canonical_url)` (see
`ingest/pipeline.py::article_id_for`). Validation is centralized here so that
every layer accepting an `id` from outside the process — MCP tools, future
HTTP routes, the LanceDB filter path — applies the same check.
"""

_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")
_ID_LENGTH = 32


def validate_article_id(article_id: str) -> None:
    if len(article_id) != _ID_LENGTH or not all(c in _HEX_CHARS for c in article_id):
        raise ValueError(
            f"invalid article id (expected {_ID_LENGTH} lowercase hex chars): {article_id!r}"
        )
