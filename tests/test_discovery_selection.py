"""Ordinary discovery -> select -> act, with no additional Agent lookup."""
from __future__ import annotations

import base64
import hashlib
import os
import xml.etree.ElementTree as ET

import pytest
from fastapi.testclient import TestClient

from conftest import HEADERS, TOKEN, FakeLibrary, approve, submit, wait_for_operation
from musicops.api import create_app
from musicops.library import LibraryInspector
from musicops.navidrome import NavidromeClient, NavidromeConfig

TITLE = "Fixture Record (Explicit)"
ARTIST = "Fixture Artist"
FILE = "selected.flac"
OTHER = "other.flac"
NS = "http://subsonic.org/restapi"
COVER = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+a9WQAAAAASUVORK5CYII="
)


class SelectionLibrary(LibraryInspector):
    """Disk-backed identities and observable mock mutations; no real music is used."""

    def __init__(self, root):
        super().__init__(root)
        self.memory = FakeLibrary()
        self.memory.files = {
            FILE: self.memory._row(TITLE),
            OTHER: self.memory._row("Other"),
        }
        for name, row in self.memory.files.items():
            row["metadata"].update(artist=ARTIST, album="Fixture Album")
            (root / name).write_bytes(b"fixture")
        self.writes = []

    def evidence_for_file(self, file_path, **kwargs):
        return self.memory.evidence_for_file(file_path, **kwargs)

    def search_files(self, *args, **kwargs):
        raise AssertionError("ordinary discovery must never scan physical files")

    def file_snapshot(self, file_path):
        out = self.memory.file_snapshot(file_path)
        path = self._resolve(file_path)
        if path.is_file():
            out.update(sha256=hashlib.sha256(path.read_bytes()).hexdigest(), size=path.stat().st_size)
        else:
            out.update(exists=False)
        return out

    def metadata_patch(self, *, patches, **kwargs):
        self.writes.extend(p["file_path"] for p in patches)
        return self.memory.metadata_patch(patches=patches, **kwargs)

    def lyrics_write(self, *, file_path, **kwargs):
        self.writes.append(file_path)
        return self.memory.lyrics_write(file_path=file_path, **kwargs)

    def cover_write(self, *, file_path, **kwargs):
        self.writes.append(file_path)
        return self.memory.cover_write(file_path=file_path, **kwargs)


def setup_service(tmp_path, mode="strict"):
    root = tmp_path / "music"
    root.mkdir()
    library = SelectionLibrary(root)
    song = {
        "id": "chosen", "title": TITLE, "artist": ARTIST, "album": "Fixture Album",
        "size": "7", "path": "/indexed/" + FILE, "suffix": "flac",
        "albumId": "edition", "bitRate": "1597",
    }
    calls = []
    nav = NavidromeClient(NavidromeConfig(password="fixture", reported_music_root="/indexed"))

    def request(endpoint, params=None, **kwargs):
        calls.append(endpoint)
        root = ET.Element("subsonic-response", {"xmlns": NS, "status": "ok"})
        if endpoint == "search3.view":
            node = ET.SubElement(root, "searchResult3")
            ET.SubElement(node, "song", song)
        elif endpoint == "getSong.view":
            ET.SubElement(root, "song", song)
        elif endpoint != "startScan.view":
            raise AssertionError(endpoint)
        return ET.tostring(root)

    nav._request_text = request
    app = create_app(tmp_path / "state", TOKEN, library_inspector=library,
                     navidrome_client=nav, mutation_mode=mode)
    return app, library, song, calls


def search(client, input=None, request_id="natural-search-001"):
    response = submit(client, "navidrome.search", input or {"query": "Fixture Record"}, request_id)
    assert response.status_code == 202, response.text
    operation = wait_for_operation(client, response.json()["operation"]["operation_id"])
    assert operation["status"] == "succeeded", operation
    return operation


def target_for(operation):
    return {"operation_id": operation["operation_id"], "member": "chosen"}


def mutation(action, target):
    if action == "library.update_metadata":
        return {"patches": [{"target": target, "fields": {"album": "Updated Album"}}]}
    if action == "library.update_lyrics":
        return {"items": [{"target": target, "lyrics": "[00:01.00]fixture words"}]}
    return {"items": [{"target": target, "cover_base64": base64.b64encode(COVER).decode(),
                       "media_type": "image/png", "cover_sha256": hashlib.sha256(COVER).hexdigest()}]}


