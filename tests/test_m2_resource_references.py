from __future__ import annotations

import base64
import hashlib
import json
import shutil
import subprocess
import time

import pytest
from fastapi.testclient import TestClient
from mutagen.flac import FLAC, Picture

from conftest import HEADERS, TOKEN, approve, submit, wait_for_operation
from musicops.actions import _canonical_json
from musicops.api import create_app
from musicops.library import LibraryInspector
from musicops.navidrome import NavidromeClient
from musicops.store import MusicOpsStore


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def completed(client, action, body, request_id):
    response = submit(client, action, body, request_id)
    assert response.status_code == 202, response.text
    return wait_for_operation(client, response.json()["operation"]["operation_id"])


@pytest.fixture
def files(tmp_path):
    music = tmp_path / "music"
    music.mkdir()
    source, target = music / "Track - Band.flac", music / "Target.flac"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "sine=frequency=1000:duration=0.1", str(source)], check=True,
    )
    shutil.copyfile(source, target)
    audio = FLAC(source)
    audio.update({"title": "Track", "artist": ["Band", "Guest"], "album": "Record", "tracknumber": "01",
                  "discnumber": "01", "lyrics": "  [00:01.00]example\\n"})
    audio.save()
    audio = FLAC(target)
    audio.update({"title": "Target", "artist": "Target Artist", "album": "Local Album", "custom": "preserved"})
    audio.save()
    return music, source, target


def test_cover_strict_review_snapshot_and_replay(tmp_path, files):
    music, source, target = files
    png = subprocess.check_output([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=blue:s=16x16", "-frames:v", "1", "-threads", "1", "-c:v", "png", "-f", "image2pipe", "-",
    ])
    audio = FLAC(source)
    picture = Picture()
    picture.mime = "image/png"
    picture.data = png
    audio.add_picture(picture)
    audio.save()
    body = {"items": [{"file_path": target.name, "cover_source": {"type": "library_file", "file_path": source.name}}]}
    app = create_app(tmp_path / "data", TOKEN, library_inspector=LibraryInspector(music), mutation_mode="strict")
    with TestClient(app) as client:
        assert client.post("/operations", json={"action": "library.update_cover", "input": body,
                                               "request_id": "cover-unauthorized"}).status_code == 401
        approval = submit(client, "library.update_cover", body, "cover-approved").json()["approval"]
        review = client.get(approval["review_path"], headers=HEADERS)
        assert review.status_code == 200
        encoded = base64.b64encode(png).decode()
        assert encoded in review.text
        preview = client.get(f"/approvals/{approval['approval_id']}?full=true", headers=HEADERS)
        assert encoded not in preview.text
        final = approve(client, approval["approval_id"], "cover-accepted")
        assert final["status"] == "succeeded", final
        assert FLAC(target).pictures[0].data == png
        assert final["result"]["results"][0]["resource_source"]["sha256"] == digest(png)
        source.unlink()
        replay = submit(client, "library.update_cover", body, "cover-approved")
        assert replay.json()["approval"]["approval_id"] == approval["approval_id"]
        assert client.get(approval["review_path"], headers=HEADERS).status_code == 409
        assert submit(client, "library.update_cover", body, "cover-new-intent").json()["error"]["code"] == "resource_file_missing"
        source.write_bytes(b"fLaC" + bytes(15))
        invalid = submit(client, "library.update_cover", body, "cover-corrupt-flac")
        assert invalid.status_code == 422
        assert invalid.json()["error"]["code"] == "resource_file_unreadable"


