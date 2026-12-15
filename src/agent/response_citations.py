"""Select public RAG citations from independently verified graph evidence."""
from typing import Any, Dict, List

DEFAULT_RAG_CITATION_LIMIT = 3


def rag_citation_limit(rag_service: Any) -> int:
    """Use the configured response limit or the shared default."""
    try:
        value = int(getattr(rag_service, "answer_citation_k", DEFAULT_RAG_CITATION_LIMIT))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_RAG_CITATION_LIMIT
    return value if value > 0 else DEFAULT_RAG_CITATION_LIMIT


def verified_citations(result: Dict[str, Any], rag_service: Any) -> List[Dict[str, Any]]:
    """Filter and deduplicate sources before applying the public citation limit.

    For multi-question answers, use verified sub-question order and retain
    metadata from earlier searches, even when the final search misses.
    """
    verified = set(result.get("evidence_refs") or [])
    if result.get("error_code") or not verified:
        return []
    info = result.get("node_exec_info") or {}
    last = getattr(rag_service, "last_search", None) or {}
    provenance = last.get("rag_provenance") or []
    by_id = {}
    for source in provenance:
        cid = source.get("chunk_id")
        if cid in verified:
            by_id.setdefault(cid, source)

    subs = info.get("sub_questions") or []
    if subs:
        for evidence in (info.get("rag_search_output") or {}).get("evidences") or []:
            cid = evidence.get("evidence_id")
            if cid in verified and cid not in by_id:
                by_id[cid] = {
                    "chunk_id": cid,
                    "title": evidence.get("title"),
                    "locator": evidence.get("locator"),
                    "reason": evidence.get("reason"),
                }
        order = (cid for sub in subs for cid in (sub.get("chunk_ids") or []))
    else:
        order = iter(by_id)

    selected = []
    seen = set()
    limit = rag_citation_limit(rag_service)
    for cid in order:
        if cid in by_id and cid not in seen:
            selected.append(by_id[cid])
            seen.add(cid)
            if len(selected) == limit:
                break
    return selected