def test_keyword_discovery_and_legacy_filter(tmp_path):
    app, library, song, calls = setup_service(tmp_path)
    with TestClient(app) as client:
        compact, = client.get("/actions?name=navidrome.search&view=compact", headers=HEADERS).json()["actions"]
        assert "query" in compact["input"] and "title" not in compact["input"]
        assert search(client)["result"]["results"][0]["title"] == TITLE
        assert search(client, {"title": "Fixture Record", "artist": ARTIST},
                      "legacy-exact-001")["result"]["results"] == []
        assert search(client, {"title": TITLE, "artist": ARTIST},
                      "legacy-exact-002")["result"]["results"][0]["id"] == "chosen"
        assert calls == ["search3.view"] * 3
        assert not library.writes


@pytest.mark.parametrize("mode", ["strict", "personal_auto"])
@pytest.mark.parametrize("action", ["library.update_metadata", "library.update_lyrics", "library.update_cover"])
def test_selected_member_is_pinned_and_not_researched(tmp_path, mode, action):
    app, library, song, calls = setup_service(tmp_path, mode)
    with TestClient(app) as client:
        found = search(client)
        body = mutation(action, target_for(found))
        response = submit(client, action, body, "edit-selected-001")
        assert response.status_code == 202, response.text
        accepted = response.json()
        if mode == "strict":
            preview = accepted["approval"]["preview"]["items"][0]
            assert preview["file_path"] == FILE
            assert preview["target_ref"] == target_for(found)
            assert preview["before"]["selected_file_version_sha256"]
            review = client.get(accepted["approval"]["review_path"], headers=HEADERS)
            assert review.status_code == 200 and FILE in review.text
            # Retargeted index, but existing approval remains bound to the selected file.
            song["path"] = "/indexed/" + OTHER
            operation = approve(client, accepted["approval"]["approval_id"], "edit-approved-001")
        else:
            operation = wait_for_operation(client, accepted["operation"]["operation_id"])
        assert operation["status"] == "succeeded", operation
        assert library.writes == [FILE]
        assert calls == ["search3.view", "getSong.view", "startScan.view"]
        assert "file_path" not in operation["input"][next(iter(body))][0]
        # Replay must not consult the changed/missing source or enqueue another write.
        replay = submit(client, action, body, "edit-selected-001")
        assert replay.status_code == 200 and replay.json()["reused"]
        assert calls == ["search3.view", "getSong.view", "startScan.view"]
        assert library.writes == [FILE]


@pytest.mark.parametrize("failure", ["version", "same-bytes-replacement", "missing-member", "changed-index", "changed-path", "expired"])
def test_selected_member_rejects_stale_or_unconfirmed_target(tmp_path, failure):
    app, library, song, calls = setup_service(tmp_path)
    with TestClient(app) as client:
        found = search(client)
        ref = target_for(found)
        body = mutation("library.update_lyrics", ref)
        if failure == "missing-member":
            ref["member"] = "never-returned"
        elif failure == "changed-index":
            song["title"] = "Different Recording"
        elif failure == "changed-path":
            song["path"] = "/indexed/" + OTHER
        elif failure == "expired":
            with app.state.store._connect() as con:
                con.execute("UPDATE operations SET payload_expires_at=0 WHERE id=?", (ref["operation_id"],))
        response = submit(client, "library.update_lyrics", body, "edit-stale-001")
        if failure in {"missing-member", "changed-index", "changed-path", "expired"}:
            assert response.status_code == 422, response.text
            assert response.json()["detail"] in {
                "resource_search_member_unconfirmed", "resource_target_unconfirmed", "resource_expired",
            }
        else:
            assert response.status_code == 202, response.text
            path = library.library_root / FILE
            if failure == "version":
                path.write_bytes(b"changed")
            else:
                replacement = path.with_suffix(".new")
                replacement.write_bytes(path.read_bytes())
                os.replace(replacement, path)
            operation = approve(client, response.json()["approval"]["approval_id"], "stale-approved-001")
            assert operation["status"] == "failed", operation
            assert operation["result"]["results"][0]["error"] == "stale_approval"
        assert not library.writes


def test_conflicting_target_selectors_are_rejected(tmp_path):
    app, library, _, _ = setup_service(tmp_path)
    with TestClient(app) as client:
        ref = target_for(search(client))
        body = mutation("library.update_lyrics", ref)
        body["items"][0]["file_path"] = OTHER
        assert submit(client, "library.update_lyrics", body, "edit-conflicting").status_code == 422
        assert not library.writes
