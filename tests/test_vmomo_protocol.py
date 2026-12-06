from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from conftest import TOKEN, submit, wait_for_operation
from musicops.api import create_app

from musicops.vmomo import TelethonVmomoClient


FIXTURES = Path(__file__).parent / "fixtures" / "vmomo"
QUERY = "林俊杰 不潮不用花钱"


class DocumentAttributeAudio(SimpleNamespace):
    pass


class ReplayButton:
    def __init__(self, telegram, message_id, spec):
        self.telegram = telegram
        self.message_id = message_id
        self.text = spec["text"]
        self.data = spec.get("callback", {}).get("alias", "").encode()
        self.requires_password = spec.get("requires_password", False)

    async def click(self):
        key = (self.message_id, self.text)
        self.telegram.clicks.append(key)
        self.telegram.scheduled.extend(self.telegram.on_click.pop(key, []))
        await asyncio.sleep(0)
        if key in self.telegram.ack_errors:
            raise self.telegram.ack_errors[key]
        return object()


class ReplayTelegram:
    def __init__(self):
        self.messages = {}
        self.clicks = []
        self.on_click = {}
        self.ack_errors = {}
        self.scheduled = []
        self.on_search = []
        self.sent = []
        self.downloads = 0

    def load(self, name):
        messages = []
        for line in (FIXTURES / f"{name}.jsonl").read_text(encoding="utf8").splitlines():
            row = json.loads(line)
            message_id = int(row["id"][1:]) + 100
            doc = row.get("document")
            document = None
            file = None
            if doc:
                attrs = {item["type"]: item for item in doc["attributes"]}
                audio = attrs["DocumentAttributeAudio"]
                document = SimpleNamespace(
                    id=message_id + 1000,
                    attributes=[DocumentAttributeAudio(
                        title=audio["title"], performer=audio["performer"],
                        duration=audio["duration"], voice=audio["voice"],
                    )],
                    file_reference=b"transport-reference",
                )
                file = SimpleNamespace(
                    name=attrs["DocumentAttributeFilename"]["file_name"],
                    size=doc["size"], mime_type=doc["mime"],
                )
            messages.append(SimpleNamespace(
                id=message_id, step=row.get("step"), message=row["text"], date=row["date_utc"],
                edit_date=row["edit_date_utc"], out=row["direction"] == "out",
                reply_to_msg_id=int(row["reply_to"][1:]) + 100 if row["reply_to"] else None,
                sender_id=999, entities=[SimpleNamespace(to_dict=lambda entity=entity: entity)
                                        for entity in row["entities"]],
                buttons=[[ReplayButton(self, message_id, spec) for spec in button_row]
                         for button_row in row["keyboard"]],
                document=document, file=file, media=document,
            ))
        return messages

    async def send_message(self, _bot, query, *, parse_mode):
        assert parse_mode is None
        self.sent.append(query)
        sent, *new = self.on_search
        self.messages[sent.id] = sent
        self.scheduled.extend(new)
        return sent

    async def iter_messages(self, _bot, limit, min_id=0):
        await asyncio.sleep(0)
        if self.scheduled:
            item = self.scheduled.pop(0)
            self.messages[item.id] = item
        for message_id in sorted(self.messages, reverse=True)[:limit]:
            if message_id > min_id:
                yield self.messages[message_id]

    async def get_messages(self, _bot, ids):
        return self.messages.get(ids)

    async def disconnect(self):
        pass

    async def iter_download(self, _media, **_kwargs):
        self.downloads += 1
        yield b"fixture"


@pytest.fixture
def replay(tmp_path, monkeypatch):
    telegram = ReplayTelegram()
    provider = TelethonVmomoClient(tmp_path / "test.session", "1", "unused")

    async def client(**_kwargs):
        return telegram

    monkeypatch.setattr(provider, "_client", client)
    monkeypatch.setattr(provider, "_POLL_SECONDS", 0.001)
    monkeypatch.setattr(provider, "_SETTLE_SECONDS", 0.01)
    return provider, telegram


def binding(provider, page, index=1):
    return next(row for row in provider._parse_candidates(page) if row["index"] == index)


def observe(provider, page, quality="default", index=1, album="JJ陆", timeout=1):
    return provider.request_media(
        page.id, index, quality, [], timeout=timeout,
        expected_candidate=binding(provider, page, index), expected_album=album,
    )


