"""Resolve explicit library and Ledger resources for existing Actions."""

from __future__ import annotations

import base64
import binascii
import hashlib
import re
import subprocess
import time
from itertools import islice
from pathlib import Path, PurePosixPath
from typing import Any

from musicops.actions import ActionContext, ActionFailure, _canonical_json
from musicops.identity import identity_key, normalize_artist_identity
from musicops.library import _image_mime_from_bytes, _safe_int, lyrics_text_format
from musicops.store import OperationRecord


def succeeded_source(context: ActionContext, operation_id: str, actions: set[str]) -> OperationRecord:
    operation = context.store.get_operation(operation_id)
    detail = {"operation_id": operation_id}
    if operation is None:
        raise ActionFailure("resource_operation_not_found", detail=detail)
    if operation.action not in actions:
        raise ActionFailure("resource_operation_type_mismatch", detail={**detail, "allowed_actions": sorted(actions)})
    if operation.status != "succeeded":
        raise ActionFailure("resource_operation_not_succeeded", detail={**detail, "status": operation.status},
                            retryable=operation.status in {"queued", "running"})
    if operation.payload_expires_at <= time.time():
        raise ActionFailure("resource_expired", detail=detail)
    if not operation.result:
        raise ActionFailure("resource_result_missing", detail=detail)
    return operation


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _payload(value: Any, *, detail: dict[str, Any]) -> str:
    if isinstance(value, dict) and value.get("omitted"):
        raise ActionFailure("resource_expired", detail=detail)
    if not isinstance(value, str) or not value.strip():
        raise ActionFailure("resource_field_missing", detail=detail)
    return value


def _file_source_path(context: ActionContext, source: str, target: str | None) -> Path:
    library = context.library_inspector
    try:
        lookup = library.resolve_path(source)
        target_lookup = library.resolve_path(target) if target is not None else None
    except (OSError, RuntimeError) as exc:
        raise ActionFailure("resource_path_invalid") from exc
    if not lookup.get("ok") or (target_lookup is not None and not target_lookup.get("ok")):
        raise ActionFailure("resource_path_invalid", detail={"source_file_path": source, "target_file_path": target})
    if not lookup["is_file"]:
        raise ActionFailure("resource_file_missing", detail={"file_path": source})
    path = Path(lookup["resolved_path"])
    if target_lookup is None:
        return path
    target_path = Path(target_lookup["resolved_path"])
    try:
        aliases_target = target_lookup["is_file"] and path.samefile(target_path)
    except OSError as exc:
        raise ActionFailure("resource_file_changed", detail={"file_path": source}) from exc
    if path == target_path or aliases_target:
        raise ActionFailure("resource_source_is_target", detail={"file_path": target})
    return path


def _file_version(path: Path) -> tuple[int, int, int, int, int]:
    try:
        info = path.stat()
    except OSError as exc:
        raise ActionFailure("resource_file_changed") from exc
    return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size


def _read_file_resource(context: ActionContext, source: str, target: str | None, read: Any) -> tuple[Any, Any]:
    path = _file_source_path(context, source, target)
    before = _file_version(path)
    relative = path.relative_to(context.library_inspector.library_root).as_posix()
    try:
        value = read(relative)
    except (ValueError, OSError, RuntimeError) as exc:
        code = str(exc)
        if not code.startswith("resource_"):
            code = "resource_file_unreadable"
        raise ActionFailure(code, detail={"file_path": source}) from exc
    try:
        unchanged = path == _file_source_path(context, source, target) and _file_version(path) == before
    except ActionFailure as exc:
        raise ActionFailure("resource_file_changed", detail={"file_path": source}) from exc
    if not unchanged:
        raise ActionFailure("resource_file_changed", detail={"file_path": source})
    return value, relative


