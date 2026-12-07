from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import TOKEN, submit, wait_for_operation
from musicops.api import create_app
from musicops.library import LibraryInspector
from musicops.navidrome import NavidromeClient


def _fixture_library(tmp_path, monkeypatch):
    inspector = LibraryInspector(tmp_path)
    reads = []
    for filename in ("Song - Artist.flac", "Alternate/Song - Artist.flac", "Other.flac", "\u97f3\u4e50 & test.flac"):
        path = tmp_path / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"fixture")
    def evidence(path, **kwargs):
        reads.append(path)
        return {"ok": True, "exists": True, "metadata": {
            "title": "Song", "artist": "Artist", "album": "Album",
        }}
    monkeypatch.setattr(inspector, "evidence_for_file", evidence)
    return inspector, reads


def test_exact_path_failure_never_walks(tmp_path, monkeypatch):
    inspector, reads = _fixture_library(tmp_path, monkeypatch)
    def unexpected_walk(*args, **kwargs):
        pytest.fail("exact path must not traverse")
    monkeypatch.setattr("musicops.library.os.walk", unexpected_walk)
    for path in ("Artist/Album/Song - Artist.flac", "missing.flac"):
        row = inspector.search_files(path)
        assert row["match_status"] == "not_found"
        assert row["location_status"] == "exact_path_missing"
        assert row["scanned_count"] == row["metadata_read_count"] == 0
    for path in ("Song - Artist.flac", "\u97f3\u4e50 & test.flac"):
        row = inspector.search_files(path, search_mode="exact_path")
        assert row["location_status"] == "exact_path_exists"
        assert row["results"][0]["file_path"] == path
    for path in ("../outside.flac", "/outside.flac", "C:/outside.flac"):
        row = inspector.search_files(path, search_mode="exact_path")
        assert row["location_status"] == "invalid_path"
        assert row["metadata_read_count"] == 0
    assert len(reads) == 2


def test_text_and_filename_search_are_distinct(tmp_path, monkeypatch):
    inspector, reads = _fixture_library(tmp_path, monkeypatch)
    result = inspector.search_files("Song Artist", search_mode="filename")
    assert result["location_status"] == "filename_candidates"
    assert result["result_count"] == 2
    assert result["search_exhaustive"] is False
    assert len(reads) == 2
    miss = inspector.search_files("Missing", search_mode="filename")
    assert miss["match_status"] == "inconclusive"
    result = inspector.search_files("Song", search_mode="text")
    assert result["result_count"] == 4
    assert result["search_exhaustive"]


def test_index_identity_never_promotes_filename_candidates(tmp_path, monkeypatch):
    inspector, reads = _fixture_library(tmp_path, monkeypatch)
    song = {"path": "Song - Artist.flac", "title": "Song", "artist": "Artist", "album": "Album", "size": 7}
    lookup = lambda row: inspector.locate_index_song("song-id", row, limit=20, max_scanned=5000)
    assert lookup(song)["location_status"] == "verified_index_path"
    stale = lookup({**song, "size": 8})
    assert stale["location_status"] == "index_record_stale_or_unconfirmed"
    assert stale["results"] == []
    ambiguous = lookup({**song, "path": "Artist/Album/Song - Artist.flac"})
    assert ambiguous["location_status"] == "ambiguous_candidates"
    assert ambiguous["candidate_count"] == 2
    assert ambiguous["results"] == []
    assert lookup(None)["location_status"] == "index_record_missing"
    assert lookup({**song, "path": ""})["location_status"] == "index_path_unknown"


def test_index_lookup_through_registered_action(tmp_path, monkeypatch):
    root = tmp_path / "library"
    root.mkdir()
    inspector, _ = _fixture_library(root, monkeypatch)
    navidrome = NavidromeClient()
    xml = """<subsonic-response xmlns="http://subsonic.org/restapi" status="ok">
    <song id="song-id" path="Song - Artist.flac" title="Song" artist="Artist" album="Album" size="7"/>
    </subsonic-response>"""
    monkeypatch.setattr(navidrome, "_request_text", lambda endpoint, params: xml)
    app = create_app(tmp_path / "state", TOKEN, library_inspector=inspector, navidrome_client=navidrome)
    with TestClient(app) as client:
        response = submit(client, "library.search", {"index_song_id": "song-id"}, "index-location-001")
        assert response.status_code == 202, response.text
        result = wait_for_operation(client, response.json()["operation"]["operation_id"])
        assert result["result"]["location_status"] == "verified_index_path"
