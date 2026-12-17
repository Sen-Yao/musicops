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
from musicops.navidrome import map_index_path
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
    def cover_failure(code: str, *, stage: str, detail: dict[str, Any] | None = None, retryable: bool = False) -> None:
        raise ActionFailure(
            code,
            detail={"failure_stage": stage, **(detail or {})},
            retryable=retryable,
            suggested_action=("Change the cover source or repair the source resource." if not retryable else "Retry after the source service recovers."),
        )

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
            cover_failure("resource_field_missing", stage="source_missing", detail=detail)
        encoded = _payload(cover.get("cover_base64"), detail=detail)
        if len(encoded) > 20_000_000:
            cover_failure("resource_cover_too_large", stage="base64_size", detail=detail)
        try:
            data = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            cover_failure("resource_cover_invalid", stage="base64_decode", detail=detail)
        media_type = cover.get("media_type")
        if _digest(data) != cover.get("sha256"):
            cover_failure("resource_digest_mismatch", stage="digest", detail=detail)
    if len(data) > 15_000_000:
        cover_failure("resource_cover_too_large", stage="size")
    detected_mime = _image_mime_from_bytes(data)
    if media_type not in {"image/png", "image/jpeg"}:
        cover_failure("resource_cover_invalid", stage="declared_mime", detail={"declared_media_type": media_type})
    if media_type != detected_mime:
        cover_failure("resource_cover_invalid", stage="signature", detail={"declared_media_type": media_type, "detected_media_type": detected_mime})
    if validate_image:
        try:
            subprocess.run(
                ["ffmpeg", "-v", "error", "-xerror", "-threads", "1", "-max_pixels", "25000000",
                 "-i", "pipe:0", "-frames:v", "1", "-f", "null", "-"],
                input=data, capture_output=True, timeout=10, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            cover_failure("resource_cover_invalid", stage="image_decode", detail={"decoder": "ffmpeg"})
    return data, media_type, {
        **evidence, "sha256": _digest(data), "media_type": media_type, "size": len(data),
    }


def lyrics_resource(
    context: ActionContext, source: Any, *, target_file_path: str | None = None,
) -> tuple[str, dict[str, Any]]:
    evidence = source.model_dump(exclude_none=True)
    if source.type == "library_file":
        (text, tag, semantics), evidence["resolved_file_path"] = _read_file_resource(
            context, source.file_path, target_file_path,
            lambda file: context.library_inspector.embedded_lyrics_resource(file, source.tag, source.expected_sha256),
        )
        evidence["tag"] = tag
        evidence.update(semantics)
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



def _mapped_index_path(navidrome: Any, song: dict[str, Any]) -> tuple[str, str | None]:
    root = getattr(getattr(navidrome, "config", None), "reported_music_root", "")
    return map_index_path(_index_path(song), root)


def _filename_keys(song: dict[str, Any]) -> set[str]:
    stem = PurePosixPath(_index_path(song)).stem
    without_number = re.sub(r"^\d+(?:-\d+)?\s+-\s+", "", stem)
    return {identity_key(value) for value in (stem, without_number, song.get("title")) if value}


def _directory_candidates(
    root: Path, pending: dict[str, dict[str, Any]],
) -> tuple[dict[str, set[str]], int, int, bool]:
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
    directory_count = 0
    for directory in sorted(directories):
        directory_count += 1
        try:
            for path in islice(directory.iterdir(), 10001 - entries):
                entries += 1
                if entries > 10000:
                    return candidates, entries, directory_count, True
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
            return candidates, entries, directory_count, True
    return candidates, entries, directory_count, False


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



def _read_checked_path(
    library: Any,
    path: str,
    *,
    include: set[str],
    cache: dict[str, tuple[tuple[int, int, int, int, int], dict[str, Any]]],
    budget: int,
    size: int | None = None,
) -> tuple[str, dict[str, Any] | None]:
    try:
        location = library.resolve_path(path)
    except (OSError, RuntimeError):
        return "invalid_path", None
    if not location.get("ok"):
        return "invalid_path", None
    if not location.get("is_file"):
        return "file_missing" if not location.get("exists") else "not_a_file", None
    resolved = Path(location["resolved_path"])
    relative = resolved.relative_to(library.library_root).as_posix()
    try:
        before = _file_version(resolved)
        if size is not None and before[-1] != size:
            return "file_size_changed", None
        if relative not in cache:
            if len(cache) >= budget:
                return "tag_read_budget_exhausted", None
            cache[relative] = before, library.evidence_for_file(relative, include=include)
        previous, evidence = cache[relative]
        if previous != before or _file_version(resolved) != before or library._resolve(path) != resolved:
            return "file_changed_during_read", None
    except (ActionFailure, OSError, RuntimeError, ValueError):
        return "file_changed_during_read", None
    if not evidence.get("ok") or not evidence.get("exists"):
        return "file_unreadable", None
    return "verified", {
        **evidence,
        "file_path": relative,
        "file_identity": {"file_path": relative, "size_bytes": before[-1], "mtime_ns": before[3]},
    }


def _matches_index_file(song: dict[str, Any], evidence: dict[str, Any]) -> bool:
    metadata = dict(evidence.get("metadata") or {})
    if evidence.get("identity_artists"):
        metadata["artist"] = "; ".join(evidence["identity_artists"])
    return _identity_matches(song, metadata, index=True)


def _index_record_changed(previous: dict[str, Any], current: dict[str, Any]) -> bool:
    identity = {**current, "track_number": current.get("track"), "disc_number": current.get("discNumber")}
    return (
        not _identity_matches(previous, identity, index=True)
        or any(previous.get(key) and previous.get(key) != current.get(key) for key in ("size", "albumId", "suffix"))
    )


def read_library_track(context: ActionContext, model: Any, *, internal_file_version: bool = False) -> dict[str, Any]:
    library = context.library_inspector
    navidrome = context.navidrome_client
    include = set(model.include)
    cache: dict[str, tuple[tuple[int, int, int, int, int], dict[str, Any]]] = {}
    result: dict[str, Any] = {
        "ok": True, "evidence_source": "live_file", "scope": "exact_file",
        "match_status": "inconclusive", "index_requests": 0, "directory_entries_examined": 0,
        "directory_count": 0, "file_location_checks": 0,
    }

    def finish(status: str, evidence: dict[str, Any] | None = None) -> dict[str, Any]:
        result["location_status"] = status
        result["metadata_read_count"] = len(cache)
        if evidence is not None:
            projected = {key: value for key, value in evidence.items() if key not in {"identity_artists", "resolved_path"}}
            if internal_file_version:
                # Used only within one submission; never expose inode/device data in public results.
                projected["_verified_file_version"] = cache[evidence["file_path"]][0]
            if "metadata" not in include:
                projected["metadata"] = {}
                projected.pop("date_tags", None)
            if "audio" not in include:
                projected.pop("audio", None)
                projected.pop("duration", None)
            return {**projected, **result, "match_status": "found", "exists": True}
        return {"exists": False if status == "file_missing" else None, **result}

    def check(path: str, size: int | None = None) -> tuple[str, dict[str, Any] | None]:
        result["file_location_checks"] += 1
        return _read_checked_path(library, path, include=include | {"metadata", "audio", "identity_artists"},
                                  cache=cache, budget=20, size=size)

    path = model.file_path
    song_id = model.index_song_id
    if path is not None:
        evidence = library.evidence_for_file(path, include=include)
        if not evidence.get("ok"):
            raise ActionFailure("library_read_failed", detail=evidence)
        exists = evidence.get("exists", False)
        return {
            **evidence, **result, "file_location_checks": 1, "metadata_read_count": int(exists),
            "match_status": "found" if exists else "not_found",
            "location_status": "exact_path_exists" if exists else "exact_path_missing",
        }
    previous = None
    if model.source is not None:
        source = model.source
        operation = succeeded_source(context, source.operation_id, {"library.search", "navidrome.search"})
        indexed = operation.action == "navidrome.search"
        rows = [
            row for row in operation.result.get("results", [])
            if isinstance(row, dict) and row.get("id" if indexed else "file_path") == source.member
        ]
        if len(rows) != 1:
            raise ActionFailure("resource_search_member_unconfirmed", detail={"operation_id": operation.id})
        previous = rows[0]
        result["source_operation_id"] = operation.id
        if indexed:
            song_id = source.member
        else:
            if operation.result.get("search_strategy") == "filename_candidate_only":
                raise ActionFailure("resource_search_member_unverified", detail={"operation_id": operation.id})
            path = source.member

    if path is not None and previous is not None:
        size = previous.get("size_bytes")
        if type(size) is not int or size <= 0:
            return finish("size_evidence_missing")
        status, evidence = check(path, size)
        if evidence is not None:
            stamp = previous.get("file_identity") or {}
            if stamp.get("mtime_ns") is not None and stamp["mtime_ns"] != evidence["file_identity"]["mtime_ns"]:
                return finish("search_member_file_changed")
            if not _identity_matches(previous.get("metadata") or {}, evidence["metadata"], index=False):
                return finish("file_identity_unconfirmed")
        result["file_path"] = path
        return finish(status, evidence)

    result.update(scope="indexed_song_live_verification", index_song_id=song_id, index_requests=1)
    lookup = navidrome.song_by_id(song_id)
    if not lookup.get("ok"):
        raise ActionFailure("navidrome_lookup_failed", retryable=True, detail={
            "index_song_id": song_id, "reason": lookup.get("error_type"), "index_requests": 1,
        })
    song = lookup.get("song")
    if song is None:
        return finish("index_id_missing")
    result["index_record"] = song
    if song.get("id") != song_id or (previous is not None and (
        _index_record_changed(previous, song)
        or (internal_file_version and _index_path(previous) != _index_path(song))
    )):
        return finish("index_identity_changed")
    size = song.get("size")
    if type(size) is not int or size <= 0:
        return finish("size_evidence_missing")

    kind, candidate_path = _mapped_index_path(navidrome, song)
    result["reported_path_kind"] = kind
    status = kind
    evidence = None
    if candidate_path is not None:
        status, evidence = check(candidate_path, size)
        if evidence is not None and not _matches_index_file(song, evidence):
            status, evidence = "file_identity_unconfirmed", None
        if evidence is not None and kind == "reported_absolute":
            result["location_method"] = "reported_real_path"
            result["index_audio_comparison"] = _index_audio_comparison(song, evidence)
            return finish("verified", evidence)
        if status in {"invalid_path", "file_size_changed", "file_identity_unconfirmed", "file_changed_during_read", "file_unreadable"} and kind == "reported_absolute":
            return finish(status)
    if kind in {"invalid_index_path", "index_root_unmapped"} or status == "invalid_path":
        return finish(status)
    if status in {"file_unreadable", "file_changed_during_read"}:
        return finish("candidate_read_incomplete")

    candidates, entries, directories, limited = _directory_candidates(library.library_root, {song_id: {
        **song, "path": candidate_path or "",
    }})
    result.update(directory_entries_examined=entries, directory_count=directories, directory_lookup_limited=limited)
    if limited:
        return finish("directory_lookup_incomplete")
    matches = {evidence["file_path"]: evidence} if evidence is not None else {}
    unresolved = False
    for candidate in sorted(candidates[song_id] - {candidate_path}):
        state, item = check(candidate, size)
        if state == "tag_read_budget_exhausted":
            return finish(state)
        if item is not None and _matches_index_file(song, item):
            matches[item["file_path"]] = item
        if state in {"file_unreadable", "file_changed_during_read"}:
            unresolved = True
    result["verified_candidate_count"] = len(matches)
    if len(matches) > 1:
        return finish("ambiguous_local_files")
    if unresolved:
        return finish("candidate_read_incomplete")
    if not matches:
        return finish(status if status not in {"relative_or_virtual", "unreported"} else "local_file_unconfirmed")
    result["location_method"] = "bounded_filename_size_and_tags"
    evidence = next(iter(matches.values()))
    result["index_audio_comparison"] = _index_audio_comparison(song, evidence)
    return finish("verified", evidence)


def snapshot_selected_target(context: ActionContext, source: Any) -> tuple[str, dict[str, Any]]:
    """Bind a retained, verified search member to the existing approval snapshot."""
    from musicops.actions import LibraryReadInput

    read = read_library_track(
        context, LibraryReadInput(source=source, include=["metadata"]), internal_file_version=True,
    )
    path = read.get("file_path")
    version = read.get("_verified_file_version")
    if read.get("match_status") != "found" or not path or version is None:
        raise ActionFailure("resource_target_unconfirmed", detail={
            "operation_id": source.operation_id, "member": source.member,
            "location_status": read.get("location_status"),
        })
    library = context.library_inspector
    try:
        resolved = library._resolve(path)
        if _file_version(resolved) != version:
            raise ActionFailure("resource_target_changed")
        snapshot = library.file_snapshot(path)
        if resolved.relative_to(library.library_root).as_posix() != path or library._resolve(path) != resolved or _file_version(resolved) != version:
            raise ActionFailure("resource_target_changed")
    except (OSError, RuntimeError, ValueError) as exc:
        if isinstance(exc, ActionFailure):
            raise
        raise ActionFailure("resource_target_changed") from exc
    if not snapshot.get("ok") or not snapshot.get("exists") or not snapshot.get("sha256"):
        raise ActionFailure("resource_target_unconfirmed")
    snapshot["selected_file_version_sha256"] = _digest(_canonical_json(version).encode("utf-8"))
    return path, snapshot


def selected_target_version_matches(context: ActionContext, path: str, expected: str) -> bool:
    try:
        library = context.library_inspector
        resolved = library._resolve(path)
        return (resolved.relative_to(library.library_root).as_posix() == path
                and _digest(_canonical_json(_file_version(resolved)).encode("utf-8")) == expected)
    except (ValueError, OSError, RuntimeError):
        return False


def _index_audio_comparison(song: dict[str, Any], evidence: dict[str, Any]) -> dict[str, Any]:
    audio = evidence.get("audio") or {}
    differences = []
    compared = []
    for indexed, live, value in (
        ("bitRate", "bitrate_kbps", round(audio["bitrate_bps"] / 1000) if audio.get("bitrate_bps") else None),
        ("samplingRate", "sample_rate_hz", audio.get("sample_rate_hz")),
        ("bitDepth", "bit_depth", audio.get("bit_depth")),
    ):
        if song.get(indexed) is not None and value is not None:
            compared.append(live)
            if song[indexed] != value:
                differences.append({"field": live, "indexed": song[indexed], "live_file": value})
    return {"compared": compared, "differences": differences}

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
        size = snapshot.get("size" if index else "size_bytes")
        if not isinstance(size, int) or size <= 0:
            return "size_evidence_missing", None
        status, evidence = _read_checked_path(
            library, path, include={"metadata", "audio", "identity_artists"},
            cache=cached, budget=max_scanned, size=size,
        )
        if evidence is None:
            return status, None
        matched = _matches_index_file(snapshot, evidence) if index else _identity_matches(
            snapshot.get("metadata") or {}, evidence["metadata"], index=False,
        )
        return ("verified", evidence) if matched else ("file_identity_unconfirmed", None)

    for member, row in selected.items():
        if index:
            lookup = context.navidrome_client.song_by_id(member)
            current = lookup.get("song")
            if not lookup.get("ok") or not current:
                issues.append({"member": member, "status": "index_id_missing" if lookup.get("ok") else "index_lookup_failed"})
                continue
            if current.get("id") != member or _index_record_changed(row, current):
                issues.append({"member": member, "status": "index_identity_changed"})
                continue
            if current.get("albumId"):
                current_songs.append(current)
            kind, mapped = _mapped_index_path(context.navidrome_client, current)
            if mapped is None and kind != "unreported":
                issues.append({"member": member, "status": kind})
                continue
            status, evidence = file_match(mapped, current) if mapped is not None else ("file_missing", None)
            if kind == "relative_or_virtual" or status == "file_missing":
                pending[member] = {**current, "path": mapped or ""}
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
        candidates, directory_entries, _directory_count, lookup_limited = _directory_candidates(library.library_root, pending)
        for member, song in pending.items():
            if lookup_limited:
                issues.append({"member": member, "status": "directory_lookup_incomplete"})
                continue
            matches = {}
            budget_exhausted = False
            unreadable = False
            for path in sorted(candidates[member]):
                status, evidence = file_match(path, song)
                if status == "tag_read_budget_exhausted":
                    budget_exhausted = True
                    break
                if status in {"file_unreadable", "file_changed_during_read"}:
                    unreadable = True
                if evidence is not None:
                    matches[evidence["file_path"]] = evidence
            if len(matches) == 1 and not budget_exhausted and not unreadable:
                path, evidence = next(iter(matches.items()))
                verified[path] = evidence
                observations.append({"member": member, "file_path": path, "method": "bounded_filename_size_and_tags"})
            else:
                status = "ambiguous_local_files" if len(matches) > 1 else (
                    "tag_read_budget_exhausted" if budget_exhausted else
                    "candidate_read_incomplete" if unreadable else "local_file_unconfirmed"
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
