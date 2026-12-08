from io import BytesIO
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

from fastapi.testclient import TestClient

from conftest import HEADERS, TOKEN, submit
from musicops.api import create_app
from musicops.library import LibraryInspector
from musicops.navidrome import NavidromeClient, NavidromeConfig


def test_index_filters_global_sort_stable_ties_and_partial_evidence(tmp_path):
    queries = []
    rows = [
        {"id": f"song-{index:04}", "title": "例曲", "artist": "例艺人", "album": "例专辑", "suffix": "flac", "bitRate": "900"}
        for index in range(4945)
    ]
    for index, bitrate in ((0, "192"), (1, "unknown"), (200, "320"), (2345, "128"), (4944, "128")):
        rows[index].update(suffix="mp3", bitRate=bitrate, path="stale index path.mp3")

    def subsonic(request, *, timeout):
        query = parse_qs(urlsplit(request.full_url).query, keep_blank_values=True)
        assert query["artistCount"] == query["albumCount"] == ["0"]
        offset = int(query["songOffset"][0])
        count = int(query["songCount"][0])
        queries.append((offset, count))
        root = ET.Element("subsonic-response", xmlns="http://subsonic.org/restapi", status="ok")
        result = ET.SubElement(root, "searchResult3")
        for row in rows[offset:offset + count]:
            ET.SubElement(result, "song", row)
        return BytesIO(ET.tostring(root, encoding="utf-8"))

    navidrome = NavidromeClient(NavidromeConfig(password="fixture-only"), opener=subsonic)
    app = create_app(tmp_path, TOKEN, navidrome_client=navidrome)
    with TestClient(app) as client:
        inputs = {"audio": {"suffix": "MP3", "max_bitrate_kbps": 192}, "sort": "bitrate_asc", "limit": 2}

        def search(params, request_id):
            accepted = submit(client, "navidrome.search", params, request_id)
            assert accepted.status_code == 202
            op_id = accepted.json()["operation"]["operation_id"]
            reply = client.get(f"/operations/{op_id}?wait_seconds=4&view=tracks", headers=HEADERS).json()
            assert reply["operation"]["status"] == "succeeded"
            return reply["operation"]["result"]

        result = search(inputs, "quality-index-first")
        assert [row["id"] for row in result["results"]] == ["song-2345", "song-4944"]
        assert queries == [(offset, 1000) for offset in range(0, 5000, 1000)]
        assert result["index_rows_observed"] == 4945 and not result["partial"]
        assert result["indexed_match_count"] == 3 and result["next_offset"] == 2
        assert result["path_kind"] == "index_record" and result["index_snapshot"] is False
        assert "coverArt" not in result["results"][0]
        assert search({**inputs, "offset": 2}, "quality-index-next")["results"][0]["id"] == "song-0000"
        missed = search({**inputs, "audio": {"suffix": "aac"}, "max_index_rows": 15}, "quality-index-incomplete")
        assert missed["partial"] and missed["match_status"] == "inconclusive"
        empty = search({**inputs, "audio": {"suffix": "aac"}}, "quality-index-empty")
        assert not empty["partial"] and empty["match_status"] == "not_found_in_index"
        bad = submit(client, "navidrome.search", {"audio": {"min_bitrate_kbps": 192, "max_bitrate_kbps": 128}}, "quality-index-invalid")
        assert bad.status_code == 422 and not bad.json()["operation_created"]


def test_bounded_live_search_does_not_mislabel_omitted_versions(tmp_path):
    (tmp_path / "Nested").mkdir()
    for name in ("例曲 - 例艺人.flac", "Nested/alternative.mp3", "例曲 (Live) - 例艺人.flac"):
        (tmp_path / name).touch()

    class InstrumentedLibrary(LibraryInspector):
        def evidence_for_file(self, file_path, **kwargs):
            metadata = {"title": "例曲" if "Live" not in file_path else "例曲 (Live)", "artist": "例艺人"}
            return {"ok": True, "exists": True, "metadata": metadata}

    library = InstrumentedLibrary(tmp_path)
    common = {"title": "例曲", "artist": "例艺人"}
    hit = library.search_files("", **common, search_mode="bounded", match_mode="all")
    assert hit["match_status"] == "found"
    assert hit["partial"] and not hit["search_exhaustive"]
    assert hit["metadata_read_count"] == 2 and hit["directory_count"] == 2
    assert [r["file_path"] for r in hit["results"]] == ["例曲 - 例艺人.flac"]
    bounded = library.search_files("", **common, search_mode="bounded", max_tag_reads=1)
    assert bounded["metadata_read_count"] == 1
    assert any(w["code"] == "tag_read_budget_exhausted" for w in bounded["warnings"])
    complete = library.search_files("", **common, search_mode="text")
    assert complete["search_exhaustive"] and complete["metadata_read_count"] == 3
    assert complete["result_count"] == 2
    miss = library.search_files("", title="缺失", artist="例艺人", search_mode="bounded")
    assert miss["match_status"] == "inconclusive" and miss["metadata_read_count"] == 0
    path_miss = library.search_files("Missing.mp3", search_mode="exact_path")
    assert path_miss["match_status"] == "not_found" and path_miss["scanned_count"] == 0
