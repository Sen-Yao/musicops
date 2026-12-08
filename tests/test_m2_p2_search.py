import os
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from conftest import HEADERS, TOKEN, submit, wait_for_operation
from musicops.api import create_app
from musicops.library import LibraryInspector
from musicops.navidrome import NavidromeClient, NavidromeConfig


TITLE = "\u8fd9\u6837\u5f88\u597d (Isha's Song)"
ARTIST = "\u9648\u5955\u8fc5"
NAME = f"{TITLE}.flac"
NS = "http://subsonic.org/restapi"


@pytest.fixture
def service(tmp_path, monkeypatch):
    root = tmp_path / "music"
    root.mkdir()
    (root / NAME).write_bytes(b"fixture")
    (root / "nonmatching filename.flac").write_bytes(b"other")
    reads = []
    index_calls = []
    library = LibraryInspector(root)
    tags = {"title": TITLE, "artist": ARTIST, "album": "Fixture Release", "track_number": 1}
    song = {
        "id": "indexed", "title": TITLE, "artist": ARTIST, "album": "Fixture Release",
        "track": "1", "path": f"/index-music/{NAME}", "size": "7", "suffix": "flac",
        "bitRate": "128", "samplingRate": "44100", "bitDepth": "16", "albumId": "release",
    }

    def read(path, **_):
        try:
            target = library._resolve(path)
        except ValueError:
            return {"ok": False, "error_type": "invalid_path"}
        reads.append(path)
        if not target.exists():
            return {"ok": True, "exists": False}
        return {
            "ok": True, "exists": True, "metadata": dict(tags), "resolved_path": str(root / path),
            "audio": {"evidence_source": "live_file", "sample_rate_hz": 48000, "bit_depth": 24,
                      "bitrate_bps": 900000},
        }

    def request(endpoint, params, **_):
        index_calls.append((endpoint, params.copy()))
        doc = ET.Element("subsonic-response", {"xmlns": NS, "status": "ok"})
        if endpoint == "getSong.view":
            if params["id"] == song["id"]:
                ET.SubElement(doc, "song", song)
            else:
                doc.set("status", "failed")
                ET.SubElement(doc, "error", {"code": "70"})
        elif endpoint == "getAlbum.view":
            node = ET.SubElement(doc, "album", {"id": params["id"]})
            ET.SubElement(node, "song", song)
        else:
            node = ET.SubElement(doc, "searchResult3")
            if params["query"] in ("", TITLE):
                ET.SubElement(node, "song", song)
                ET.SubElement(node, "song", {**song, "id": "near", "title": TITLE + " (Live)"})
        return ET.tostring(doc)

    monkeypatch.setattr(library, "evidence_for_file", read)
    navidrome = NavidromeClient(NavidromeConfig(password="fixture", reported_music_root="/index-music"))
    monkeypatch.setattr(navidrome, "_request_text", request)
    app = create_app(tmp_path / "state", TOKEN, library_inspector=library, navidrome_client=navidrome)
    with TestClient(app) as client:
        yield client, root, song, tags, reads, index_calls, navidrome


def call(client, action, body, request_id):
    response = submit(client, action, body, "m23p2-" + request_id)
    assert response.status_code == 202, response.text
    return wait_for_operation(client, response.json()["operation"]["operation_id"])


def test_index_find_and_single_read_with_stale_audio(service):
    client, _, _, _, reads, calls, _ = service
    index = call(client, "navidrome.search", {"title": TITLE, "artist": ARTIST}, "discover")
    assert [row["id"] for row in index["result"]["results"]] == ["indexed"]
    assert index["result"]["index_coverage"] == "search3_candidates"
    assert not reads
    assert calls[0][0] == "search3.view"
    view = client.get(f"/operations/{index['operation_id']}?view=tracks", headers=HEADERS)
    assert view.json()["operation"]["result"]["results"][0]["reported_path_kind"] == "absolute"

    read = call(client, "library.read", {
        "source": {"operation_id": index["operation_id"], "member": "indexed"}, "include": ["audio"],
    }, "verified")["result"]
    assert read["location_method"] == "reported_real_path"
    assert read["match_status"] == "found"
    assert read["file_path"] == NAME
    assert read["index_requests"] == read["metadata_read_count"] == 1
    assert read["directory_count"] == 0
    assert read["audio"]["sample_rate_hz"] == 48000
    assert read["index_record"]["samplingRate"] == 44100
    assert len(read["index_audio_comparison"]["differences"]) == 3
    assert reads == [NAME]
    assert [endpoint for endpoint, _ in calls] == ["search3.view", "getSong.view"]


