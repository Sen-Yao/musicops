from __future__ import annotations

import base64
import hashlib
import subprocess
import time
from types import SimpleNamespace

import pytest

from musicops.actions import ActionFailure, OperationCoverSource, StagedImportPrepareInput
from musicops.library import LibraryInspector, _lyrics_tag_semantics
from musicops.normalized_import import _resolve_download_ref, prepare_staged_import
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
            "temporary_file": {"temporary_file_id": "temporary-audio"},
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
            "temporary_file": {"temporary_file_id": "temporary-audio"},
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


def test_download_reference_rejects_expired_operation():
    operation = SimpleNamespace(
        id="download-operation",
        action="download.fetch",
        status="succeeded",
        payload_expires_at=time.time() - 1,
        result={"temporary_file": {"temporary_file_id": "temporary-audio"}},
    )
    context = SimpleNamespace(store=SimpleNamespace(get_operation=lambda _operation_id: operation))
    model = StagedImportPrepareInput(
        download_ref=operation.id,
        lyrics_source={"type": "library_file", "file_path": "Original.mp3"},
        content_rating="unknown",
    )

    with pytest.raises(ActionFailure, match="resource_expired"):
        _resolve_download_ref(context, model)


def test_download_reference_rejects_temporary_file_from_another_operation():
    operation = SimpleNamespace(
        id="download-operation",
        action="download.fetch",
        status="succeeded",
        payload_expires_at=time.time() + 60,
        result={
            "temporary_file": {"temporary_file_id": "temporary-audio"},
            "metadata_operation_id": "metadata-operation",
            "manifest_sha256": "a" * 64,
            "provider_track_id": "provider-track",
        },
    )
    temporary = SimpleNamespace(id="temporary-audio", kind="downloaded_audio", source_operation_id="other-operation")
    context = SimpleNamespace(
        store=SimpleNamespace(
            get_operation=lambda _operation_id: operation,
            get_temporary_file=lambda _file_id: temporary,
        )
    )
    model = StagedImportPrepareInput(
        download_ref=operation.id,
        lyrics_source={"type": "library_file", "file_path": "Original.mp3"},
        content_rating="unknown",
    )

    with pytest.raises(ActionFailure, match="download_reference_binding_mismatch"):
        _resolve_download_ref(context, model)


def test_download_reference_rejects_expired_temporary_file(tmp_path):
    operation = SimpleNamespace(
        id="download-operation",
        action="download.fetch",
        status="succeeded",
        payload_expires_at=time.time() + 60,
        result={
            "temporary_file": {"temporary_file_id": "temporary-audio"},
            "metadata_operation_id": "metadata-operation",
            "manifest_sha256": "a" * 64,
            "provider_track_id": "provider-track",
        },
    )
    temporary = SimpleNamespace(
        id="temporary-audio",
        kind="downloaded_audio",
        source_operation_id=operation.id,
        deleted_at=None,
        expires_at=time.time() - 1,
    )
    context = SimpleNamespace(
        store=SimpleNamespace(
            get_operation=lambda _operation_id: operation,
            get_temporary_file=lambda _file_id: temporary,
        ),
        temporary_dir=tmp_path,
    )
    model = StagedImportPrepareInput(
        download_ref=operation.id,
        lyrics_source={"type": "library_file", "file_path": "Original.mp3"},
        content_rating="unknown",
    )

    with pytest.raises(ActionFailure, match="temporary_file_unavailable"):
        prepare_staged_import(context, SimpleNamespace(), model)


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


@pytest.mark.parametrize(("media_type", "codec"), [("image/png", "png"), ("image/jpeg", "mjpeg")])
def test_metadata_cover_reference_accepts_valid_png_and_jpeg(tmp_path, media_type, codec):
    data = subprocess.check_output(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=c=blue:s=16x16",
            "-frames:v", "1", "-threads", "1", "-c:v", codec, "-f", "image2pipe", "-",
        ]
    )
    operation = SimpleNamespace(
        id="metadata-operation",
        action="metadata.fetch",
        status="succeeded",
        payload_expires_at=time.time() + 60,
        result={
            "cover": {
                "status": "available",
                "cover_base64": base64.b64encode(data).decode("ascii"),
                "media_type": media_type,
                "sha256": hashlib.sha256(data).hexdigest(),
            }
        },
    )
    source = OperationCoverSource(type="metadata_fetch", operation_id=operation.id)
    context = SimpleNamespace(store=SimpleNamespace(get_operation=lambda _operation_id: operation))

    payload, actual_media_type, evidence = cover_resource(context, source, validate_image=True)

    assert payload == data
    assert actual_media_type == media_type
    assert evidence["sha256"] == hashlib.sha256(data).hexdigest()


@pytest.mark.parametrize(
    ("suffix", "encoder", "expected_losses"),
    [(".mp3", "libmp3lame", []), (".flac", "flac", ["language", "description"])],
)
def test_staged_lyrics_preserve_uslt_semantics_or_report_format_loss(tmp_path, suffix, encoder, expected_losses):
    source = tmp_path / f"source{suffix}"
    output = tmp_path / "staged" / f"result{suffix}"
    subprocess.run(
        [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "sine=duration=0.2",
            "-c:a", encoder, str(source),
        ],
        check=True,
    )
    lyrics = "[00:00.10]第一句\n[00:01.00]第二句"
    result = LibraryInspector(tmp_path).prepare_staged_import(
        source_path=source,
        output_path=output,
        expected_source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        metadata={"title": "Example Song", "artist": "Example Artist"},
        lyrics=lyrics,
        lyrics_semantics={"language": "zho", "description": "Translated", "lyrics_type": "USLT"},
    )

    assert result["ok"] is True, result
    assert result["lyrics"]["sha256"] == hashlib.sha256(lyrics.encode("utf-8")).hexdigest()
    semantics = result["lyrics"]["semantics"]
    assert [row["attribute"] for row in semantics["losses"]] == expected_losses
    if suffix == ".mp3":
        assert semantics["preserved"] == {"language": "zho", "description": "Translated", "lyrics_type": "USLT"}
    else:
        assert all(row["format"] == suffix for row in semantics["losses"])
