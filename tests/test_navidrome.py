from __future__ import annotations

import pytest

from musicops.navidrome import NavidromeClient, NavidromeConfig


TARGET = "_MusicOpsSmoke/2026-07-17/The Real Her - Drake - gateway-smoke.mp3"
EXPECTED_METADATA = {"title": "The Real Her", "album": "Take Care (Deluxe)"}


def _client_with_results(results):
    client = NavidromeClient()
    client.db_search_evidence = lambda query, limit: {
        "ok": True,
        "query": query,
        "limit": limit,
        "result_count": len(results),
        "results": results,
    }
    return client


def test_index_search_preserves_audio_properties_and_marks_paths(monkeypatch):
    xml = """<subsonic-response xmlns="http://subsonic.org/restapi" status="ok"><searchResult3>
      <song title="Hello" path="Adele/25/moved.mp3" duration="295" bitRate="320"
            samplingRate="44100" bitDepth="0" suffix="mp3" size="13468156"/>
      <song title="Example" bitDepth="24" bitRate="invalid"/>
    </searchResult3></subsonic-response>"""
    client = NavidromeClient()
    monkeypatch.setattr(client, "_request_text", lambda *_args: xml)
    evidence = client.db_search_evidence("Adele")
    assert evidence["evidence_source"] == "navidrome_index"
    assert evidence["path_kind"] == "index_record"
    hello, other = evidence["results"]
    fields = ("bitRate", "samplingRate", "bitDepth", "suffix", "size", "duration", "path")
    assert [hello[field] for field in fields] == [320, 44100, None, "mp3", 13468156, 295, "Adele/25/moved.mp3"]
    assert [other[field] for field in fields] == [None, None, 24, None, None, None, ""]


def test_path_evidence_rejects_metadata_match_at_a_different_path():
    client = _client_with_results([
        {"path": "Artist/Album/The Real Her.mp3", **EXPECTED_METADATA},
    ])

    evidence = client.path_evidence(TARGET, query="The Real Her", expected_metadata=EXPECTED_METADATA)

    assert evidence["matched"] is False
    assert evidence["path_matched"] is False
    assert evidence["metadata_matched"] is False
    assert evidence["matched_rows"] == []
    assert evidence["path_reason"] == "path_mismatch"


@pytest.mark.parametrize(("query", "expected", "selected"), [
    ("", EXPECTED_METADATA, "The Real Her"),
    ("explicit lookup", EXPECTED_METADATA, "explicit lookup"),
    ("", {}, TARGET),
])
def test_exact_path_recall_query_is_independent_of_index_path(query, expected, selected):
    client = _client_with_results([{"path": TARGET, **EXPECTED_METADATA}])

    evidence = client.path_evidence(TARGET, query=query, expected_metadata=expected)

    assert evidence["query"] == selected
    assert evidence["matched"] is True
    assert evidence["path_reason"] == "exact_path_match"


@pytest.mark.parametrize(("root", "results", "reason", "unmapped_count"), [
    ("/music", [], "no_candidates", 0),
    ("", [{"path": f"/music/{TARGET}", **EXPECTED_METADATA}], "index_root_unmapped", 1),
    ("/music", [{"path": f"/music/{TARGET}", **EXPECTED_METADATA}], "exact_path_match", 0),
])
def test_exact_path_reports_recall_and_mapping_evidence(root, results, reason, unmapped_count):
    client = _client_with_results(results)
    client.config = NavidromeConfig(reported_music_root=root)

    evidence = client.path_evidence(TARGET, expected_metadata=EXPECTED_METADATA)

    assert evidence["path_reason"] == reason
    assert evidence["unmapped_path_count"] == unmapped_count
    assert evidence["matched"] is (reason == "exact_path_match")


def test_path_evidence_requires_expected_metadata_on_the_exact_path():
    client = _client_with_results([
        {"path": TARGET, "title": "The Real Her", "album": "Wrong Album"},
    ])

    evidence = client.path_evidence(TARGET, query="The Real Her", expected_metadata=EXPECTED_METADATA)

    assert evidence["matched"] is False
    assert evidence["path_matched"] is True
    assert evidence["metadata_matched"] is False


def test_path_evidence_accepts_exact_path_and_metadata():
    row = {"path": TARGET, **EXPECTED_METADATA}
    client = _client_with_results([row])

    evidence = client.path_evidence(TARGET, query="The Real Her", expected_metadata=EXPECTED_METADATA)

    assert evidence["matched"] is True
    assert evidence["path_matched"] is True
    assert evidence["metadata_matched"] is True
    assert evidence["match_type"] == "path_and_metadata"
    assert evidence["matched_rows"] == [row]


def test_unique_metadata_accepts_one_logical_path_match():
    row = {
        "path": "MusicOps/Production Gateway Smoke/MusicOps Gateway Smoke 2026-07-17.mp3",
        "title": "MusicOps Gateway Smoke 2026-07-17",
        "artist": "MusicOps",
        "album": "Production Gateway Smoke",
    }
    client = _client_with_results([row])

    evidence = client.path_evidence(
        TARGET,
        expected_metadata={key: row[key] for key in ("title", "artist", "album")},
        match_strategy="unique_metadata",
    )

    assert evidence["matched"] is True
    assert evidence["path_matched"] is False
    assert evidence["metadata_candidate_count"] == 1
    assert evidence["metadata_ambiguous"] is False
    assert evidence["match_type"] == "unique_metadata"
    assert evidence["matched_rows"] == [row]


def test_unique_metadata_rejects_ambiguous_matches():
    rows = [
        {"path": "One.mp3", **EXPECTED_METADATA},
        {"path": "Two.mp3", **EXPECTED_METADATA},
    ]
    client = _client_with_results(rows)

    evidence = client.path_evidence(
        TARGET,
        query="The Real Her",
        expected_metadata=EXPECTED_METADATA,
        match_strategy="unique_metadata",
    )

    assert evidence["matched"] is False
    assert evidence["metadata_candidate_count"] == 2
    assert evidence["metadata_ambiguous"] is True
    assert evidence["matched_rows"] == []
