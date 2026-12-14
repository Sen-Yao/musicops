from concurrent.futures import ThreadPoolExecutor
import threading
import time

from fastapi.testclient import TestClient

from conftest import FakeLibrary, HEADERS, TOKEN, submit
from musicops.api import create_app


def test_progressive_discovery_and_legacy_contract_agree(tmp_path):
    app = create_app(tmp_path, TOKEN, start_worker=False)
    with TestClient(app) as client:
        public = client.get("/")
        assert public.status_code == 200
        assert public.json() == {
            "service": "musicops",
            "protocol_version": "1",
            "authentication": {
                "scheme": "Bearer",
                "header": "Authorization",
                "required_for": "all business and protocol discovery endpoints",
            },
            "discovery": {"method": "GET", "path": "/protocol", "authentication_required": True},
        }
        assert client.get("/protocol").status_code == 401
        guide = client.get("/protocol", headers=HEADERS).json()
        resource_semantics = guide["resource_semantics"]
        assert "server revalidates source Operation, expiry" in resource_semantics["download_ref"]
        assert "download.inspect.result.inspect_ref" in resource_semantics["inspect_ref"]
        assert "error.detail.retry_after_seconds" in resource_semantics["vmomo_recovery"]
        assert "ambiguous_media leaves this candidate or media unconfirmed, not the whole task" in resource_semantics["vmomo_media"]
        assert "do not establish current file contents" in resource_semantics["navidrome"]
        catalog = client.get(guide["discovery"]["catalog"], headers=HEADERS).json()
        assert len(catalog["actions"]) == 26
        assert all("input_schema" not in item and item["contract"] for item in catalog["actions"])
        names = "library.update_cover,library.read,library.import.prepare"
        full = client.get(f"/actions?view=full&names={names}", headers=HEADERS).json()["actions"]
        compact = client.get(f"/actions?view=compact&names={names}", headers=HEADERS).json()["actions"]
        for detailed, brief in zip(full, compact, strict=True):
            assert detailed["contract_digest"] == brief["contract_digest"]
            assert detailed["guidance"]["example"] == brief["guidance"]["example"]
            legacy = client.get(f"/actions?full=true&name={detailed['name']}", headers=HEADERS).json()
            assert detailed == legacy["actions"][0]
            assert brief["requires_approval"] == detailed["requires_approval"]
        assert client.get("/actions?names=library.read,missing", headers=HEADERS).json()["unknown"] == ["missing"]
        for query in (
            "names=library.read,", "names=library.read,library.read", "names=library.read&name=library.read",
            "view=invalid", "view=compact&full=true", "names=" + ",".join(f"name{i}" for i in range(13)),
        ):
            assert client.get("/actions?" + query, headers=HEADERS).status_code == 422
        assert app.state.store.list_operations() == []


def test_wait_timeout_observation_cancellation_and_idempotency(tmp_path):
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class SlowLibrary(FakeLibrary):
        def search_files(self, query, limit, max_scanned):
            calls.append(query)
            if query == "blocking":
                entered.set()
                assert release.wait(5)
            if query == "failed":
                return {"ok": False}
            return super().search_files(query, limit, max_scanned)

    app = create_app(tmp_path, TOKEN, library_inspector=SlowLibrary())
    with TestClient(app) as client:
        body = {"query": "blocking"}
        prefix = "/operations/"
        first = submit(client, "library.search", body, "test-blocking-001").json()["operation"]
        path = prefix + first["operation_id"]
        assert entered.wait(3)
        try:
            response = client.get(path + "?wait_seconds=0.05&view=status", headers=HEADERS)
            assert response.status_code == 200
            assert response.json()["wait"] == {"timed_out": True}
            assert response.json()["operation"]["status"] == "running"
            assert "result" not in response.json()["operation"]
            second = submit(client, "library.search", {"query": "failed"}, "test-failed-001").json()["operation"]
            queued = client.get(prefix + second["operation_id"], headers=HEADERS).json()["operation"]
            assert queued["queue"]["blocked_by"]["operation_id"] == first["operation_id"]
            cancelled = submit(client, "library.search", {"query": "cancel"}, "test-cancel-001").json()["operation"]
            with ThreadPoolExecutor(max_workers=2) as pool:
                waits = [pool.submit(client.get, wait_path + "?wait_seconds=3", headers=HEADERS)
                         for wait_path in (path, prefix + cancelled["operation_id"])]
                assert client.get("/actions?view=catalog", headers=HEADERS).status_code == 200
                assert client.post(prefix + cancelled["operation_id"] + "/cancel", headers=HEADERS).status_code == 200
                assert waits[1].result().json()["operation"]["status"] == "cancelled"
                assert not waits[0].done()
                release.set()
                assert waits[0].result().json()["wait"] == {"timed_out": False}
            failure = client.get(prefix + second["operation_id"] + "?wait_seconds=3", headers=HEADERS).json()
            assert failure["operation"]["status"] == "failed"
            assert failure["operation"]["error"]["code"] == "action_result_not_ok"
            assert submit(client, "library.search", body, "test-blocking-001").status_code == 200
            found = client.get("/operations?request_id=test-blocking-001", headers=HEADERS).json()["operations"]
            assert [item["operation_id"] for item in found] == [first["operation_id"]]
            assert found[0]["status"] == "succeeded"
            assert calls == ["blocking", "failed"]
        finally:
            release.set()


def test_wait_disconnect_leaves_running_operation(tmp_path):
    import asyncio
    import httpx

    app = create_app(tmp_path, TOKEN, start_worker=False)
    stored, _ = app.state.store.create_operation(
        action="library.read", input={"file_path": "Example.mp3"}, request_id="test-disconnect-001",
    )
    received = False

    async def observe():
        async def inject_disconnect(scope, receive, send):
            async def disconnected():
                nonlocal received
                received = True
                return {"type": "http.disconnect"}

            await app(scope, disconnected, send)

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=inject_disconnect), base_url="http://test") as http:
            started = time.monotonic()
            await http.get(f"/operations/{stored.id}?wait_seconds=5", headers=HEADERS)
            assert time.monotonic() - started < 4

    asyncio.run(observe())
    assert received
    assert app.state.store.get_operation(stored.id).status == "queued"