def test_real_p02_search_binds_result_only(replay):
    provider, telegram = replay
    history, sent, page = telegram.load("p02-history")
    telegram.messages[history.id] = history
    telegram.on_search = [sent, page]
    result = provider.search(QUERY, timeout=1)
    assert result["success"]
    first, second = result["candidates"][:2]
    assert first["title"] == second["title"]
    assert first["page_version"] == second["page_version"]
    assert first["song_id"] != second["song_id"]
    assert first["candidate_ref"] != second["candidate_ref"]
    assert not telegram.clicks


def test_real_p1_page_edit_invalidates_old_ordinal(replay):
    provider, telegram = replay
    before, after = telegram.load("p1-pagination")
    previous = binding(provider, before)
    telegram.messages[after.id] = after
    assert before.id == after.id
    assert binding(provider, after)["title"] == previous["title"]
    assert binding(provider, after)["song_id"] != previous["song_id"]
    result = provider.request_media(before.id, 1, "default", [], expected_candidate=previous)
    assert result["error"] == "stale_candidate"
    assert not telegram.clicks


def test_real_p1_same_name_default_keeps_different_album_claims(replay):
    provider, telegram = replay
    _, _, page1, media1, page2, media2 = telegram.load("p1-candidates")
    for page, media, ordinal, album in ((page1, media1, 1, "JJ陆"), (page2, media2, 2, "他是…JJ林俊杰")):
        telegram.messages[page.id] = page
        position, button = provider._candidate_controls(page)[ordinal]
        assert position[1] == ordinal - 1
        telegram.on_click[(page.id, button.text)] = [media]
        result = observe(provider, page, index=ordinal, album=album)
        assert result["success"]
        assert result["default_media_candidates"][0]["declared"]["album"] == album
    assert telegram.downloads == 0


@pytest.mark.parametrize("quality,offset", [("default", 0), ("HQ", 0), ("Hi-Res", 10)])
def test_real_p2_default_and_explicit_controls(replay, quality, offset):
    provider, telegram = replay
    rows = telegram.load("p2-quality")
    page, default, alternate = rows[offset + 1:offset + 4]
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, quality)] = [alternate]
    result = observe(provider, page, quality)
    assert result["success"], result
    assert result["quality_selection"]["available"] == ["Hi-Res", "HQ", "SQ"]
    assert result["quality_selection"]["selected"] == quality
    assert result["media_msg_id"] == (default.id if quality == "default" else alternate.id)
    assert len(telegram.clicks) == (1 if quality == "default" else 2)
    assert telegram.downloads == 0


def test_real_p2_sq_wrong_album_first_and_ambiguous_batch(replay):
    provider, telegram = replay
    rows = telegram.load("p2-quality")
    page, default, first, target, last = rows[5:10]
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, "SQ")] = [first, target, last]
    result = observe(provider, page, "SQ")
    assert result["error"] == "ambiguous_media"
    assert [row["media_msg_id"] for row in result["quality_media_candidates"]] == [first.id, target.id, last.id]
    assert [row["album_matches"] for row in result["quality_media_candidates"]] == [False, True, False]
    assert "media_msg_id" not in result
    assert not telegram.downloads


def test_synthetic_unresolved_ack_protects_next_unthreaded_media(replay):
    provider, telegram = replay
    rows = telegram.load("p2-quality")
    first_page, page, late = rows[1], rows[5], rows[6]
    telegram.messages[first_page.id] = first_page
    first = observe(provider, first_page, timeout=0.04)
    assert first["error"] == "provider_timeout"
    assert first["interactions"]["candidate"]["callback_ack"] == "received"
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [late]
    second = observe(provider, page)
    assert second["error"] == "ambiguous_media"
    assert len(telegram.clicks) == 2
    assert telegram.downloads == 0


def test_synthetic_callback_timeout_with_media_is_not_reclicked(replay):
    provider, telegram = replay
    _, page, default, *_ = telegram.load("p2-quality")
    telegram.messages[page.id] = page
    action = (page.id, page.buttons[0][0].text)
    telegram.on_click[action] = [default]
    telegram.ack_errors[action] = TimeoutError("provider-secret-detail")
    result = observe(provider, page)
    assert result["success"]
    assert result["interactions"]["candidate"]["callback_ack"] == "timeout"
    assert "provider-secret-detail" not in str(result)
    assert action[1].encode() != page.buttons[0][0].data
    assert str(page.buttons[0][0].data) not in str(result)
    assert telegram.clicks == [action]


