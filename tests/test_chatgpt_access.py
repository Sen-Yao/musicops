"""Scoped access regressions; temporary state and synthetic operations only."""
from __future__ import annotations

import hashlib
import json

from fastapi.testclient import TestClient
import pytest

from musicops.api import create_app
from musicops.navidrome import NavidromeClient, NavidromeConfig

FULL = "test-full-token"
TOKEN = "ab" * 32
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
FULL_HEADERS = {"Authorization": "Bearer " + FULL}
HEADERS = {"Authorization": "Bearer " + TOKEN}


def app_for(tmp_path, digest=DIGEST, mode="personal_auto"):
    return create_app(tmp_path, FULL, start_worker=False, mutation_mode=mode,
                      navidrome_client=NavidromeClient(NavidromeConfig(password="fixture")),
                      chatgpt_token_sha256=digest)


def submit(client, action, data, request_id="request-0001", headers=HEADERS):
    return client.post("/operations", headers=headers, json={
        "action": action, "input": data, "request_id": request_id})


def complete(app, op_id, result):
    store = app.state.store
    op = store.claim_next_operation("fixture-worker", lease_seconds=30)
    assert op.id == op_id
    store.finish(op_id, status="succeeded", result=result, worker_id="fixture-worker")


def search(client, app):
    r = submit(client, "navidrome.search", {"query": "Fixture"})
    assert r.status_code == 202, r.text
    op_id = r.json()["operation"]["operation_id"]
    complete(app, op_id, {"ok": True, "match_status": "found", "partial": False,
              "evidence_source": "navidrome_index", "results": [
                {"id": "chosen", "title": "Fixture (Explicit)", "artist": "Test",
                 "suffix": "flac", "bitRate": 900, "path": "/private/file.flac"}]})
    return op_id


def test_auth_disabled_and_invalid(tmp_path):
    with TestClient(app_for(tmp_path, "")) as client:
        assert submit(client, "navidrome.search", {"query": "Fixture"}).status_code == 401
        assert submit(client, "navidrome.search", {"query": "Fixture"}, headers={}).status_code == 401
        assert client.get("/actions", headers=FULL_HEADERS).status_code == 200
    with pytest.raises(ValueError, match="SHA-256"):
        app_for(tmp_path, "not-a-digest")
    with pytest.raises(ValueError, match="distinct"):
        app_for(tmp_path, hashlib.sha256(FULL.encode()).hexdigest())


@pytest.mark.parametrize("mode", ["strict", "personal_auto"])
def test_scope_and_candidate_chain(tmp_path, mode):
    app = app_for(tmp_path, mode=mode)
    with TestClient(app) as client:
        op_id = search(client, app)
        op = client.get(f"/operations/{op_id}?view=tracks&wait_seconds=1", headers=HEADERS).json()["operation"]
        assert op["result"]["results"][0]["id"] == "chosen"
        assert "path" not in op["result"]["results"][0]
        assert "input" not in op
        replay = submit(client, "navidrome.search", {"query": "Fixture"})
        assert replay.status_code == 200
        assert replay.json()["operation"]["operation_id"] == op_id
        assert "/private/" not in replay.text
        assert submit(client, "navidrome.search", {"query": "Another"}).status_code == 409

        source = {"operation_id": op_id, "member": "chosen"}
        read = submit(client, "library.read", {"source": source, "include": ["audio", "lyrics_summary"]}, "request-0002")
        assert read.status_code == 202, read.text
        read_id = read.json()["operation"]["operation_id"]
        complete(app, read_id, {"ok": True, "match_status": "found", "exists": True,
                 "evidence_source": "live_file", "file_path": "/private/file.flac",
                 "audio": {"bitrate_bps": 900000, "sample_rate_hz": 44100, "bit_depth": 24},
                 "lyrics": {"present": True, "line_count": 2, "length": 12,
                            "text": "synthetic secret text", "quality": {"censored_lines": [{"text": "synthetic hidden text"}]}},
                 "cover": {"present": True, "data_uri": "data:image/png;base64,SECRET"}})
        result = client.get(f"/operations/{read_id}", headers=HEADERS).json()["operation"]["result"]
        assert result["audio"]["bit_depth"] == 24
        assert result["lyrics"]["present"] is True
        assert "cover" not in result
        assert "file_path" not in result
        assert "synthetic secret text" not in json.dumps(result)
        assert "synthetic hidden text" not in json.dumps(result)
        assert client.get(f"/operations/{read_id}?full=true", headers=HEADERS).status_code == 403

        # Direct access to legacy owner history is forbidden even for same action.
        full = submit(client, "navidrome.search", {"query": "Fixture"}, "request-0001", FULL_HEADERS)
        assert full.status_code == 202
        other_id = full.json()["operation"]["operation_id"]
        assert other_id != op_id
        complete(app, other_id, {"results": [{"id": "other"}]})
        assert client.get(f"/operations/{other_id}", headers=HEADERS).status_code == 404
        assert submit(client, "library.read", {"source": {"operation_id": other_id, "member": "other"}}, "request-0003").status_code == 404

        before = len(app.state.store.list_operations(limit=100))
        forbidden = [
            ("library.delete", {"file_path": "x.flac"}),
            ("library.update_lyrics", {"items": []}),
            ("library.update_metadata", {"patches": []}),
            ("library.update_cover", {"items": []}),
            ("download.search", {"query": "x"}),
            ("lyrics.fetch", {}),
            ("navidrome.refresh", {}),
            ("library.search", {"query": "x", "scope": "complete"}),
            ("navidrome.search", {"title": "Fixture"}),
            ("navidrome.search", {"query": "Fixture", "limit": 100}),
            ("library.read", {"file_path": "x.flac"}),
            ("library.read", {"index_song_id": "chosen"}),
            ("library.read", {"source": source, "include": ["lyrics_text"]}),
            ("library.read", {"source": source, "include": ["cover_data"]}),
            ("library.read", {"source": {**source, "member": "not-in-search"}}),
        ]
        for i, (action, data) in enumerate(forbidden):
            response = submit(client, action, data, f"blocked-{i:03}")
            assert response.status_code in {403, 404, 422}, (action, response.text)
        assert len(app.state.store.list_operations(limit=100)) == before
        assert client.get("/operations", headers=HEADERS).status_code == 401
        assert client.get("/actions", headers=HEADERS).status_code == 401
        assert client.get("/protocol", headers=HEADERS).status_code == 401
        assert client.post(f"/operations/{op_id}/cancel", headers=HEADERS).status_code == 401
        assert client.get("/approvals/fake", headers=HEADERS).status_code == 401
        assert client.post("/approvals/fake/execute", headers=HEADERS, json={}).status_code == 401
        assert client.get(f"/operations/{op_id}?full=true", headers=FULL_HEADERS).status_code == 200


def test_rotation_revokes_previous_namespace(tmp_path):
    app = app_for(tmp_path)
    with TestClient(app) as client:
        op_id = search(client, app)
    token2 = "cd" * 32
    digest2 = hashlib.sha256(token2.encode()).hexdigest()
    headers2 = {"Authorization": "Bearer " + token2}
    app2 = app_for(tmp_path, digest2)
    with TestClient(app2) as client:
        assert client.get(f"/operations/{op_id}", headers=HEADERS).status_code == 401
        assert client.get(f"/operations/{op_id}", headers=headers2).status_code == 404
        assert client.get(f"/operations/{op_id}", headers=FULL_HEADERS).status_code == 200
