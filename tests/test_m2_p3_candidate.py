from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from musicops.actions import ActionFailure, OperationCoverSource, StagedImportPrepareInput
from musicops.library import _lyrics_tag_semantics
from musicops.normalized_import import _resolve_download_ref
from musicops.resource_refs import cover_resource


def test_prepare_accepts_download_reference_without_repeating_binding_fields():
    model = StagedImportPrepareInput(
        download_ref="download-operation",
        lyrics_source={"type": "library_file", "file_path": "Original.mp3"},
        content_rating="unknown",
    )

    assert model.temporary_file_id == ""
    assert model.download_ref == "download-operation"


def test_download_reference_derives_and_binds_verified_source():
    manifest_sha256 = "a" * 64
    operation = SimpleNamespace(
        id="download-operation",
        action="download.fetch",
        status="succeeded",
        payload_expires_at=time.time() + 60,
        result={
            "temporary_file": {"id": "temporary-audio"},
            "metadata_operation_id": "metadata-operation",
            "manifest_sha256": manifest_sha256,
            "provider_track_id": "provider-track",
        },
    )
    temporary = SimpleNamespace(id="temporary-audio", kind="downloaded_audio", source_operation_id=operation.id)
    context = SimpleNamespace(
        store=SimpleNamespace(
            get_operation=lambda operation_id: operation if operation_id == operation.id else None,
            get_temporary_file=lambda file_id: temporary if file_id == temporary.id else None,
        )
    )
    model = StagedImportPrepareInput(
        download_ref=operation.id,
        lyrics_source={"type": "library_file", "file_path": "Original.mp3"},
        content_rating="unknown",
    )

    resolved = _resolve_download_ref(context, model)

    assert resolved.temporary_file_id == temporary.id
    assert resolved.metadata_operation_id == "metadata-operation"
    assert resolved.manifest_sha256 == manifest_sha256
    assert resolved.provider_track_id == "provider-track"


def test_download_reference_rejects_conflicting_explicit_binding():
    operation = SimpleNamespace(
        id="download-operation",
        action="download.fetch",
        status="succeeded",
        payload_expires_at=time.time() + 60,
        result={
            "temporary_file": {"id": "temporary-audio"},
            "metadata_operation_id": "metadata-operation",
            "manifest_sha256": "a" * 64,
            "provider_track_id": "provider-track",
        },
    )
    temporary = SimpleNamespace(id="temporary-audio", kind="downloaded_audio", source_operation_id=operation.id)
    context = SimpleNamespace(
        store=SimpleNamespace(
            get_operation=lambda operation_id: operation,
            get_temporary_file=lambda file_id: temporary,
        )
    )
    model = StagedImportPrepareInput(
        download_ref=operation.id,
        metadata_operation_id="different-metadata-operation",
        lyrics_source={"type": "library_file", "file_path": "Original.mp3"},
        content_rating="unknown",
    )

    with pytest.raises(ActionFailure) as failure:
        _resolve_download_ref(context, model)

    assert "download_reference_conflict" in str(failure.value)


def test_uslt_semantics_are_read_without_exposing_lyrics_text():
    frame = SimpleNamespace(lang="zho", desc="Translated")

    assert _lyrics_tag_semantics({"USLT:Translated:zho": frame}, "USLT:Translated:zho") == {
        "language": "zho",
        "description": "Translated",
        "lyrics_type": "USLT",
    }


def test_cover_diagnostics_identify_base64_stage():
    source = OperationCoverSource(type="metadata_fetch", operation_id="metadata-operation")
    operation = SimpleNamespace(
        id=source.operation_id,
        action="metadata.fetch",
        status="succeeded",
        payload_expires_at=time.time() + 60,
        result={"cover": {"status": "available", "cover_base64": "%%%", "media_type": "image/png", "sha256": ""}},
    )
    context = SimpleNamespace(store=SimpleNamespace(get_operation=lambda _operation_id: operation))

    with pytest.raises(ActionFailure) as failure:
        cover_resource(context, source)

    assert "resource_cover_invalid" in str(failure.value)
    assert failure.value.detail["failure_stage"] == "base64_decode"