def test_lyrics_variants_and_changed_source(tmp_path, files):
    music, source, target = files
    library = LibraryInspector(music)
    app = create_app(tmp_path / "data", TOKEN, library_inspector=library, mutation_mode="strict")
    body = {"items": [{"file_path": target.name, "lyrics_source": {"type": "library_file", "file_path": source.name}}]}
    with TestClient(app) as client:
        approval = submit(client, "library.update_lyrics", body, "lyric-reference-1").json()["approval"]
        review = client.get(approval["review_path"], headers=HEADERS)
        assert review.status_code == 200 and "example" in review.text
        op = approve(client, approval["approval_id"], "lyric-approve-1")
        assert op["status"] == "succeeded", op
        assert FLAC(target)["lyrics"] == FLAC(source)["lyrics"]
        assert op["result"]["results"][0]["resource_source"]["format"] == "lrc"
        approval = submit(client, "library.update_lyrics", body, "lyric-reference-2").json()["approval"]
        audio = FLAC(source)
        audio["lyrics"] = ["one", "two"]
        audio.save()
        assert submit(client, "library.update_lyrics", body, "lyric-ambiguous").json()["detail"] == "resource_lyrics_ambiguous"
        changes = approve(client, approval["approval_id"], "lyric-approve-2")
        assert changes["result"]["results"][0]["error"] == "resource_lyrics_ambiguous"
        body["items"][0]["lyrics_source"]["expected_sha256"] = digest(b"two")
        approval = submit(client, "library.update_lyrics", body, "lyric-reference-3").json()["approval"]
        assert approve(client, approval["approval_id"], "lyric-approve-3")["status"] == "succeeded"
        assert FLAC(target)["lyrics"] == ["two"]
        assert FLAC(target)["custom"] == ["preserved"]
        for path, error in (("../outside.flac", "resource_path_invalid"), (target.name, "resource_source_is_target")):
            body["items"][0]["lyrics_source"]["file_path"] = path
            assert submit(client, "library.update_lyrics", body, "lyric-" + error).json()["detail"] == error


class LyricsFixture:
    def fetch(self, **_kwargs):
        text = "[00:00.01]Provider example"
        return {"ok": True, "canonical_lrc": text, "canonical_lrc_sha256": digest(text.encode())}


class MetadataFixture:
    def configured(self):
        return True

    def fetch(self, **_kwargs):
        manifest = {"album": "Record", "album_artist": "Band", "tracks": [
            {"provider_track_id": "track", "title": "Track", "album": "Record", "artist": "Source Artist",
             "track_number": 1},
        ]}
        return {"ok": True, "manifest": manifest, "manifest_sha256": digest(_canonical_json(manifest).encode())}


def test_operation_sources_and_subset(tmp_path, monkeypatch, files):
    music, source, target = files
    library = LibraryInspector(music)
    nav = NavidromeClient()
    current = {"id": "song-1", "title": "Track", "artist": "Band • Guest", "album": "Record", "track": 1,
               "discNumber": 1, "albumId": "album-1", "suffix": "flac", "size": source.stat().st_size,
               "path": "Band/Record/01-01 - Track.flac"}
    old = {**current, "id": "old-id"}
    monkeypatch.setattr(nav, "configured", lambda: True)
    monkeypatch.setattr(nav, "search_songs", lambda *_args, **_kw: [current, old])
    monkeypatch.setattr(nav, "song_by_id", lambda id: {"ok": True, "song": current if id == "song-1" else None})
    monkeypatch.setattr(nav, "album_identity_by_id", lambda id: {"status": "observed", "album_id": id})
    monkeypatch.setattr(nav, "scan_in_progress", lambda: False)
    monkeypatch.setattr(nav, "start_scan", lambda: {"ok": True})
    app = create_app(tmp_path / "data", TOKEN, library_inspector=library, navidrome_client=nav,
                     lyrics_provider=LyricsFixture(), metadata_provider=MetadataFixture(), mutation_mode="personal_auto")
    with TestClient(app) as client:
        lyrics = completed(client, "lyrics.fetch", {"provider": "netease", "provider_id": "track"}, "lyrics-source")
        covers = {"type": "lyrics_fetch", "operation_id": lyrics["operation_id"], "variant": "canonical"}
        body = {"items": [{"file_path": target.name, "lyrics_source": covers}]}
        copied = completed(client, "library.update_lyrics", body, "lyrics-copy")
        assert copied["status"] == "succeeded", copied
        assert copied["result"]["results"][0]["resource_source"]["variant"] == "canonical"
        assert client.get(f"/operations/{lyrics['operation_id']}?full=true").status_code == 401
        assert submit(client, "library.update_lyrics", body, "lyrics-copy").json()["operation"]["operation_id"] == copied["operation_id"]
        covers["variant"] = "translated"
        assert submit(client, "library.update_lyrics", body, "lyrics-translated").json()["detail"] == "resource_field_missing"
        meta = completed(client, "metadata.fetch", {"provider": "netease", "provider_release_id": "record"}, "metadata-source")
        patch = {"patches": [{"file_path": target.name, "metadata_source": {
            "operation_id": meta["operation_id"], "provider_track_id": "track", "fields": ["title", "album"],
        }}]}
        updated = completed(client, "library.update_metadata", patch, "metadata-copy")
        assert updated["status"] == "succeeded", updated
        assert FLAC(target)["title"] == ["Track"]
        assert FLAC(target)["artist"] == ["Target Artist"]
        assert submit(client, "library.update_lyrics", {"items": [{"file_path": target.name, "lyrics_source": {
            **covers, "operation_id": meta["operation_id"],
        }}]}, "lyrics-wrong-type").json()["detail"] == "resource_operation_type_mismatch"

        search = completed(client, "navidrome.search", {"query": "Track", "limit": 2}, "search-index")
        diagnosis = {"album": "Record", "artist": "Band", "candidate_source": {"operation_id": search["operation_id"]},
                     "metadata_operation_id": meta["operation_id"]}
        op = completed(client, "library.album_diagnose", diagnosis, "diagnose-index")
        assert op["status"] == "succeeded", op
        result = op["result"]
        collection = result["candidate_collection"]
        assert result["local_track_count"] == 1
        assert result["canonical_track_count"] == 1
        assert collection["metadata_read_count"] == 1
        assert collection["limit_reached"]
        assert collection["unresolved_members"] == [{"member": "old-id", "status": "index_id_missing"}]
        diagnosis["candidate_source"]["exclude_members"] = ["song-1", "old-id"]
        result = completed(client, "library.album_diagnose", diagnosis, "diagnose-empty")["result"]
        assert result["scanned_count"] == 0
        assert result["partial"] is True
        for member in ("song-1", "old-id"):
            assert member not in json.dumps(result["candidate_collection"]["verified_members"])


