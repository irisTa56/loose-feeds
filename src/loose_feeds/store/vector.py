from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Protocol

import lancedb
import pyarrow as pa

from loose_feeds.domain.ids import validate_article_id

TABLE_NAME = "articles"


class VectorStore(Protocol):
    dim: int

    def upsert(
        self,
        id: str,
        vector: Sequence[float],
        fetched_at: int,
        content: str | None,
    ) -> None: ...

    def search(self, query_vec: Sequence[float], k: int = 20) -> list[tuple[str, float]]: ...

    def get_content(self, id: str) -> str | None: ...

    def list_ids_with_content(self, ids: Iterable[str]) -> set[str]: ...

    def delete(self, id: str) -> None: ...

    def close(self) -> None: ...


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
                pa.field("content", pa.string()),
            ]
        )
        # lancedb's `list_tables()` returns a paginated response object whose
        # `tables` attribute is the actual list; the response itself is not
        # iterable for `in` checks.
        existing_tables = list(self._db.list_tables().tables)
        if TABLE_NAME in existing_tables:
            self._table = self._db.open_table(TABLE_NAME)
            # RISK-103: turn an implicit write-time schema mismatch into an
            # explicit, actionable startup-time failure.
            existing = {f.name for f in self._table.schema}
            if "content" not in existing:
                raise RuntimeError(
                    "LanceDB table predates the content-column migration; "
                    f"remove `{self._path}` and re-ingest. "
                    "See plan/refactor-content-storage-lancedb-1.md."
                )
        else:
            self._table = self._db.create_table(TABLE_NAME, schema=schema)

    def close(self) -> None:
        # lancedb has no explicit close; method exists for fixture symmetry
        pass

    def upsert(
        self,
        id: str,
        vector: Sequence[float],
        fetched_at: int,
        content: str | None,
    ) -> None:
        validate_article_id(id)
        if len(vector) != self.dim:
            raise ValueError(f"vector dim {len(vector)} != expected {self.dim}")
        record = {
            "id": id,
            "vector": list(vector),
            "fetched_at": int(fetched_at),
            "content": content,
        }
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

    def get_content(self, id: str) -> str | None:
        """Return the stored body text for `id`, or None.

        PAT-101: collapses two cases on purpose — row absent and row present
        with NULL content both return None, since the caller (MCP recommender
        fallback) treats them identically.
        """
        validate_article_id(id)
        rows = self._table.search().where(f"id = '{id}'").limit(1).select(["content"]).to_list()
        if not rows:
            return None
        return rows[0].get("content")

    def list_ids_with_content(self, ids: Iterable[str]) -> set[str]:
        """Return the subset of `ids` whose stored `content` is non-null.

        Batch primitive used by the startup orphan check so the cross-store
        join is a single LanceDB scan rather than O(N) per-id reads.
        """
        id_list = list(ids)
        if not id_list:
            return set()
        for i in id_list:
            validate_article_id(i)
        quoted = ",".join(f"'{i}'" for i in id_list)
        rows = (
            self._table.search()
            .where(f"id IN ({quoted})")
            .limit(len(id_list))
            .select(["id", "content"])
            .to_list()
        )
        return {r["id"] for r in rows if r.get("content") is not None}

    def delete(self, id: str) -> None:
        validate_article_id(id)
        # id is now guaranteed to be lowercase hex; safe to interpolate.
        self._table.delete(f"id = '{id}'")

    def __len__(self) -> int:
        return len(self._table)