def test_album_and_direct_path_and_request_compatibility(service):
    client, _, _, _, reads, calls, _ = service
    direct = call(client, "library.read", {"file_path": NAME}, "direct")
    assert direct["result"]["match_status"] == "found"
    assert direct["result"]["metadata_read_count"] == 1
    assert "_file_version" not in direct["result"]
    assert reads == [NAME] and not calls
    absent = call(client, "library.read", {"file_path": "missing.flac"}, "absent")["result"]
    assert absent["match_status"] == "not_found" and absent["exists"] is False
    assert submit(client, "library.read", {}, "bad-empty").status_code == 422
    assert submit(client, "library.read", {"file_path": NAME, "index_song_id": "indexed"}, "bad-many").status_code == 422
    assert submit(client, "library.read", {"file_path": NAME}, "m23p2-direct").status_code in (200, 202)
    indexed_album = call(client, "navidrome.search", {"album_id": "release"}, "album")["result"]
    assert indexed_album["scope"] == "indexed_album" and indexed_album["index_requests"] == 1
    assert calls[-1] == ("getAlbum.view", {"id": "release"})


def test_virtual_resolution_moved_ambiguous_stale_and_unmapped(service):
    client, root, song, tags, reads, calls, _ = service
    song["path"] = f"virtual/{NAME}"
    result = call(client, "library.read", {"index_song_id": "indexed"}, "virtual")["result"]
    assert result["location_method"] == "bounded_filename_size_and_tags"
    assert result["directory_count"] == result["metadata_read_count"] == 1

    (root / "virtual").mkdir()
    (root / "virtual" / NAME).write_bytes(b"fixture")
    result = call(client, "library.read", {"index_song_id": "indexed"}, "ambiguous")["result"]
    assert result["location_status"] == "ambiguous_local_files"
    assert result["match_status"] == "inconclusive"

    (root / "virtual" / NAME).unlink()
    tags["artist"] = "different"
    result = call(client, "library.read", {"index_song_id": "indexed"}, "changed")["result"]
    assert result["match_status"] == "inconclusive"
    (root / NAME).unlink()
    result = call(client, "library.read", {"index_song_id": "indexed"}, "deleted")["result"]
    assert result["match_status"] == "inconclusive" and result["metadata_read_count"] == 0

    for key, path, expected in (
        ("outside", f"/index-music-other/{NAME}", "index_root_unmapped"),
        ("escape", "/index-music/../over.flac", "invalid_index_path"),
        ("drive", "C:/index-music/over.flac", "invalid_index_path"),
    ):
        song["path"] = path
        result = call(client, "library.read", {"index_song_id": "indexed"}, key)["result"]
        assert result["location_status"] == expected
        assert result["metadata_read_count"] == result["directory_count"] == 0


def test_absolute_mapped_symlink_stays_beneath_library(service):
    client, root, _, _, _, _, _ = service
    (root / NAME).unlink()
    outside = root.parent / "outside.flac"
    outside.write_bytes(b"fixture")
    try:
        (root / NAME).symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")
    out = call(client, "library.read", {"index_song_id": "indexed"}, "escape-link")["result"]
    assert out["location_status"] == "invalid_path" and out["metadata_read_count"] == 0
    assert call(client, "library.read", {"file_path": NAME}, "direct-link")["status"] == "failed"


