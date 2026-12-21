"""Resolve translation inputs and verify bound bilingual output before publication."""
from __future__ import annotations

import hashlib
from typing import Any

from musicops.actions import ActionContext, ActionFailure
from musicops.agent_translation import assemble_bilingual_lrc, validate_canonical_sha256
from musicops.identity import identity_compatible
from musicops.resource_refs import succeeded_source


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_text(text: Any, expected: Any) -> tuple[str, str]:
    if not isinstance(text, str) or not text.strip():
        raise ActionFailure("canonical_lyrics_missing")
    if not isinstance(expected, str):
        raise ActionFailure("canonical_sha256_invalid")
    try:
        validate_canonical_sha256(text, expected)
    except ValueError as exc:
        raise ActionFailure(str(exc)) from exc
    return text, digest(text)


def _identity(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not all(isinstance(value.get(key), str) and value[key].strip() for key in ("title", "artist")):
        raise ActionFailure("lyrics_identity_unconfirmed")
    return {key: str(value.get(key) or "") for key in ("title", "artist", "album")}


def canonical_translation_source(context: ActionContext, operation_id: str) -> tuple[str, str, dict, dict]:
    operation = succeeded_source(context, operation_id, {"lyrics.fetch", "lyrics.resolve_masks", "library.read"})
    result = operation.result
    if operation.action == "library.read":
        if "lyrics_text" not in operation.input.get("include", []) or not result.get("exists"):
            raise ActionFailure("translation_requires_selected_library_lyrics")
        lyrics = result.get("lyrics") or {}
        text = lyrics.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ActionFailure("canonical_lyrics_missing")
        # The retained read is the immutable source. Verify its selected text
        # against the advertised choice hash when the file format provides one.
        expected = lyrics.get("sha256")
        if not expected:
            choices = [row for row in lyrics.get("choices", []) if row.get("tag") == lyrics.get("source")]
            if len(choices) != 1:
                raise ActionFailure("translation_library_lyrics_ambiguous")
            expected = choices[0].get("sha256")
        text, value = _check_text(text, expected)
        return text, value, _identity(result.get("metadata")), {"kind": "library_file", "source_operation_id": operation.id}
    if operation.action == "lyrics.resolve_masks":
        if result.get("resolution_status") != "resolved":
            raise ActionFailure("masked_lyrics_resolution_not_resolved")
        original_id = result.get("canonical_source_operation_id") or ""
        succeeded_source(context, original_id, {"lyrics.fetch"})
        _, original_digest, identity, provenance = canonical_translation_source(context, original_id)
        if result.get("input_canonical_lrc_sha256") != original_digest:
            raise ActionFailure("masked_lyrics_source_binding_mismatch")
        text, value = _check_text(result.get("resolved_canonical_lrc"), result.get("resolved_canonical_lrc_sha256"))
        return text, value, identity, {**provenance, "mask_resolution_operation_id": operation.id}
    text, value = _check_text(result.get("canonical_lrc"), result.get("canonical_lrc_sha256"))
    provider = result.get("provider") or operation.input.get("provider")
    provider_id = result.get("provider_id") or operation.input.get("provider_id")
    if provider not in {"lrclib", "netease", "qq"} or not provider_id:
        raise ActionFailure("translation_lyrics_provenance_missing")
    return text, value, _identity(result.get("identity")), {"kind": "catalogue", "provider": provider,
                                                              "provider_id": provider_id, "source_operation_id": operation.id}


def translated_resource(context: ActionContext, operation_id: str, *, track: dict) -> tuple[str, dict]:
    operation = succeeded_source(context, operation_id, {"lyrics.translate"})
    result = operation.result
    # Reassemble rather than trusting an arbitrary retained text or historical
    # operation with the old lyrics.translate name.
    canonical, value = _check_text(result.get("canonical_lrc"), result.get("canonical_lrc_sha256"))
    identity = _identity(result.get("identity"))
    if not identity_compatible(_identity(track), identity):
        raise ActionFailure("lyrics_identity_unconfirmed")
    source_id = operation.input.get("source_operation_id")
    if not source_id or result.get("source_operation_id") != source_id or not result.get("preferences_sha256") or not result.get("model"):
        raise ActionFailure("translation_source_binding_invalid")
    source_text, source_digest, source_identity, provenance = canonical_translation_source(context, source_id)
    if source_text != canonical or source_digest != value or source_identity != identity or provenance != result.get("provenance"):
        raise ActionFailure("translation_source_binding_changed")
    lines = result.get("translated_lines")
    if not isinstance(lines, list):
        raise ActionFailure("translation_resource_invalid")
    try:
        text = assemble_bilingual_lrc(canonical, lines)
    except ValueError as exc:
        raise ActionFailure(str(exc)) from exc
    if len(text) > 500_000 or text != result.get("bilingual_lrc") or digest(text) != result.get("bilingual_lrc_sha256"):
        raise ActionFailure("resource_digest_mismatch")
    return text, {"type": "lyrics_translation", "operation_id": operation.id, "source_operation_id": source_id,
                  "sha256": digest(text), "canonical_sha256": value, "preferences_sha256": result["preferences_sha256"],
                  "model": result["model"], "format": "lrc"}
