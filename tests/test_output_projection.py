from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from conftest import TOKEN, submit, wait_for_operation
from musicops.api import create_app
from musicops.library import LibraryInspector


def test_library_search_requests_only_metadata_and_audio(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()
    (root / "One.flac").write_bytes(b"fixture")
    inspector = LibraryInspector(root)
    requested = []

    def evidence(file_path, *, include=None, **_kwargs):
        requested.append(set(include or []))
        return {"metadata": {"title": "World", "artist": "Artist", "album": "Album"}, "duration": "03:00", "warnings": []}

    monkeypatch.setattr(inspector, "evidence_for_file", evidence)
    result = inspector.search_files("ＷＯＲＬＤ")
    assert result["result_count"] == 1
    assert requested == [{"metadata", "audio"}]


def test_any_search_uses_filename_candidate_and_prunes_internal_directories(tmp_path, monkeypatch):
    root = tmp_path / "music"
    (root / "Artist").mkdir(parents=True)
    (root / ".backup").mkdir(parents=True)
    for path in (root / "Artist" / "Song - Artist.flac", root / ".backup" / "Song - Artist.flac"):
        path.write_bytes(b"fixture")
    inspector = LibraryInspector(root)
    reads = []

    def evidence(file_path, *, include=None, **_kwargs):
        reads.append(file_path)
        return {
            "ok": True,
            "exists": True,
            "metadata": {"title": "Song", "artist": "Artist", "album": "Album"},
            "duration": "03:00",
            "warnings": [],
        }

    monkeypatch.setattr(inspector, "evidence_for_file", evidence)
    result = inspector.search_files("Song Artist", match_mode="any")
    hidden = inspector.search_files(".backup/Song - Artist.flac")

    assert result["match_status"] == "found"
    assert result["search_strategy"] == "filename_candidate"
    assert result["metadata_read_count"] == 1
    assert result["search_exhaustive"] is False
    assert result["excluded_directory_count"] == 1
    assert hidden["search_strategy"] == "exact_path"
    assert hidden["result_count"] == 1


def test_structured_search_validates_tags_and_preserves_search_completeness(tmp_path, monkeypatch):
    inspector = LibraryInspector(tmp_path)
    wrong = "00 - Last Christmas - Taylor Swift.mp3"
    found = "Last Christmas - Taylor Swift.mp3"
    alternate = "Unrelated filename.mp3"
    for file_path in (wrong, found, alternate):
        (tmp_path / file_path).touch()
    reads = []

    def evidence(file_path, **_kwargs):
        reads.append(file_path)
        return {"ok": True, "exists": True, "metadata": {
            "title": "Last Christmas", "artist": "Other Artist" if file_path == wrong else "Taylor Swift",
        }}

    monkeypatch.setattr(inspector, "evidence_for_file", evidence)
    selector = {"title": "Last Christmas", "artist": "Taylor Swift"}
    any_hit = inspector.search_files("", match_mode="any", **selector)
    assert [row["file_path"] for row in any_hit["results"]] == [found]
    assert any_hit["search_strategy"] == "filename_candidate"
    assert any_hit["search_exhaustive"] is False
    assert reads == [wrong, found]
    all_hits = inspector.search_files("", **selector)
    assert [row["file_path"] for row in all_hits["results"]] == [found, alternate]
    assert all_hits["search_exhaustive"] is True
    partial = inspector.search_files("", max_scanned=1, match_mode="any", **selector)
    assert partial["match_status"] == "inconclusive"
    assert partial["partial"] is True
    absent = inspector.search_files("", title="Missing", artist="Taylor Swift", match_mode="any")
    assert absent["match_status"] == "not_found"
    assert absent["search_exhaustive"] is True


def test_audio_only_returns_live_properties_from_one_parse(tmp_path, monkeypatch):
    for file_name in ("Hello.mp3", "Example.flac"):
        (tmp_path / file_name).touch()
    reads = []

    def parse(path):
        reads.append(Path(path).name)
        info = SimpleNamespace(length=295, bitrate=320000, sample_rate=44100, bitrate_mode="BitrateMode.CBR")
        if path.endswith(".flac"):
            info.bits_per_sample = 24
        return SimpleNamespace(info=info, tags={})

    monkeypatch.setattr("musicops.library.MutagenFile", parse)
    inspector = LibraryInspector(tmp_path)
    hello = inspector.evidence_for_file("Hello.mp3", include=["audio"])
    flac = inspector.evidence_for_file("Example.flac", include=["audio"])
    assert hello["audio"] == {
        "evidence_source": "live_file", "bitrate_bps": 320000, "sample_rate_hz": 44100,
        "bit_depth": None, "bitrate_mode": "cbr",
    }
    assert flac["audio"]["bit_depth"] == 24
    assert reads == ["Hello.mp3", "Example.flac"]
    missing = inspector.evidence_for_file("Adele/25/moved.mp3", include=["audio"])
    assert missing["exists"] is False
    assert "audio" not in missing
    assert reads == ["Hello.mp3", "Example.flac"]


def test_library_summary_omits_cover_data_and_lyrics_text(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()
    path = root / "One.mp3"
    path.write_bytes(b"fixture")

    class Tags(dict):
        def keys(self):
            return super().keys()

    class Info:
        length = 123

    class Audio:
        tags = Tags({"title": ["One"], "lyrics": ["[00:01]line"], "covr": [b"\x89PNG\r\n\x1a\ncontent"]})
        info = Info()

    monkeypatch.setattr("musicops.library.MutagenFile", lambda _path: Audio())
    inspector = LibraryInspector(root)
    summary = inspector.evidence_for_file("One.mp3")
    expanded = inspector.evidence_for_file("One.mp3", include={"metadata", "lyrics_text", "cover_data"})
    assert "text" not in summary["lyrics"]
    assert "data_uri" not in summary["cover"]
    assert summary["cover"]["sha256"]
    assert expanded["lyrics"]["text"] == "[00:01]line"
    assert expanded["cover"]["data_uri"].startswith("data:image/png;base64,")


def test_operation_default_output_summarizes_large_service_payload(tmp_path):
    lyrics = "[00:01.00]" + "x" * 2000

    class Provider:
        def fetch(self, **kwargs):
            return {"ok": True, "canonical_lrc": lyrics, "canonical_lrc_sha256": "a" * 64, **kwargs}

        def search(self, **kwargs):
            return {"ok": True, "candidates": [], **kwargs}

    app = create_app(tmp_path, TOKEN, lyrics_provider=Provider())
    with TestClient(app) as client:
        response = submit(client, "lyrics.fetch", {"provider": "lrclib", "provider_id": "1"}, "large-output-0001")
        operation_id = response.json()["operation"]["operation_id"]
        wait_for_operation(client, operation_id)
        summary = client.get(f"/operations/{operation_id}", headers={"Authorization": f"Bearer {TOKEN}"}).json()["operation"]
        full = client.get(f"/operations/{operation_id}?full=true", headers={"Authorization": f"Bearer {TOKEN}"}).json()["operation"]
        assert summary["result"]["canonical_lrc"]["omitted"] is True
        assert full["result"]["canonical_lrc"] == lyrics


def test_metadata_cover_bytes_require_full_operation_projection(tmp_path):
    cover_base64 = "a" * 2000

    class Provider:
        def configured(self):
            return True

        def fetch(self, **kwargs):
            manifest = {"provider": "musicbrainz", "provider_release_id": kwargs["provider_release_id"], "tracks": []}
            return {
                "ok": True,
                "manifest": manifest,
                "manifest_sha256": "b" * 64,
                "cover": {"status": "available", "cover_base64": cover_base64},
                **kwargs,
            }

        def search(self, **kwargs):
            return {"ok": True, "candidates": [], **kwargs}

    app = create_app(tmp_path, TOKEN, metadata_provider=Provider())
    with TestClient(app) as client:
        response = submit(
            client,
            "metadata.fetch",
            {"provider": "musicbrainz", "provider_release_id": "release-1"},
            "metadata-cover-projection-0001",
        )
        operation_id = response.json()["operation"]["operation_id"]
        wait_for_operation(client, operation_id)
        summary = client.get(f"/operations/{operation_id}", headers={"Authorization": f"Bearer {TOKEN}"}).json()["operation"]
        full = client.get(f"/operations/{operation_id}?full=true", headers={"Authorization": f"Bearer {TOKEN}"}).json()["operation"]

    assert summary["result"]["cover"]["cover_base64"]["omitted"] is True
    assert full["result"]["cover"]["cover_base64"] == cover_base64