def test_synthetic_file_reference_refresh_does_not_change_version(replay):
    provider, telegram = replay
    _, _, default, *_ = telegram.load("p2-quality")
    before = provider._version(default)
    default.document.file_reference = b"refreshed"
    assert provider._version(default) == before
    default.document.id += 1
    assert provider._version(default) != before
    telegram.messages[default.id] = default
    result = provider.stage_download(default.id, Path("must-not-be-created"), expected_media_version=before)
    assert result["error"] == "stale_media"
    assert telegram.downloads == 0


def test_synthetic_controls_missing_tier_does_not_fallback(replay):
    provider, telegram = replay
    _, page, default, *_ = telegram.load("p2-quality")
    default.buttons = [row for row in default.buttons if any(btn.text == "SQ" for btn in row)]
    default.buttons[0] = [btn for btn in default.buttons[0] if btn.text == "SQ"]
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    result = observe(provider, page, "HQ")
    assert result["error"] == "quality_selection_unavailable"
    assert result["quality_selection"]["observed_button_labels"] == ["SQ"]
    assert len(telegram.clicks) == 1


@pytest.mark.parametrize("quality", ["default", "SQ"])
def test_real_p2_inspect_action_leaves_audio_on_telegram(replay, tmp_path, monkeypatch, quality):
    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    rows = telegram.load("p2-quality")
    sent, page, default, first, target, last = rows[4:10]
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, "SQ")] = [first, target, last]
    app = create_app(tmp_path / "isolated-api", TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        search = submit(client, "download.search", {"query": QUERY}, "inspect-search")
        operation_id = search.json()["operation"]["operation_id"]
        search_result = wait_for_operation(client, operation_id)["result"]
        candidate_ref = search_result["candidates"][0]["candidate_ref"]
        response = submit(client, "download.inspect", {
            "search_operation_id": operation_id,
            "candidate_ref": candidate_ref,
            "expected_album": "JJ陆",
            "vmomo_quality": quality,
        }, "inspect-candidate")
        operation = wait_for_operation(client, response.json()["operation"]["operation_id"])
    if quality == "default":
        assert operation["status"] == "succeeded"
        result = operation["result"]
        assert result["audio_availability"] == "observed"
        assert result["selected_media"]["duration"]["source"] == "telegram_document"
        assert result["available_quality_labels"] == ["Hi-Res", "HQ", "SQ"]
    else:
        assert operation["status"] == "failed"
        assert operation["error"]["code"] == "ambiguous_media"
        assert operation["error"]["retryable"] is False
        result = operation["error"]["detail"]
        assert result["audio_availability"] == "unknown"
        target_media = result["quality_media_candidates"][1]
        assert target_media["duration"] == {
            "source": "bot_caption", "seconds": 233, "telegram_document_seconds": 0, "bot_caption_seconds": 233,
        }
        assert target_media["estimated_average_kbps"] == 1666.27
        assert target_media["verified_audio"] is None
    assert result["audio_transferred"] is False
    assert telegram.downloads == 0


def test_synthetic_no_duration_omits_average_rate(replay):
    provider, telegram = replay
    _, _, media, *_ = telegram.load("p2-quality")
    media.document.attributes[0].duration = 0
    media.message = "Album: JJ陆"
    described = provider._media_description(media, provider._audio(media))
    assert described["duration"]["source"] is None
    assert described["estimated_average_kbps"] is None
    assert described["estimate_basis"] is None


def test_real_p1_page_turn_action_reuses_message_id_and_stales_original_reference(replay, tmp_path, monkeypatch):
    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    first, second = telegram.load("p1-pagination")
    telegram.messages[first.id] = first
    seed = provider._search_result(first, provider._parse_candidates(first), QUERY)
    assert seed["page"]["has_next"] and not seed["page"]["has_previous"]
    assert seed["candidates"][0]["same_name_indexes"] == [2]
    assert "TMEA" in seed["candidates"][8]["version_text"]
    app = create_app(tmp_path / "isolated-api", TOKEN, vmomo_client=provider)
    old, _ = app.state.store.create_operation(action="download.search", input={"query": QUERY}, request_id="first")
    app.state.store.finish(old.id, status="succeeded", result=seed)
    telegram.on_click[(first.id, "下一页")] = [second]
    with TestClient(app) as client:
        page_body = {"page": {"search_operation_id": old.id, "direction": "next"}}
        response = submit(client, "download.search", page_body, "turn-once")
        turned_id = response.json()["operation"]["operation_id"]
        turned = wait_for_operation(client, turned_id)
        assert turned["status"] == "succeeded", turned
        result = turned["result"]
        assert result["page"]["number"] == 2
        assert result["page"]["has_previous"]
        assert result["page"]["msg_id"] == seed["page"]["msg_id"]
        assert result["page"]["version"] != seed["page"]["version"]
        assert result["candidates"][0]["candidate_ref"] != seed["candidates"][0]["candidate_ref"]
        same_request = submit(client, "download.search", page_body, "turn-once")
        assert same_request.status_code == 200
        assert same_request.json()["operation"]["operation_id"] == turned_id
        inspect_body = {"search_operation_id": old.id, "candidate_ref": seed["candidates"][0]["candidate_ref"]}
        stale = submit(client, "download.inspect", inspect_body, "stale-inspection")
        stale = wait_for_operation(client, stale.json()["operation"]["operation_id"])
        assert stale["error"]["code"] == "stale_candidate"
    assert telegram.clicks == [(first.id, "下一页")]
    assert telegram.sent == []


def test_synthetic_inspection_preserves_unattributed_documents(replay):
    provider, telegram = replay
    rows = telegram.load("p2-quality")
    page, default = rows[1:3]
    first, second = rows[7:9]
    for msg in (first, second):
        msg.document.mime_type = "audio/x-flac"
        msg.document.attributes = []
        msg.message = ""
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default, first, second]
    result = observe(provider, page)
    assert result["error"] == "ambiguous_media"
    assert len(result["default_media_candidates"]) == 3
    assert result["default_media_candidates"][1]["declared"]["title"] is None
    assert not telegram.downloads


