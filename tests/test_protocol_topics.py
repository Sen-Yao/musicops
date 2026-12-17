from fastapi.testclient import TestClient

from conftest import HEADERS, TOKEN
from musicops.api import create_app


def test_bootstrap_routes_and_authority(tmp_path):
    app = create_app(tmp_path, TOKEN, start_worker=False)
    with TestClient(app) as client:
        def get(path):
            response = client.get(path, headers=HEADERS)
            assert response.status_code == 200, path
            return response.json()

        guide = get("/protocol")
        start_path = guide["discovery"]["start"]
        start = get(start_path)
        assert start["schema_digest"] == guide["schema_digest"]
        assert "resource_semantics" not in start and "submit" not in start
        assert "separate explicit authorization" in start["policy"]
        assert client.get(start_path).status_code == 401
        assert client.get("/protocol?topic=unknown", headers=HEADERS).status_code == 404
        assert client.get(start["execution"]).status_code == 401
        execution = get(start["execution"])
        for field in ("operations", "approval", "submit"):
            assert execution[field] == guide[field]

        lookup, = get(start["lookup"])["actions"]
        assert lookup["name"] == "navidrome.search"
        assert {"query", "limit", "audio", "album_id"} <= lookup["input"].keys()
        assert not {"artist", "title", "album"} & lookup["input"].keys()
        assert lookup["legacy_inputs"]
        assert {item["name"] for item in get(start["lookup_and_read"])["actions"]} == {"navidrome.search", "library.read"}
        assert start["quick_read"]["submit"] == execution["submit"]
        assert start["quick_read"]["observe"] == execution["operations"]["wait"]
        topics = {}
        for key, link in start["topics"].items():
            assert client.get(link["get"]).status_code == 401
            page = get(link["get"])
            topics[key] = page
            assert page["purpose"] == link["for"]
            assert page["start"] == start_path
            assert page["execution"] == start["execution"]
            for name, path in page.get("related", {}).items():
                assert start["topics"][name]["get"] == path
            for action, path in page["contracts"].items():
                compact, = get(path)["actions"]
                full, = get(compact["full_contract"])["actions"]
                assert compact["name"] == full["name"] == action
                assert compact["input"].keys() == {
                    key for key, spec in full["input_schema"]["properties"].items()
                    if not spec.get("deprecated")
                }
                for field in ("contract_digest", "requires_approval", "availability", "confirmation_policy"):
                    assert compact[field] == full[field]

        assert set(topics["quality"]["contracts"]) == {
            "navidrome.search", "download.search", "download.inspect",
        }
        assert "Never fetch" in topics["quality"]["guidance"]
        assert "lyrics_summary" in topics["lyrics"]["guidance"]
        assert set(topics["lyrics"]["contracts"]) == {"library.read", "library.update_lyrics"}
        assert "library.update_cover" in topics["cover"]["contracts"]
        assert "without writing" in topics["cover"]["guidance"]
        assert "__MUSICOPS_REMOVE_CREDIT__" in topics["translation"]["owner_preferences"]
        assert "uncensored" in topics["acquire"]["owner_preferences"]
        assert "owner_preferences" not in topics["files"]
        assert app.state.store.list_operations() == []
