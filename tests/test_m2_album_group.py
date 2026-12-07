import pytest
from fastapi.testclient import TestClient

from conftest import TOKEN, FakeLibrary, submit, wait_for_operation
from musicops.api import create_app
from musicops.navidrome import NavidromeClient


def _client(monkeypatch, *, left_date="2006", right_date=None, right_group="new", right_mbid="", scanning="false", missing=False):
    client = NavidromeClient()
    monkeypatch.setattr(client, "configured", lambda: True)
    def request(endpoint, params=None):
        if endpoint == "getSong.view":
            song_id = params["id"]
            if missing and song_id == "right":
                return '<subsonic-response xmlns="http://subsonic.org/restapi" status="failed"><error code="70"/></subsonic-response>'
            group = "old" if song_id == "left" else right_group
            artist = "Artist" if song_id == "left" else "Artist; Guest"
            child = f'<song id="{song_id}" title="Song" album="Release" artist="{artist}" albumId="{group}" path="{song_id}.flac" size="10"><albumArtists id="artist-id" name="Artist"/></song>'
        elif endpoint == "getAlbum.view":
            group = params["id"]
            date = left_date if group == "old" else right_date
            mbid = "" if group == "old" else right_mbid
            label = f'<releaseDate year="{date}"/>' if date else ""
            child = f'<album id="{group}" name="Release" artist="Artist" artistId="artist-id" year="2006" musicBrainzId="{mbid}">{label}</album>'
        else:
            child = f'<scanStatus scanning="{scanning}"/>'
        return f'<subsonic-response xmlns="http://subsonic.org/restapi" status="ok">{child}</subsonic-response>'
    monkeypatch.setattr(client, "_request_text", request)
    return client


@pytest.mark.parametrize("params,split,field", [
    ({}, True, "release_date"),
    ({"right_group": "old"}, False, None),
    ({"right_date": "2007"}, True, "release_date"),
    ({"right_date": "2006", "right_mbid": "distinct-release"}, True, "musicbrainz_album_id"),
    ({"left_date": None, "right_date": None}, True, None),
])
def test_observed_group_fields_and_multiple_artists(monkeypatch, params, split, field):
    outcome = _client(monkeypatch, **params).selected_album_group_evidence(["left", "right"])
    assert outcome["split_observed"] is split
    assert outcome["same_group_observed"] is not split
    assert outcome["grouping_configuration_verified"] is False
    fields = [row["field"] for row in outcome["group_field_differences"]]
    if field:
        assert field in fields
    else:
        assert not fields
    assert outcome["songs"][1]["artist"] == "Artist; Guest"
    assert outcome["songs"][1]["albumArtist"] == "Artist"


@pytest.mark.parametrize("params,status", [
    ({"scanning": "true"}, "scan_in_progress"),
    ({"scanning": "unknown"}, "inconclusive"),
    ({"missing": True}, "inconclusive"),
])
def test_group_evidence_preserves_unknown_state(monkeypatch, params, status):
    outcome = _client(monkeypatch, **params).selected_album_group_evidence(["left", "right"])
    assert outcome["observation_status"] == status


def test_album_diagnose_returns_index_evidence_through_action(tmp_path, monkeypatch):
    navidrome = _client(monkeypatch)
    app = create_app(tmp_path, TOKEN, library_inspector=FakeLibrary(), navidrome_client=navidrome)
    with TestClient(app) as client:
        response = submit(client, "library.album_diagnose", {
            "album": "Release", "candidate_paths": ["Artist/Album/One.flac"], "index_song_ids": ["left", "right"],
        }, "album-index-evidence")
        assert response.status_code == 202
        result = wait_for_operation(client, response.json()["operation"]["operation_id"])
        evidence = result["result"]["index_group_evidence"]
        assert evidence["split_observed"]
        assert evidence["group_field_differences"] == [{
            "field": "release_date",
            "values": [{"album_id": "old", "value": "2006"}, {"album_id": "new", "value": None}],
            "evidence_source": "navidrome_getAlbum", "has_unreported_value": True,
        }]
        invalid = submit(client, "library.album_diagnose", {"album": "Release", "index_song_ids": ["left", "right"]}, "no-paths")
        assert invalid.status_code == 422