def test_synthetic_sq_with_one_explicit_reply_is_attributable(replay):
    provider, telegram = replay
    rows = telegram.load("p2-quality")
    page, default, wrong, target, other = rows[5:10]
    target.reply_to_msg_id = default.id
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, "SQ")] = [wrong, target, other]
    result = observe(provider, page, "SQ")
    assert result["success"]
    assert result["selected_media"]["association"] == "reply_to_source"
    assert len(telegram.clicks) == 2


def test_replay_audio_only_with_legacy_inputs_requires_a_trusted_search(replay, tmp_path, monkeypatch):
    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, default, *_ = telegram.load("p2-quality")
    default.file.size = len(b"fixture")
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    app = create_app(tmp_path / "isolated-api", TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        body = {
            "operation_profile": "audio_only", "search_msg_id": page.id, "candidate_index": 1,
            "vmomo_quality": "default", "expected_album": "JJ陆",
        }
        failed = submit(client, "download.fetch", body, "audio-unbound")
        unbound = wait_for_operation(client, failed.json()["operation"]["operation_id"])
        assert unbound["error"]["code"] == "candidate_binding_required"
        assert telegram.clicks == []
        search = submit(client, "download.search", {"query": QUERY}, "audio-search")
        assert wait_for_operation(client, search.json()["operation"]["operation_id"])["status"] == "succeeded"
        fetch = submit(client, "download.fetch", body, "audio-bound")
        staged = wait_for_operation(client, fetch.json()["operation"]["operation_id"])
        assert staged["status"] == "succeeded", staged
        assert staged["result"]["temporary_file"]["size"] == len(b"fixture")
    assert telegram.downloads == 1


def test_synthetic_telegram_client_does_not_retry_bot_mutations(tmp_path, monkeypatch):
    observed = []

    class FakeTelegramClient:
        def __init__(self, *_args, **options):
            observed.append(options)

        async def connect(self):
            pass

        async def is_user_authorized(self):
            return True

    monkeypatch.setattr("telethon.TelegramClient", FakeTelegramClient)
    provider = TelethonVmomoClient(tmp_path / "test.session", "1", "unused")
    asyncio.run(provider._client(interaction=True))
    asyncio.run(provider._client())
    assert observed[0]["request_retries"] == 0
    assert observed[0]["auto_reconnect"] is False
    assert "request_retries" not in observed[1]


def test_synthetic_password_callback_is_not_selectable():
    protected = SimpleNamespace(data=b"fixture", button=SimpleNamespace(type=SimpleNamespace(requires_password=True)))
    assert TelethonVmomoClient._callback(protected) == b""