def cover_resource(
    context: ActionContext, source: Any, *, target_file_path: str | None = None, validate_image: bool = False,
) -> tuple[bytes, str, dict[str, Any]]:
    evidence = source.model_dump(exclude_none=True)
    if source.type == "library_file":
        (data, media_type), evidence["resolved_file_path"] = _read_file_resource(
            context, source.file_path, target_file_path,
            lambda file: context.library_inspector.embedded_cover(file, source.cover_sha256),
        )
    else:
        operation = succeeded_source(context, source.operation_id, {"metadata.fetch"})
        cover = operation.result.get("cover") or {}
        detail = {"operation_id": operation.id, "field": "cover"}
        if cover.get("status") != "available":
            raise ActionFailure("resource_field_missing", detail=detail)
        encoded = _payload(cover.get("cover_base64"), detail=detail)
        if len(encoded) > 20_000_000:
            raise ActionFailure("resource_cover_too_large", detail=detail)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ActionFailure("resource_cover_invalid", detail=detail) from exc
        media_type = cover.get("media_type")
        if _digest(data) != cover.get("sha256"):
            raise ActionFailure("resource_digest_mismatch", detail=detail)
    if len(data) > 15_000_000:
        raise ActionFailure("resource_cover_too_large")
    if media_type not in {"image/png", "image/jpeg"} or media_type != _image_mime_from_bytes(data):
        raise ActionFailure("resource_cover_invalid")
    if validate_image:
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-xerror", "-threads", "1", "-max_pixels", "25000000",
                 "-i", "pipe:0", "-frames:v", "1", "-f", "null", "-"],
                input=data, capture_output=True, timeout=10, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise ActionFailure("resource_cover_invalid") from exc
    return data, media_type, {
        **evidence, "sha256": _digest(data), "media_type": media_type, "size": len(data),
    }


def lyrics_resource(
    context: ActionContext, source: Any, *, target_file_path: str | None = None,
) -> tuple[str, dict[str, Any]]:
    evidence = source.model_dump(exclude_none=True)
    if source.type == "library_file":
        (text, tag), evidence["resolved_file_path"] = _read_file_resource(
            context, source.file_path, target_file_path,
            lambda file: context.library_inspector.embedded_lyrics(file, source.tag, source.expected_sha256),
        )
        evidence["tag"] = tag
        expected = source.expected_sha256
    else:
        op = succeeded_source(context, source.operation_id, {"lyrics.fetch"})
        key = source.variant + "_lrc"
        detail = {"operation_id": op.id, "field": key}
        text = _payload(op.result.get(key), detail=detail)
        expected = _payload(op.result.get(key + "_sha256"), detail=detail)
    if len(text) > 500_000:
        raise ActionFailure("resource_lyrics_too_large")
    sha256 = _digest(text.encode("utf-8"))
    if expected and sha256 != expected.lower():
        raise ActionFailure("resource_digest_mismatch", detail=evidence)
    return text, {**evidence, "sha256": sha256, "format": lyrics_text_format(text)}


def release_manifest(context: ActionContext, operation_id: str) -> tuple[dict[str, Any], str]:
    operation = succeeded_source(context, operation_id, {"metadata.fetch"})
    manifest = operation.result.get("manifest")
    expected = operation.result.get("manifest_sha256")
    if (not isinstance(manifest, dict) or not isinstance(manifest.get("tracks"), list)
            or not manifest["tracks"] or any(not isinstance(track, dict) for track in manifest["tracks"])):
        raise ActionFailure("resource_field_missing", detail={"operation_id": operation.id, "field": "manifest.tracks"})
    actual = _digest(_canonical_json(manifest).encode("utf-8"))
    if not expected or actual != expected:
        raise ActionFailure("resource_digest_mismatch", detail={"operation_id": operation.id, "field": "manifest"})
    return manifest, actual


