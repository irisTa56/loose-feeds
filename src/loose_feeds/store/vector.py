from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Protocol

import lancedb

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

    def get_vectors(self, ids: Iterable[str]) -> dict[str, list[float]]: ...

    def list_ids_with_content(self, ids: Iterable[str]) -> set[str]: ...

    def delete(self, id: str) -> None: ...

    def close(self) -> None: ...


class LanceVectorStore:
    """Thin wrapper over the LanceDB `articles` table.

    The caller MUST run `loose_feeds.store.migrations.run_migrations` against
    `path.parent` before constructing this store. The store assumes the
    table already exists (created by the v1 migration) and does not bootstrap
    schema itself.
    """

    def __init__(self, path: str | Path, dim: int) -> None:
        self._path = str(path)
        self.dim = dim
        self._db = lancedb.connect(self._path)
        self._table = self._db.open_table(TABLE_NAME)
        # Fail fast if `dim` disagrees with the table's `vector` field width.
        # The table's width is fixed at create time by the migration runner;
        # if a caller constructs this store with a different dim (e.g.,
        # because run_migrations was called with a different embedder),
        # upserts would otherwise fail with confusing LanceDB-internal
        # errors at first write.
        vec_field = self._table.schema.field("vector")
        actual_dim = getattr(vec_field.type, "list_size", None)
        if actual_dim != dim:
            raise RuntimeError(
                f"LanceVectorStore opened with dim={dim} but the `articles` "
                f"table's vector field is dim={actual_dim}. This usually "
                f"means run_migrations was called with a different dim than "
                f"the embedder this store was built for."
            )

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
        # CON-706: pin the distance metric to cosine. LanceDB defaults to L2,
        # and `voyage-3` returns L2-normalized vectors, so L2 distance and
        # cosine distance occupy different threshold spaces. The anchor floor
        # threshold (ANCHOR_THRESHOLD_DISTANCE in domain/prefilter.py) is
        # derived as 1 - cos_sim and only makes sense under cosine.
        rows = (
            self._table.search(list(query_vec))
            .metric("cosine")  # ty: ignore[unresolved-attribute]
            .limit(k)
            .to_list()
        )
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

    def get_vectors(self, ids: Iterable[str]) -> dict[str, list[float]]:
        """Fetch the stored embedding vectors for `ids` in one scan.

        Returns a `{id: vector}` dict so callers can detect missing ids by
        absence rather than positional alignment. Reuses the
        `where("id IN (...)")` pattern used by `list_ids_with_content`.
        """
        id_list = list(ids)
        if not id_list:
            return {}
        for i in id_list:
            validate_article_id(i)
        quoted = ",".join(f"'{i}'" for i in id_list)
        rows = (
            self._table.search()
            .where(f"id IN ({quoted})")
            .limit(len(id_list))
            .select(["id", "vector"])
            .to_list()
        )
        # No defensive `vector is not None` filter — the upsert path is the
        # only writer and always supplies a vector. Absence from the dict
        # means absent from LanceDB. A NULL vector would surface as a
        # TypeError on the list comprehension, which is the right failure
        # mode: silent drop would hide cross-store drift from callers
        # (`_compute_centroid_payload`'s `HISTORY_THRESHOLD` check, the orphan scan).
        return {r["id"]: [float(x) for x in r["vector"]] for r in rows}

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
