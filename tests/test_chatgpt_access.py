"""Both independent owner credentials share the existing business contract."""
from __future__ import annotations

import hashlib
import time
from fastapi.testclient import TestClient
import pytest

from conftest import FakeLibrary, FakeNavidrome
from musicops.api import create_app
from musicops.actions import build_registry

FULL = "test-full-token"
TOKEN = "ab" * 32
DIGEST = hashlib.sha256(TOKEN.encode()).hexdigest()
FULL_HEADERS = {"Authorization": "Bearer " + FULL}
HEADERS = {"Authorization": "Bearer " + TOKEN}
PATH = "Artist/Album/One.flac"


def app_for(tmp_path, digest=DIGEST, mode="strict", worker=False):
    library = FakeLibrary()
    return create_app(tmp_path, FULL, start_worker=worker, mutation_mode=mode,
                      navidrome_client=FakeNavidrome(), library_inspector=library,
                      chatgpt_token_sha256=digest), library


def submit(client, action, data, request_id="intent-test-0001", headers=HEADERS):
    return client.post("/operations", headers=headers, json={
        "action": action, "input": data, "request_id": request_id})


def test_auth_disabled_and_invalid(tmp_path):
    app, _ = app_for(tmp_path, "")
    with TestClient(app) as client:
        for headers in (HEADERS, {}, {"Authorization": "Bearer " + "cd"*32},
                        {"Authorization": b"Bearer \xe9"}, {"Authorization": "Bearer " + "x"*513}):
            assert client.get("/actions", headers=headers).status_code == 401
        assert client.get("/actions", headers=FULL_HEADERS).status_code == 200
    with pytest.raises(ValueError, match="SHA-256"):
        app_for(tmp_path, "not-a-digest")
    with pytest.raises(ValueError, match="distinct"):
        app_for(tmp_path, hashlib.sha256(FULL.encode()).hexdigest())


@pytest.mark.parametrize("mode", ["strict", "personal_auto"])
def test_every_contract_and_auth_endpoint(tmp_path, mode):
    app, _ = app_for(tmp_path, mode=mode)
    with TestClient(app) as client:
        for path in ("/protocol?topic=start", "/protocol?topic=execution", "/actions?view=full",
                     "/actions?view=catalog", "/operations"):
            primary = client.get(path, headers=FULL_HEADERS)
            alternate = client.get(path, headers=HEADERS)
            assert primary.status_code == alternate.status_code == 200, path
            assert primary.json() == alternate.json()
            assert client.get(path).status_code == 401
        actions = client.get("/actions?view=full", headers=HEADERS).json()["actions"]
        assert {row["name"] for row in actions} == set(build_registry())
        assert len(actions) == 27
        for row in actions:
            assert row["mutation_mode"] == mode
        assert submit(client, "unknown.action", {}).status_code == 404
        assert submit(client, "library.update_lyrics", {"items": []}).status_code == 422
        assert submit(client, "library.delete", {"items": [{"file_path": PATH}]},
                      headers={}).status_code == 401
        assert app.state.store.list_operations() == []
        assert client.get("/approvals/missing", headers=HEADERS).status_code == 404
        assert client.post("/approvals/missing/execute", headers=HEADERS,
                           json={"request_id":"missing-approval", "actor":"owner",
                                 "reason":"fixture", "approved_at":time.time()}).status_code == 404


@pytest.mark.parametrize("mode", ["strict", "personal_auto"])
def test_mutation_lifecycle_replay_and_readback(tmp_path, mode):
    app, library = app_for(tmp_path, mode=mode, worker=True)
    with TestClient(app) as client:
        data = {"patches": [{"file_path": PATH, "fields": {"album": "Updated fixture"}}]}
        initial = submit(client, "library.update_metadata", data)
        assert initial.status_code == 202, initial.text
        accepted = initial.json()
        if mode == "strict":
            assert accepted["approval_required"] is True
            approval = accepted["approval"]
            aid = approval["approval_id"]
            assert library.files[PATH]["metadata"]["album"] == "Album"
            reviewed = client.get(f"/approvals/{aid}?full=true", headers=HEADERS)
            assert reviewed.status_code == 200
            assert reviewed.json()["approval"]["input"]["patches"][0]["fields"] == {"album": "Updated fixture"}
            assert client.get(approval["review_path"]).status_code == 200
            approval_body = {"request_id": "approve-test-0001", "actor": "owner",
                             "reason": "reviewed synthetic test preview", "approved_at": time.time()}
            endpoint = f"/approvals/{aid}/execute"
            assert client.post(endpoint, json=approval_body).status_code == 401
            response = client.post(endpoint, json=approval_body, headers=HEADERS)
            assert response.status_code == 202, response.text
            op_id = response.json()["operation"]["operation_id"]
            assert client.post(endpoint, json=approval_body, headers=HEADERS).json()["operation"]["operation_id"] == op_id
            assert client.post(endpoint, json={**approval_body, "request_id":"approve-second-0001"}, headers=HEADERS).status_code == 409
        else:
            assert not accepted.get("approval_required")
            op_id = accepted["operation"]["operation_id"]
        observed = client.get(f"/operations/{op_id}?wait_seconds=5&full=true", headers=HEADERS).json()["operation"]
        assert observed["status"] == "succeeded", observed
        assert library.files[PATH]["metadata"]["album"] == "Updated fixture"
        replay = submit(client, "library.update_metadata", data, headers=FULL_HEADERS)
        assert replay.status_code == 200 and replay.json()["reused"]
        assert submit(client, "library.update_metadata",
                      {"patches":[{"file_path":PATH, "fields":{"album":"Other"}}]},
                      headers=HEADERS).status_code == 409
        assert client.get(f"/operations/{op_id}", headers=FULL_HEADERS).status_code == 200
        assert len(app.state.store.list_operations()) == 1


def test_rotation_and_same_owner_references(tmp_path):
    app, _ = app_for(tmp_path)
    with TestClient(app) as client:
        r = submit(client, "navidrome.search", {"query": "Fixture"}, headers=FULL_HEADERS)
        op_id = r.json()["operation"]["operation_id"]
        assert client.get(f"/operations/{op_id}", headers=HEADERS).status_code == 200
        assert client.get("/operations?request_id=intent-test-0001", headers=HEADERS).json()["operations"][0]["operation_id"] == op_id
        assert client.post(f"/operations/{op_id}/cancel", headers=HEADERS).json()["operation"]["status"] == "cancelled"
    token2 = "cd" * 32
    digest2 = hashlib.sha256(token2.encode()).hexdigest()
    headers2 = {"Authorization": "Bearer " + token2}
    app2, _ = app_for(tmp_path, digest2)
    with TestClient(app2) as client:
        assert client.get(f"/operations/{op_id}", headers=HEADERS).status_code == 401
        assert client.get(f"/operations/{op_id}", headers=headers2).status_code == 200
        assert client.get(f"/operations/{op_id}", headers=FULL_HEADERS).status_code == 200
