"""Narrow, opt-in access boundary for the owner-private ChatGPT plugin."""
from __future__ import annotations

import hashlib
import re
import secrets
from typing import Any

from fastapi import HTTPException

from musicops.store import OperationRecord

READ_ACTIONS = frozenset({"navidrome.search", "library.read"})
READ_FIELDS = frozenset({"metadata", "audio", "lyrics_summary", "cover_summary"})
SEARCH_FIELDS = ("id", "title", "artist", "album", "albumId", "suffix", "bitRate",
                 "samplingRate", "bitDepth", "duration", "size")
READ_METADATA = ("title", "artist", "album", "album_artist", "track", "disc", "date", "year")
SCOPE_FIELDS = ("ok", "evidence_source", "scope", "match_status", "partial", "incomplete_reason",
                "index_coverage", "index_rows_observed", "indexed_match_count", "result_count",
                "next_offset", "location_status", "exists", "format", "audio_type",
                "duration_seconds", "metadata_read_count")


def configure_digest(value: str | None) -> str:
    """No configuration means disabled; malformed configuration fails closed."""
    if not value:
        return ""
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("MUSICOPS_CHATGPT_TOKEN_SHA256 must be a SHA-256 hex digest")
    return value.lower()


def credential_matches(token: str, digest: str) -> bool:
    return bool(digest and re.fullmatch(r"[a-f0-9]{64}", token)
                and secrets.compare_digest(hashlib.sha256(token.encode("ascii")).hexdigest(), digest))


def request_namespace(digest: str) -> str:
    return "chatgpt-ro:" + digest[:24] + ":"


def scoped_request_id(request_id: str, digest: str) -> str:
    if len(request_id) > 100 or not re.fullmatch(r"[0-9A-Za-z_-]{8,100}", request_id):
        raise HTTPException(422, "invalid_chatgpt_request_id")
    return request_namespace(digest) + request_id


def owns(operation: OperationRecord | None, digest: str) -> bool:
    return bool(operation and operation.action in READ_ACTIONS and not operation.approval_id
                and operation.request_id.startswith(request_namespace(digest)))


def allow_submission(action: str, data: dict[str, Any], digest: str, store: Any) -> None:
    """Check before action validation or any business I/O/Operation creation."""
    if action == "navidrome.search":
        if set(data) - {"query", "limit"} or "query" not in data:
            raise HTTPException(403, "chatgpt_keyword_search_only")
        query = data["query"]
        limit = data.get("limit", 20)
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise HTTPException(422, "invalid_chatgpt_query")
        if type(limit) is not int or not 1 <= limit <= 20:
            raise HTTPException(422, "invalid_chatgpt_limit")
        return
    if action == "library.read":
        if set(data) - {"source", "include"} or "source" not in data:
            raise HTTPException(403, "chatgpt_selected_member_only")
        source = data["source"]
        include = data.get("include", list(READ_FIELDS))
        if (not isinstance(source, dict) or set(source) != {"operation_id", "member"}
                or not isinstance(source["operation_id"], str)
                or not isinstance(source["member"], str)
                or not source["member"] or len(source["member"]) > 500):
            raise HTTPException(422, "invalid_chatgpt_source")
        if (not isinstance(include, list) or not include
                or len(include) > len(READ_FIELDS)
                or any(not isinstance(item, str) or item not in READ_FIELDS for item in include)):
            raise HTTPException(403, "chatgpt_summary_fields_only")
        op = store.get_operation(source["operation_id"])
        if (not owns(op, digest) or op.action != "navidrome.search" or op.status != "succeeded"):
            raise HTTPException(404, "chatgpt_source_not_found")
        result = op.result or {}
        matches = [row for row in result.get("results", []) if isinstance(row, dict)
                   and row.get("id") == source["member"]]
        if len(matches) != 1:
            raise HTTPException(422, "chatgpt_search_member_unconfirmed")
        return
    raise HTTPException(403, "chatgpt_action_forbidden")


def _select(value: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {k: value[k] for k in keys if k in value and
            (value[k] is None or isinstance(value[k], (str, int, float, bool)))}


def project_operation(operation: OperationRecord) -> dict[str, Any]:
    """Return only selected status/evidence; no paths, raw lyric text, or error details."""
    output = {"operation_id": operation.id, "action": operation.action, "status": operation.status}
    if isinstance(operation.result, dict):
        result = operation.result
        public = _select(result, SCOPE_FIELDS)
        if operation.action == "navidrome.search":
            public["results"] = [_select(row, SEARCH_FIELDS) for row in result.get("results", [])
                                 if isinstance(row, dict)]
        elif operation.action == "library.read" and result.get("match_status") == "found":
            include = set(operation.input.get("include", READ_FIELDS))
            if "metadata" in include:
                public["metadata"] = _select(result.get("metadata"), READ_METADATA)
            if "audio" in include:
                public["audio"] = _select(result.get("audio"), (
                    "evidence_source", "bitrate_bps", "sample_rate_hz", "bit_depth", "bitrate_mode"))
            if "lyrics_summary" in include:
                public["lyrics"] = _select(result.get("lyrics"), ("present", "length", "line_count"))
                lyrics = result.get("lyrics")
                if isinstance(lyrics, dict):
                    public["lyrics"]["choices"] = [_select(c, ("format", "language", "lyrics_type")) for c in lyrics.get("choices", []) if isinstance(c, dict)]
            if "cover_summary" in include:
                public["cover"] = _select(result.get("cover"), ("present", "count", "requested"))
        output["result"] = public
    if operation.error:
        # Details may contain external/provider text or private host paths.
        output["error"] = _select(operation.error, ("code", "retryable", "uncertain"))
    return output
