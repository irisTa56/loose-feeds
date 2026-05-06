from dataclasses import dataclass

from loose_feeds.domain.components import Components


@dataclass(frozen=True)
class SearchHit:
    id: str
    canonical_url: str
    title: str | None
    status: str
    summary: str | None
    score: float


def search_articles(
    query: str,
    components: Components,
    *,
    status_filter: str | None = None,
    k: int = 20,
) -> list[SearchHit]:
    """Vector similarity search with SQLite-side status post-filtering (PAT-005).

    Retrieves a wider candidate set from LanceDB (`k * 4`) so that filtering
    by a sparse status still has a chance to fill `k` results. `score` is the
    LanceDB `_distance` value — smaller is closer.

    Caveat: when `status_filter` matches a very rare slice (e.g. one
    `recommended` row in a sea of `pending`), `k * 4` is not enough and the
    returned list will be shorter than `k`. Phase 1 accepts this — Phase 2+
    can either grow the candidate set adaptively or push the status filter
    into the vector query directly.
    """
    if k <= 0:
        return []
    [qvec] = components.embedder.embed_query([query])
    candidates = components.vector.search(qvec, k=k * 4)

    hits: list[SearchHit] = []
    for aid, score in candidates:
        article = components.meta.get_article(aid)
        if article is None:
            continue
        if status_filter is not None and article.status != status_filter:
            continue
        hits.append(
            SearchHit(
                id=article.id,
                canonical_url=article.canonical_url,
                title=article.title,
                status=article.status,
                summary=article.summary,
                score=score,
            )
        )
        if len(hits) >= k:
            break
    return hits
