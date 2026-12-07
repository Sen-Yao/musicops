import json

from fastapi.testclient import TestClient

from conftest import TOKEN, HEADERS, submit
from musicops.api import create_app


def test_historical_prepare_validation_failures(tmp_path):
    app = create_app(tmp_path, TOKEN, start_worker=False)
    base = {"temporary_file_id": "temp_fixture", "metadata_operation_id": "op_metadata",
            "manifest_sha256": "1" * 64, "provider_track_id": "track_fixture",
            "content_rating": "unknown", "lyrics": {"status": "original", "source_operation_id": "op_lyrics"}}
    with TestClient(app) as client:
        schema = client.get("/actions?name=library.import.prepare&full=true", headers=HEADERS).json()
        assert schema["actions"][0]["input_schema"]["$defs"]["StagedLyricsInput"]["allOf"]
        for index, source_hash in enumerate(["a" * 62, "b" * 62, "c" * 64]):
            payload = {**base, "lyrics": {**base["lyrics"], "source_sha256": source_hash}}
            response = submit(client, "library.import.prepare", payload, f"invalid-prepare-{index}")
            assert response.status_code == 422
            body = response.json()
            assert body["detail"] == "action_input_invalid"
            assert body["action"] == "library.import.prepare"
            assert body["operation_created"] is False and body["business_side_effects"] is False
            assert source_hash not in response.text
            error = body["errors"][0]
            if index < 2:
                assert error["loc"] == ["lyrics", "source_sha256"]
                assert error["type"] == "string_pattern_mismatch"
                assert "64" in error["expected_pattern"]
            else:
                assert error["code"] == "translated_payload_requires_translated_status"
                assert "source_sha256" in error["fields"]
            assert app.state.store.get_operation_by_request_id(f"invalid-prepare-{index}") is None
        # Accepted input is an input validation outcome only.
        response = submit(client, "library.import.prepare", base, "valid-prepare")
        assert response.status_code == 202, response.text


def test_validation_does_not_echo_extra_field_name(tmp_path):
    app = create_app(tmp_path, TOKEN, start_worker=False)
    with TestClient(app) as client:
        response = submit(client, "library.search", {"query": "Song", "fixture-sensitive-field": "fixture-sensitive-value"}, "extra-field")
        assert response.status_code == 422
        assert "fixture-sensitive" not in response.text
        assert response.json()["errors"][0]["loc"] == ["<extra_field>"]