def metadata_resource(context: ActionContext, item: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    source = item.metadata_source
    manifest, digest = release_manifest(context, source.operation_id)
    matches = [track for track in manifest["tracks"] if track.get("provider_track_id") == source.provider_track_id]
    if len(matches) != 1:
        raise ActionFailure("resource_metadata_track_ambiguous" if matches else "resource_metadata_track_missing",
                            detail={"operation_id": source.operation_id, "provider_track_id": source.provider_track_id})
    track = matches[0]
    missing = sorted({field for field in source.fields if not str(track.get(field) or "").strip()})
    if missing:
        raise ActionFailure("resource_field_missing", detail={"operation_id": source.operation_id, "fields": missing})
    selected = {field: str(track[field]) for field in source.fields}
    return {**item.fields, **selected}, {**source.model_dump(), "manifest_sha256": digest}


def _identity_matches(expected: dict[str, Any], actual: dict[str, Any], *, index: bool) -> bool:
    if not all(identity_key(expected.get(key)) and identity_key(expected[key]) == identity_key(actual.get(key))
               for key in ("title", "album")):
        return False
    artists = [
        normalize_artist_identity(str(row.get("artist") or "").replace(chr(0x2022), ";"))
        for row in (expected, actual)
    ]
    if not artists[0][0] or artists[0] != artists[1] or artists[0][1]:
        return False
    pairs = (("track", "track_number"), ("discNumber", "disc_number")) if index else (
        ("track_number", "track_number"), ("disc_number", "disc_number"),
    )
    return all(
        not expected.get(expected_key)
        or _safe_int(expected[expected_key]) == (_safe_int(actual.get(actual_key)) or (1 if actual_key == "disc_number" else 0))
        for expected_key, actual_key in pairs
    )


def _index_path(song: dict[str, Any]) -> str:
    return str(song.get("path") or "").replace(chr(92), "/")


def _filename_keys(song: dict[str, Any]) -> set[str]:
    stem = PurePosixPath(_index_path(song)).stem
    without_number = re.sub(r"^\d+(?:-\d+)?\s+-\s+", "", stem)
    return {identity_key(value) for value in (stem, without_number, song.get("title")) if value}


def _directory_candidates(
    root: Path, pending: dict[str, dict[str, Any]],
) -> tuple[dict[str, set[str]], int, bool]:
    by_key: dict[str, set[str]] = {}
    directories = {root}
    for member, song in pending.items():
        for key in _filename_keys(song):
            by_key.setdefault(key, set()).add(member)
        try:
            parent = (root / PurePosixPath(_index_path(song)).parent).resolve()
        except (OSError, RuntimeError):
            continue
        if root in parent.parents and parent.is_dir():
            directories.add(parent)
    candidates: dict[str, set[str]] = {member: set() for member in pending}
    entries = 0
    for directory in sorted(directories):
        try:
            for path in islice(directory.iterdir(), 10001 - entries):
                entries += 1
                if entries > 10000:
                    return candidates, entries, True
                stem = identity_key(path.stem)
                keys = {stem}
                keys.update(stem[:match.start()] for match in re.finditer(r" - ", stem))
                members = set().union(*(by_key.get(key, set()) for key in keys))
                if not members:
                    continue
                for member in members:
                    suffix = pending[member].get("suffix") or PurePosixPath(_index_path(pending[member])).suffix.lstrip(".")
                    if suffix and path.suffix.lower() == "." + str(suffix).lower():
                        candidates[member].add(path.relative_to(root).as_posix())
        except OSError:
            return candidates, entries, True
    return candidates, entries, False


def _selected_search_rows(
    source: Any, result: dict[str, Any], *, key: str,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], bool]:
    raw = result.get("results")
    if not isinstance(raw, list):
        raise ActionFailure("resource_field_missing", detail={"operation_id": source.operation_id, "field": "results"})
    rows: dict[str, dict[str, Any]] = {}
    issues = []
    invalid_count = 0
    duplicate_ids = set()
    for row in raw:
        member = row.get(key) if isinstance(row, dict) else None
        if not isinstance(member, str) or not member:
            invalid_count += 1
            continue
        if member in rows and rows[member] != row:
            duplicate_ids.add(member)
        rows[member] = row
    if invalid_count:
        issues.append({"status": "invalid_result_members", "count": invalid_count})
    included = set(source.include_members) if source.include_members is not None else set(rows)
    excluded = set(source.exclude_members)
    for member in sorted((included | excluded) - rows.keys()):
        issues.append({"member": member, "status": "not_in_search_result"})
    selected = {}
    for member, row in rows.items():
        if member in included and member not in excluded:
            if member in duplicate_ids:
                issues.append({"member": member, "status": "conflicting_result_members"})
            else:
                selected[member] = row
    return selected, issues, included != set(rows) or bool(excluded)