@pytest.mark.parametrize("suffix", ["mp3", "flac"])
def test_default_lyrics_projection_resource_write_and_readback_with_real_audio(tmp_path, suffix):
    music = tmp_path / "music"
    music.mkdir()
    target = music / f"Temporary.{suffix}"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
         "sine=frequency=440:duration=0.2", str(target)], check=True,
    )
    if suffix == "flac":
        audio = FLAC(target)
        audio.update({"title": "Temporary", "artist": ["Fixture Artist"], "album": "Fixture Album"})
        audio.save()
    else:
        from mutagen.id3 import ID3, TIT2, TPE1, TALB

        tags = ID3(target)
        tags.add(TIT2(encoding=3, text="Temporary"))
        tags.add(TPE1(encoding=3, text="Fixture Artist"))
        tags.add(TALB(encoding=3, text="Fixture Album"))
        tags.save(target)

    canonical = "\n".join("[00:01.00]Original fixture lyric" for _ in range(40))
    translated = "\n".join("[00:01.00]Translated fixture lyric" for _ in range(40))

    class Provider:
        def fetch(self, **kwargs):
            return {
                "ok": True,
                "canonical_lrc": canonical,
                "canonical_lrc_sha256": digest(canonical.encode()),
                "translated_lrc": translated,
                "translated_lrc_sha256": digest(translated.encode()),
                **kwargs,
            }

    app = create_app(tmp_path / "data", TOKEN, library_inspector=LibraryInspector(music),
                     lyrics_provider=Provider(), mutation_mode="strict")
    with TestClient(app) as client:
        fetched = submit(client, "lyrics.fetch", {"provider": "lrclib", "provider_id": "licensed-fixture"},
                         f"real-audio-lyrics-fetch-{suffix}")
        fetch_operation = wait_for_operation(client, fetched.json()["operation"]["operation_id"])
        fetch_id = fetch_operation["operation_id"]
        default_view = client.get(f"/operations/{fetch_id}", headers=HEADERS).json()["operation"]["result"]
        assert default_view["canonical_lrc"] == canonical
        assert default_view["translated_lrc"] == translated
        assert default_view["canonical_lrc_sha256"] == digest(canonical.encode())
        assert default_view["translated_lrc_sha256"] == digest(translated.encode())

        request = submit(client, "library.update_lyrics", {"items": [{
            "file_path": target.name,
            "lyrics_source": {"type": "lyrics_fetch", "operation_id": fetch_id, "variant": "translated"},
        }]}, f"real-audio-lyrics-update-{suffix}")
        approval = request.json()["approval"]
        assert translated in client.get(approval["review_path"], headers=HEADERS).text
        updated = approve(client, approval["approval_id"], f"real-audio-lyrics-approve-{suffix}")
        assert updated["status"] == "succeeded", updated
        assert updated["result"]["results"][0]["resource_source"]["sha256"] == digest(translated.encode())

        read = completed(client, "library.read", {
            "file_path": target.name, "include": ["lyrics_text"],
        }, f"real-audio-lyrics-read-{suffix}")
        projected = client.get(f"/operations/{read['operation_id']}", headers=HEADERS).json()["operation"]["result"]
        assert projected["lyrics"]["text"] == translated
        assert any(choice["sha256"] == digest(translated.encode()) for choice in projected["lyrics"]["choices"])


