from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Protocol

import lancedb
import pyarrow as pa

TABLE_NAME = "articles"

# PAT-004: article id is the first 32 hex chars of SHA-256(canonical_url). Validate
# at the boundary so id strings cannot leak into LanceDB filter expressions as SQL.
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")


def _validate_id(id: str) -> None:
    if len(id) != 32 or not all(c in _HEX_CHARS for c in id):
        raise ValueError(f"invalid article id (expected 32 lowercase hex chars): {id!r}")


class VectorStore(Protocol):
    dim: int

    def upsert(self, id: str, vector: Sequence[float], fetched_at: int) -> None: ...

    def search(self, query_vec: Sequence[float], k: int = 20) -> list[tuple[str, float]]: ...

    def delete(self, id: str) -> None: ...


class LanceVectorStore:
    def __init__(self, path: str | Path, dim: int) -> None:
        self._path = str(path)
        self.dim = dim
        self._db = lancedb.connect(self._path)
        schema = pa.schema(
            [
                pa.field("id", pa.string()),
                pa.field("vector", pa.list_(pa.float32(), dim)),
                pa.field("fetched_at", pa.int64()),
            ]
        )
        if TABLE_NAME in self._db.list_tables():
            self._table = self._db.open_table(TABLE_NAME)
        else:
            self._table = self._db.create_table(TABLE_NAME, schema=schema)

    def close(self) -> None:
        # lancedb has no explicit close; method exists for fixture symmetry
        pass

    def upsert(self, id: str, vector: Sequence[float], fetched_at: int) -> None:
        _validate_id(id)
        if len(vector) != self.dim:
            raise ValueError(f"vector dim {len(vector)} != expected {self.dim}")
        record = {"id": id, "vector": list(vector), "fetched_at": int(fetched_at)}
        (
            self._table.merge_insert("id")
            .when_matched_update_all()
            .when_not_matched_insert_all()
            .execute([record])
        )

    def search(self, query_vec: Sequence[float], k: int = 20) -> list[tuple[str, float]]:
        if len(query_vec) != self.dim:
            raise ValueError(f"query vector dim {len(query_vec)} != expected {self.dim}")
        rows = self._table.search(list(query_vec)).limit(k).to_list()
        return [(r["id"], float(r["_distance"])) for r in rows]

    def delete(self, id: str) -> None:
        _validate_id(id)
        # id is now guaranteed to be lowercase hex; safe to interpolate.
        self._table.delete(f"id = '{id}'")

    def __len__(self) -> int:
        return len(self._table)