def diagnose_search_collection(
    context: ActionContext, source: Any, *, max_scanned: int,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
    started = time.perf_counter()
    operation = succeeded_source(context, source.operation_id, {"library.search", "navidrome.search"})
    result = operation.result
    index = operation.action == "navidrome.search"
    selected, issues, subset = _selected_search_rows(source, result, key="id" if index else "file_path")
    library = context.library_inspector
    cached: dict[str, tuple[tuple[int, int, int, int, int], dict[str, Any]]] = {}
    location_checks = 0
    directory_entries = 0
    verified: dict[str, dict[str, Any]] = {}
    observations = []
    current_songs = []
    pending: dict[str, dict[str, Any]] = {}

    def file_match(path: str, snapshot: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        nonlocal location_checks
        location_checks += 1
        try:
            location = library.resolve_path(path)
        except (OSError, RuntimeError):
            return "invalid_path", None
        if not location.get("ok"):
            return "invalid_path", None
        if not location.get("is_file"):
            return "file_missing", None
        size = snapshot.get("size" if index else "size_bytes")
        if not isinstance(size, int) or size <= 0:
            return "size_evidence_missing", None
        resolved = Path(location["resolved_path"])
        try:
            before = _file_version(resolved)
            if before[-1] != size:
                return "file_size_changed", None
            relative = resolved.relative_to(library.library_root).as_posix()
            if relative not in cached:
                if len(cached) >= max_scanned:
                    return "tag_read_budget_exhausted", None
                cached[relative] = (
                    before, library.evidence_for_file(relative, include={"metadata", "audio", "identity_artists"}),
                )
            version, evidence = cached[relative]
            if version != before or _file_version(resolved) != before:
                return "file_changed_during_read", None
        except (ActionFailure, OSError, ValueError):
            return "file_changed_during_read", None
        identity = snapshot if index else snapshot.get("metadata") or {}
        metadata = dict(evidence.get("metadata") or {})
        if index and evidence.get("identity_artists"):
            metadata["artist"] = "; ".join(evidence["identity_artists"])
        if not evidence.get("ok") or not _identity_matches(identity, metadata, index=index):
            return "file_identity_unconfirmed", None
        return "verified", evidence

    for member, row in selected.items():
        if index:
            lookup = context.navidrome_client.song_by_id(member)
            current = lookup.get("song")
            if not lookup.get("ok") or not current:
                issues.append({"member": member, "status": "index_id_missing" if lookup.get("ok") else "index_lookup_failed"})
                continue
            current_identity = {**current, "track_number": current.get("track"), "disc_number": current.get("discNumber")}
            if (current.get("id") != member or not _identity_matches(row, current_identity, index=True)
                    or (row.get("size") and row["size"] != current.get("size"))):
                issues.append({"member": member, "status": "index_identity_changed"})
                continue
            if current.get("albumId"):
                current_songs.append(current)
            status, evidence = file_match(_index_path(current), current)
            if status == "file_missing":
                pending[member] = current
                continue
        else:
            status, evidence = file_match(member, row)
        if evidence is None:
            issues.append({"member": member, "status": status})
        else:
            path = evidence["file_path"]
            verified[path] = evidence
            observations.append({"member": member, "file_path": path, "method": "current_index_path" if index else "library_search_path"})

    lookup_limited = False
    if pending:
        candidates, directory_entries, lookup_limited = _directory_candidates(library.library_root, pending)
        for member, song in pending.items():
            if lookup_limited:
                issues.append({"member": member, "status": "directory_lookup_incomplete"})
                continue
            matches = {}
            budget_exhausted = False
            for path in sorted(candidates[member]):
                status, evidence = file_match(path, song)
                if status == "tag_read_budget_exhausted":
                    budget_exhausted = True
                    break
                if evidence is not None:
                    matches[evidence["file_path"]] = evidence
            if len(matches) == 1 and not budget_exhausted:
                path, evidence = next(iter(matches.items()))
                verified[path] = evidence
                observations.append({"member": member, "file_path": path, "method": "bounded_filename_size_and_tags"})
            else:
                status = "ambiguous_local_files" if len(matches) > 1 else (
                    "tag_read_budget_exhausted" if budget_exhausted else "local_file_unconfirmed"
                )
                issues.append({"member": member, "status": status, "candidate_count": len(candidates[member])})

    limit = result.get("limit", operation.input.get("limit"))
    limit_reached = isinstance(limit, int) and len(result["results"]) >= limit
    collection = {
        "operation_id": operation.id, "action": operation.action, "path_kind": "index_record" if index else "library_file",
        "source_result_count": len(result["results"]), "selected_count": len(selected),
        "subset_selected": subset, "limit_reached": limit_reached,
        "search_exhaustive": None if index else result.get("search_exhaustive") is True,
        "search_partial": bool(result.get("partial")), "selected_members_resolved": not issues,
        "album_scope": "returned_search_members_only",
        "verified_members": observations, "unresolved_members": issues,
        "directory_entries_examined": directory_entries, "file_location_checks": location_checks,
        "metadata_read_count": len(cached), "elapsed_seconds": round(time.perf_counter() - started, 6),
    }
    return verified, collection, current_songs