@pytest.mark.parametrize(("state", "expected", "retryable"), [
    ("missing", "resource_operation_not_found", False),
    ("queued", "resource_operation_not_succeeded", True),
    ("failed", "resource_operation_not_succeeded", False),
    ("cancelled", "resource_operation_not_succeeded", False),
    ("expired", "resource_expired", False),
    ("scrubbed", "resource_expired", False),
])
def test_operation_source_lifecycle(tmp_path, files, state, expected, retryable):
    music, _, target = files
    data = tmp_path / "data"
    app = create_app(data, TOKEN, library_inspector=LibraryInspector(music), start_worker=False)
    store = app.state.store
    op, _ = store.create_operation(action="lyrics.fetch", input={}, request_id="seed-lyrics")
    if state == "cancelled":
        store.cancel(op.id)
    if state in {"failed", "expired", "scrubbed"}:
        claimed = store.claim_next_operation("fixture-worker", lease_seconds=10)
        assert claimed.id == op.id
        field = "Fixture lyrics"
        store.finish(op.id, worker_id="fixture-worker", status="failed" if state == "failed" else "succeeded",
                     result={"canonical_lrc": field, "canonical_lrc_sha256": digest(field.encode())})
    if state in {"expired", "scrubbed"}:
        with store._connect() as connection:
            connection.execute("UPDATE operations SET payload_expires_at = ? WHERE id = ?", (1, op.id))
    if state == "scrubbed":
        store.cleanup_expired(temporary_root=data / "temporary")
    with TestClient(app) as client:
        response = submit(client, "library.update_lyrics", {"items": [{"file_path": target.name,
            "lyrics_source": {"type": "lyrics_fetch", "operation_id": "op_missing" if state == "missing" else op.id,
                              "variant": "canonical"}}]}, "rejected-lyrics")
        assert response.status_code == 422, response.text
        assert response.json()["error"]["code"] == expected
        assert response.json()["error"]["retryable"] is retryable


@pytest.mark.parametrize(("text", "declared_digest", "expected"), [
    ("x" * 500_001, None, "resource_lyrics_too_large"),
    ("Fixture lyrics", "0" * 64, "resource_digest_mismatch"),
])
def test_lyrics_fetch_references_keep_size_and_digest_guards(tmp_path, files, text, declared_digest, expected):
    music, _, target = files
    app = create_app(tmp_path / "data", TOKEN, library_inspector=LibraryInspector(music), start_worker=False)
    store = app.state.store
    operation, _ = store.create_operation(action="lyrics.fetch", input={}, request_id="seed-guarded-lyrics")
    claimed = store.claim_next_operation("fixture-worker", lease_seconds=10)
    assert claimed is not None and claimed.id == operation.id
    result = {"canonical_lrc": text, "canonical_lrc_sha256": declared_digest or digest(text.encode())}
    store.finish(operation.id, worker_id="fixture-worker", status="succeeded", result=result)

    with TestClient(app) as client:
        response = submit(client, "library.update_lyrics", {"items": [{
            "file_path": target.name,
            "lyrics_source": {"type": "lyrics_fetch", "operation_id": operation.id, "variant": "canonical"},
        }]}, "rejected-guarded-lyrics")

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == expected