def test_locate_and_complete_legacy_and_missing_index(service):
    client, _, _, _, reads, calls, _ = service
    identity = {"title": TITLE, "artist": ARTIST}
    miss = call(client, "navidrome.search", {"title": "unindexed"}, "miss")["result"]
    assert miss["match_status"] == "not_found_in_index" and not reads
    located = call(client, "library.search", {**identity, "scope": "locate"}, "locate")
    assert located["result"]["metadata_read_count"] == 1
    assert located["result"]["partial"] and located["result"]["scope"] == "verified_filename_candidates"
    rebound = call(client, "library.read", {
        "source": {"operation_id": located["operation_id"], "member": NAME},
    }, "located-file")["result"]
    assert rebound["match_status"] == "found" and rebound["index_requests"] == 0
    for n, selector in enumerate(({}, {"scope": "complete"})):
        result = call(client, "library.search", {**identity, **selector}, f"full-{n}")["result"]
        assert result["metadata_read_count"] == 2 and result["search_exhaustive"]
    result = call(client, "library.search", {
        "title": "missing", "artist": ARTIST, "scope": "complete", "max_scanned": 1,
    }, "budget")["result"]
    assert result["match_status"] == "inconclusive" and not result["search_exhaustive"]
    result = call(client, "library.search", {
        "title": "missing", "artist": ARTIST, "scope": "complete",
    }, "complete-miss")["result"]
    assert result["match_status"] == "not_found" and result["search_exhaustive"]
    assert len(calls) == 1


def test_succeeded_reference_revalidates_and_index_failure_is_structured(service, monkeypatch):
    client, _, song, _, _, _, navidrome = service
    index = call(client, "navidrome.search", {"title": TITLE}, "discover")
    source = {"operation_id": index["operation_id"], "member": "indexed"}
    song["size"] = "100"
    result = call(client, "library.read", {"source": source}, "index-stale")["result"]
    assert result["location_status"] == "index_identity_changed" and result["metadata_read_count"] == 0

    def offline(*args, **kwargs):
        raise OSError("private endpoint details")
    monkeypatch.setattr(navidrome, "_request_text", offline)
    result = call(client, "library.read", {"index_song_id": "indexed"}, "offline")
    assert result["error"]["code"] == "navidrome_lookup_failed"
    assert "private endpoint" not in repr(result["error"])


def test_explicit_scan_reports_walk_failure(service, monkeypatch):
    client, _, _, _, _, _, _ = service
    real_walk = os.walk
    def interrupted_walk(path, *, onerror, followlinks):
        yield from real_walk(path, onerror=onerror, followlinks=followlinks)
        onerror(PermissionError())
    monkeypatch.setattr("musicops.library.os.walk", interrupted_walk)
    result = call(client, "library.search", {"scope": "complete", "query": "no match"}, "walk-error")["result"]
    assert result["partial"] and not result["search_exhaustive"]
    assert result["match_status"] == "inconclusive"


def test_retained_local_member_rejects_same_size_new_version(service):
    client, root, _, _, _, _, _ = service
    located = call(client, "library.search", {"title": TITLE, "artist": ARTIST, "scope": "locate"}, "locate")
    path = root / NAME
    stamp = path.stat()
    path.write_bytes(b"updated")
    os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 1_000_000_000))
    result = call(client, "library.read", {
        "source": {"operation_id": located["operation_id"], "member": NAME},
    }, "changed-member")["result"]
    assert result["match_status"] == "inconclusive"
    assert result["location_status"] == "search_member_file_changed"


def test_mapped_index_path_reuses_verify_comparison(service, monkeypatch):
    client, _, song, _, _, _, navidrome = service

    def search(query, limit):
        return {"ok": True, "results": [{"path": song["path"], "title": TITLE}]}

    monkeypatch.setattr(navidrome, "db_search_evidence", search)
    result = call(client, "navidrome.verify", {"file_path": NAME, "query": TITLE}, "verify-mapped")
    assert result["result"]["verified"]
    song["path"] = f"/index-music-other/{NAME}"
    result = call(client, "navidrome.verify", {"file_path": NAME, "query": TITLE}, "verify-unmapped")
    assert result["error"]["code"] == "navidrome_expectation_not_met"
