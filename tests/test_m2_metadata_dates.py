import shutil
import subprocess

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import FLAC, Picture
from mutagen.id3 import ID3, TIT2

from conftest import HEADERS, TOKEN, approve, submit, wait_for_operation
from musicops import library
from musicops.api import create_app
from musicops.navidrome import NavidromeClient


def audio_file(path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg is required for real audio tag fixtures")
    subprocess.run(
        [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=600:duration=0.25", str(path)],
        check=True,
    )
    return path


def pcm(path):
    return subprocess.check_output(
        ["ffmpeg", "-v", "error", "-i", str(path), "-c:a", "pcm_s16le", "-f", "s16le", "-"],
    )


def operation(client, action, data, request_id):
    response = submit(client, action, data, request_id)
    assert response.status_code == 202, response.text
    return wait_for_operation(client, response.json()["operation"]["operation_id"])


def test_real_file_and_index_date_action_chain(tmp_path, monkeypatch):
    music = tmp_path / "music"
    music.mkdir()
    path = audio_file(music / "target.flac")
    audio = FLAC(path)
    initial = {"album":"Release", "date":"2006", "title":"Target", "artist":"Artist; Guest",
               "albumartist":"Artist", "tracknumber":"1", "discnumber":"1",
               "lyrics":"[00:00.01]fixture", "originaldate":"1999", "custom":"untouched"}
    for key, value in initial.items():
        audio[key] = value
    picture = Picture()
    picture.mime = "image/png"
    picture.data = b"fixture cover bytes"
    audio.add_picture(picture)
    audio.save()
    original_pcm = pcm(path)
    shutil.copyfile(path, music / "peer.flac")

    nav = NavidromeClient()
    monkeypatch.setattr(nav, "configured", lambda: True)
    state = {"release": "", "album_id": "separate", "scanning": "false"}

    def request(endpoint, params=None):
        if endpoint in {"getSong.view", "search3.view"}:
            peer = (params or {}).get("id") == "peer"
            album_id = "original" if peer else state["album_id"]
            song = "peer" if peer else "target"
            detail = (f'<song id="{song}" albumId="{album_id}" path="{song}.flac" title="Target" '
                      'album="Release" artist="Artist; Guest"><albumArtists id="artist" name="Artist"/></song>')
        elif endpoint == "getAlbum.view":
            album_id = params["id"]
            release = "2006" if album_id == "original" else state["release"]
            date = f'<releaseDate year="{release}"/>' if release else ""
            detail = f'<album id="{album_id}" name="Release" artist="Artist" year="2006">{date}</album>'
        else:
            detail = f'<scanStatus scanning="{state["scanning"]}"/>'
        return f'<subsonic-response xmlns="http://subsonic.org/restapi" status="ok">{detail}</subsonic-response>'

    monkeypatch.setattr(nav, "_request_text", request)
    app = create_app(tmp_path / "data", TOKEN, library_inspector=library.LibraryInspector(music), navidrome_client=nav)
    diagnosed = {"album": "Release", "candidate_paths": ["target.flac", "peer.flac"], "index_song_ids": ["target", "peer"]}
    verify = {"file_path": "target.flac", "query": "Target",
              "expected_album_group": {"album_id": "original", "release_date": "2006"}}
    with TestClient(app) as client:
        assert len(client.get("/actions", headers=HEADERS).json()["actions"]) == 26
        diagnosis = operation(client, "library.album_diagnose", diagnosed, "diagnose-dates")["result"]
        mapping = diagnosis["release_date_mapping"]
        assert diagnosis["index_group_evidence"]["group_field_differences"][0]["field"] == "release_date"
        assert diagnosis["local_tracks"][0]["date_tags"]["release_date"] == {
            "tag": "RELEASEDATE", "value": None, "writable": True,
        }
        patch = {"file_path": "target.flac", "fields": {"date": "2006-09-04", mapping["patch_field"]: "2006"}}
        response = submit(client, mapping["patch_action"], {"patches":[patch]}, "patch-dates")
        assert response.status_code == 202, response.text
        update = approve(client, response.json()["approval"]["approval_id"], "apply-dates")
        assert update["result"]["results"][0]["tag_verified"] is True
        read = operation(client, "library.read", {"file_path": "target.flac"}, "read-dates")["result"]
        assert read["metadata"]["date"] == "2006-09-04"
        assert read["metadata"]["release_date"] == "2006"
        assert read["metadata"]["original_date"] == "1999"
        assert read["date_tags"]["release_date"]["value"] == "2006"

        assert operation(client, "navidrome.verify", verify, "old-index")["error"]["code"] == "navidrome_album_group_mismatch"
        state.update(album_id="original", release="2006", scanning="true")
        assert operation(client, "navidrome.verify", verify, "scan-in-progress")["error"]["code"] == "navidrome_album_group_unconfirmed"
        state["scanning"] = "false"
        assert operation(client, "navidrome.verify", verify, "scan-completed")["result"]["verified"]
        assert submit(client, "navidrome.verify", {**verify, "expected_metadata":{"date":"2006"}}, "bad-index-date").status_code == 422
        for value in (None, 2006, "2006-9", "2006-02-29"):
            bad = {"file_path":"target.flac", "fields":{"release_date":value}}
            assert submit(client, "library.update_metadata", {"patches":[bad]}, f"bad-release-{value}").status_code == 422

    final = FLAC(path)
    assert final["date"] == ["2006-09-04"]
    assert final["releasedate"] == ["2006"]
    assert {key: final[key] for key in initial if key != "date"} == {
        key: [value] for key, value in initial.items() if key != "date"
    }
    assert final.pictures[0].data == picture.data
    assert pcm(path) == original_pcm


@pytest.mark.parametrize("version", [3, 4])
def test_mp3_release_date_preserves_original_id3_version(tmp_path, version):
    path = audio_file(tmp_path / "fixture.mp3")
    tags = ID3()
    tags.add(TIT2(encoding=3, text="Keep title"))
    tags.save(path, v2_version=version)
    inspector = library.LibraryInspector(tmp_path)
    original = path.read_bytes()
    patch = {"file_path":path.name, "fields":{"release_date":"2006-09"}}
    result = inspector.metadata_patch(patches=[patch])
    if version == 3:
        assert result["results"][0]["error_type"] == "unsupported_release_date_format"
        assert path.read_bytes() == original
        return
    assert result["tag_verified"]
    tags = ID3(path)
    assert tags.version[:2] == (2, 4)
    assert str(tags["TDRL"]) == "2006-09"
    assert str(tags["TIT2"]) == "Keep title"
    assert inspector.metadata_patch(patches=[{**patch, "fields":{"release_date":""}}])["tag_verified"]
    assert "TDRL" not in ID3(path)


def test_flac_removal_and_failed_staging_leave_original_intact(tmp_path, monkeypatch):
    path = audio_file(tmp_path / "fixture.flac")
    inspector = library.LibraryInspector(tmp_path)
    patch = {"file_path":path.name, "fields":{"date":"2006-09-04", "release_date":"2006-09-04"}}
    assert inspector.metadata_patch(patches=[patch])["tag_verified"]
    clear = {**patch, "fields":{"release_date":""}}
    assert inspector.metadata_patch(patches=[clear])["tag_verified"]
    assert "releasedate" not in FLAC(path)
    assert FLAC(path)["date"] == ["2006-09-04"]
    original = path.read_bytes()
    invalid = {**patch, "fields": {"original_date": "2006"}}
    assert inspector.metadata_patch(patches=[invalid])["results"][0]["error_type"] == "unsupported_fields"

    def corrupt_staging(copy, fields):
        copy.write_bytes(b"corrupted staging file")

    monkeypatch.setattr(library, "_write_metadata_fields", corrupt_staging)
    assert inspector.metadata_patch(patches=[patch])["ok"] is False
    assert path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [path]
