from __future__ import annotations

import asyncio
import copy
import hashlib
import time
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
        self.reads = []
        self.payload = b"fixture"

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
        self.reads.append(ids)
        return self.messages.get(ids)

    async def disconnect(self):
        pass

    async def iter_download(self, _media, **_kwargs):
        self.downloads += 1
        yield self.payload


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
    assert second["error"] == "provider_settling"
    assert second["blocked_before_io"] is True
    assert len(telegram.clicks) == 1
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
    assert all(options["flood_sleep_threshold"] == 0 for options in observed)


def test_synthetic_password_callback_is_not_selectable():
    protected = SimpleNamespace(data=b"fixture", button=SimpleNamespace(type=SimpleNamespace(requires_password=True)))
    assert TelethonVmomoClient._callback(protected) == b""


@pytest.mark.parametrize("failure,code", [
    ("timeout", "provider_timeout"), ("wrong_track", "media_identity_mismatch"),
    ("multiple", "ambiguous_media"), ("quality_batch", "ambiguous_media"),
])
def test_failed_click_has_one_fixed_guard_across_operations(replay, monkeypatch, failure, code):
    provider, telegram = replay
    clock = SimpleNamespace(offset=0)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    monkeypatch.setattr("musicops.vmomo.time", clock)
    rows = telegram.load("p2-quality")
    page, default, wrong, target, other = rows[5:10]
    telegram.messages[page.id] = page
    key = (page.id, page.buttons[0][0].text)
    if failure == "wrong_track":
        wrong.document.attributes[0].title = "Another song"
        telegram.on_click[key] = [wrong]
    elif failure == "multiple":
        telegram.on_click[key] = [default, target]
    elif failure == "quality_batch":
        telegram.on_click[key] = [default]
        telegram.on_click[(default.id, "SQ")] = [wrong, target, other]
    first = observe(provider, page, "SQ" if failure == "quality_batch" else "default", timeout=0.2)
    assert first["error"] == code
    assert first["retry_after_seconds"] == 30
    clicks = list(telegram.clicks)
    reads = list(telegram.reads)
    for seconds in (12, 24):
        clock.offset = seconds
        blocked = observe(provider, page)
        assert blocked["error"] == "provider_settling"
        assert blocked["retry_after_seconds"] == 30 - seconds
        assert telegram.clicks == clicks and telegram.reads == reads
    # A delayed document arrives inside the guard. It belongs to the next baseline.
    late = copy.copy(default)
    late.id = other.id + 1
    telegram.messages[late.id] = late
    fresh = copy.copy(default)
    fresh.id = late.id + 1
    telegram.on_click[key] = [fresh]
    clock.offset = 31
    recovered = observe(provider, page)
    assert recovered["media_msg_id"] == fresh.id
    assert recovered["selected_media"]["association"] == "new_unthreaded_message"
    assert telegram.clicks == [*clicks, key]


@pytest.mark.parametrize("delay", [7, 42])
def test_flood_wait_is_shared_and_independent_of_late_guard(replay, tmp_path, monkeypatch, delay):
    from telethon.errors import FloodWaitError

    provider, telegram = replay
    clock = SimpleNamespace(offset=0)
    clock.monotonic = lambda: time.monotonic() + clock.offset
    monkeypatch.setattr("musicops.vmomo.time", clock)
    sent, page, media, *_ = telegram.load("p2-quality")
    telegram.messages[page.id] = page
    key = (page.id, page.buttons[0][0].text)
    telegram.ack_errors[key] = FloodWaitError(request=None, capture=delay)
    result = observe(provider, page)
    assert result["error"] == "provider_rate_limited"
    assert result["retry_after_seconds"] == max(30, delay)
    assert result["rate_limit_seconds"] == delay
    for denied in (provider.search(QUERY), provider.turn_page({}, "next"), provider.stage_download(media.id, tmp_path)):
        assert denied["error"] == "provider_rate_limited"
        assert denied["blocked_before_io"] and denied["retry_after_seconds"] == delay
    assert telegram.sent == [] and telegram.downloads == 0
    clock.offset = min(delay, 30) + 1
    assert observe(provider, page)["error"] == ("provider_settling" if delay < 30 else "provider_rate_limited")
    assert telegram.clicks == [key]
    telegram.ack_errors.clear()
    telegram.on_click[key] = [media]
    clock.offset = max(30, delay) + 1
    assert observe(provider, page)["success"]


def _operation(client, action, body, request_id):
    response = submit(client, action, body, request_id)
    assert response.status_code in {200, 202}, response.text
    return wait_for_operation(client, response.json()["operation"]["operation_id"])


def _inspect(client, quality="default", album="JJ陆"):
    search = _operation(client, "download.search", {"query": QUERY}, "continuity-search")
    candidate = search["result"]["candidates"][0]
    return _operation(client, "download.inspect", {
        "search_operation_id": search["operation_id"], "candidate_ref": candidate["candidate_ref"],
        "expected_album": album, "vmomo_quality": quality,
    }, "continuity-inspect")


@pytest.mark.parametrize("quality,offset", [("default", 0), ("HQ", 0), ("Hi-Res", 10)])
def test_fetch_uses_only_the_inspected_document(replay, tmp_path, monkeypatch, quality, offset):
    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, default, alternate = telegram.load("p2-quality")[offset:offset + 4]
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, quality)] = [alternate]
    selected = default if quality == "default" else alternate
    selected.file.size = len(telegram.payload)
    app = create_app(tmp_path, TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        inspection = _inspect(client, quality)
        assert inspection["status"] == "succeeded", inspection
        result = inspection["result"]
        assert result["inspect_ref"] == inspection["operation_id"]
        assert result["inspect_ref_expires_at"] > time.time()
        assert len(telegram.clicks) == (1 if quality == "default" else 2)
        clicks = list(telegram.clicks)
        # The Bot page has since disappeared. A fresh transport reference is safe.
        telegram.messages.pop(page.id)
        selected.document.file_reference = b"renewed"
        telegram.reads.clear()
        provider._unsettled_until = time.monotonic() + 30
        inputs = {"inspect_ref": result["inspect_ref"], "operation_profile": "audio_only"}
        fetched = _operation(client, "download.fetch", inputs, "continuity-fetch")
        assert fetched["status"] == "succeeded", fetched
        assert fetched["result"]["media_description"] == result["selected_media"]
        temp = fetched["result"]["temporary_file"]
        assert temp["metadata"]["media_msg_id"] == selected.id
        assert temp["metadata"]["inspect_ref"] == result["inspect_ref"]
        assert temp["sha256"] == hashlib.sha256(telegram.payload).hexdigest()
        replayed = _operation(client, "download.fetch", inputs, "continuity-fetch")
        assert replayed["operation_id"] == fetched["operation_id"]
    assert telegram.clicks == clicks and telegram.reads == [selected.id] and telegram.downloads == 1


def test_fetch_rejects_conflicts_edits_and_expiry_without_reclicking(replay, tmp_path, monkeypatch):
    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, media, *_ = telegram.load("p2-quality")
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]
    app = create_app(tmp_path, TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        result = _inspect(client)["result"]
        body = {"inspect_ref": result["inspect_ref"], "operation_profile": "audio_only"}
        telegram.reads.clear()
        for field, value in {
            "search_operation_id": "another", "candidate_index": 2, "candidate_ref": "a" * 64,
            "search_msg_id": page.id + 1, "vmomo_quality": "SQ", "expected_album": "Other",
            "keywords": ["no such artist"],
        }.items():
            error = _operation(client, "download.fetch", {**body, field: value}, f"reject-{field}")["error"]
            assert error["code"] == "inspect_reference_conflict" and error["detail"]["field"] == field
        wrong_source = {**body, "inspect_ref": result["search_operation_id"]}
        assert _operation(client, "download.fetch", wrong_source, "wrong-source")["error"]["code"] == "resource_operation_type_mismatch"
        assert not telegram.reads
        for field, value in (("edit_date", "edited"), ("sender_id", 1001), ("out", True), ("message", "Changed")):
            changed = copy.copy(media)
            setattr(changed, field, value)
            telegram.messages[media.id] = changed
            assert _operation(client, "download.fetch", body, f"edit-{field}")["error"]["code"] == "stale_media"
        telegram.messages[media.id] = media
        media.document.id += 1
        assert _operation(client, "download.fetch", body, "changed-doc")["error"]["code"] == "stale_media"
        media.document.id -= 1
        media.media.ttl_seconds = 1
        assert _operation(client, "download.fetch", body, "self-destruct")["error"]["code"] == "resource_expired"
        telegram.messages.pop(media.id)
        assert _operation(client, "download.fetch", body, "deleted-doc")["error"]["code"] == "media_message_not_found"
        telegram.reads.clear()
        with app.state.store._connect() as db:
            db.execute("UPDATE operations SET payload_expires_at=0 WHERE id=?", (body["inspect_ref"],))
        assert _operation(client, "download.fetch", body, "expired-ref")["error"]["code"] == "resource_expired"
        assert not telegram.reads
    assert len(telegram.clicks) == 1 and telegram.downloads == 0


def test_message_expiring_during_transfer_is_not_staged(replay, tmp_path, monkeypatch):
    from datetime import datetime, timezone

    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, media, *_ = telegram.load("p2-quality")
    media.date = datetime.now(timezone.utc)
    media.ttl_period = 60
    media.file.size = len(telegram.payload)
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]
    clock = SimpleNamespace(now=media.date.timestamp(), monotonic=time.monotonic)
    clock.time = lambda: clock.now
    monkeypatch.setattr("musicops.vmomo.time", clock)

    async def expiring_transfer(*_args, **_kwargs):
        telegram.downloads += 1
        yield telegram.payload
        clock.now += 60

    monkeypatch.setattr(telegram, "iter_download", expiring_transfer)
    app = create_app(tmp_path, TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        result = _inspect(client)["result"]
        assert result["inspect_ref_expires_at"] == clock.now + 60
        failed = _operation(client, "download.fetch", {
            "operation_profile": "audio_only", "inspect_ref": result["inspect_ref"],
        }, "expired-during-transfer")
        assert failed["status"] == "failed" and failed["error"]["code"] == "resource_expired"
        with app.state.store._connect() as db:
            assert db.execute("SELECT COUNT(*) FROM temporary_files").fetchone()[0] == 0
    assert len(telegram.clicks) == telegram.downloads == 1
    assert not list((tmp_path / "temporary").iterdir())


def test_inspected_audio_composes_with_normalized_staging(replay, tmp_path, monkeypatch):
    from test_staged_import import _app, _audio_fixture, _metadata_fetch, _translated_lyrics

    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, media, *_ = telegram.load("p2-quality")
    page.message = page.message.replace("不潮不用花钱 - 林俊杰", "Canonical Song - Future", 1)
    media.message = "Album: Canonical--Album"
    audio = media.document.attributes[0]
    audio.title, audio.performer = "Canonical Song", "Future"
    path = tmp_path / "synthetic.flac"
    _audio_fixture(path)
    telegram.payload = path.read_bytes()
    media.file = SimpleNamespace(name=path.name, size=len(telegram.payload), mime_type="audio/flac")
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]
    app, library, metadata, _ = _app(tmp_path, cover=False, vmomo_client=provider)
    with TestClient(app) as client:
        inspection = _inspect(client, album="Canonical Album")
        inputs = {
            "inspect_ref": inspection["result"]["inspect_ref"],
            "metadata_operation_id": _metadata_fetch(client, metadata),
            "manifest_sha256": metadata.digest, "provider_track_id": "track-1",
        }
        for field, value, code in (
            ("manifest_sha256", "0" * 64, "manifest_sha256_mismatch"),
            ("provider_track_id", "missing", "manifest_track_identity_not_unique"),
        ):
            rejected = _operation(client, "download.fetch", {**inputs, field: value}, f"invalid-{field}")
            assert rejected["error"]["code"] == code
        assert telegram.downloads == 0
        fetched = _operation(client, "download.fetch", inputs, "fetch-normalized")
        assert fetched["status"] == "succeeded", fetched
        temporary = fetched["result"]["temporary_file"]
        staged = _operation(client, "library.import.prepare", {
            "download_ref": fetched["operation_id"], "lyrics": _translated_lyrics(app), "content_rating": "unknown",
        }, "stage-inspected-file")
        assert staged["status"] == "succeeded", staged
        binding = staged["result"]["staged_file"]["metadata"]
        assert binding["source_sha256"] == temporary["sha256"] == hashlib.sha256(telegram.payload).hexdigest()
        assert binding["source_temporary_file_id"] == temporary["temporary_file_id"]
        assert binding["manifest_sha256"] == metadata.digest
    assert len(telegram.clicks) == telegram.downloads == 1
    assert not list(library.iterdir())


def test_failed_inspection_is_not_reusable_and_does_not_rearm_guard(replay, tmp_path, monkeypatch):
    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, default, first, target, last = telegram.load("p2-quality")[4:10]
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, "SQ")] = [first, target, last]
    app = create_app(tmp_path, TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        failed = _inspect(client, "SQ")
        assert failed["error"]["code"] == "ambiguous_media" and not failed["error"]["retryable"]
        assert failed["error"]["detail"]["late_response_guard_seconds"] == 30
        assert "inspect_ref" not in failed["error"]["detail"]
        until = provider._unsettled_until
        blocked = _operation(client, "download.inspect", failed["input"], "blocked-inspect")
        assert blocked["error"]["code"] == "provider_settling" and blocked["error"]["retryable"]
        assert blocked["error"]["detail"]["blocked_before_io"]
        assert provider._unsettled_until == until
        rejected = _operation(client, "download.fetch", {
            "operation_profile": "audio_only", "inspect_ref": failed["operation_id"],
        }, "failed-reference")
        assert rejected["error"]["code"] == "resource_operation_not_succeeded"
    assert len(telegram.clicks) == 2 and telegram.downloads == 0


@pytest.mark.parametrize("use_inspection", [True, False])
def test_transfer_flood_stops_retries_and_blocks_search(replay, tmp_path, monkeypatch, use_inspection):
    from telethon.errors import FloodWaitError

    provider, telegram = replay
    monkeypatch.setattr(provider, "availability", lambda: ("available", ""))
    sent, page, media, *_ = telegram.load("p2-quality")
    telegram.on_search = [sent, page]
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]

    def rate_limited(*_args, **_kwargs):
        telegram.downloads += 1
        raise FloodWaitError(request=None, capture=50)

    monkeypatch.setattr(telegram, "iter_download", rate_limited)
    app = create_app(tmp_path, TOKEN, vmomo_client=provider)
    with TestClient(app) as client:
        if use_inspection:
            inputs = {"inspect_ref": _inspect(client)["result"]["inspect_ref"]}
        else:
            search = _operation(client, "download.search", {"query": QUERY}, "transfer-search")
            inputs = {
                "search_operation_id": search["operation_id"], "search_msg_id": page.id,
                "candidate_index": 1, "vmomo_quality": "default", "expected_album": "JJ陆",
            }
        result = _operation(client, "download.fetch", {"operation_profile": "audio_only", **inputs}, "limited-fetch")
        error = result["error"]
        assert error["code"] == "provider_rate_limited" and error["detail"]["retry_after_seconds"] == 50
        assert error["retryable"] is use_inspection
        assert telegram.downloads == len(telegram.clicks) == 1
        assert provider.search(QUERY)["error"] == "provider_rate_limited" and telegram.sent == [QUERY]

@pytest.mark.parametrize("album,marker,error", [
    ("夜的钢琴曲--石进原创钢琴曲14首", "", ""),
    ("夜的钢琴曲 — 石进原创钢琴曲14首", " [Explicit]", ""),
    ("", "", ""),
    ("夜的钢琴曲 石进原创钢琴曲15首", "", "media_album_mismatch"),
    ("夜的钢琴曲 石进原创钢琴曲14首", " (Clean)", "media_content_version_conflict"),
])
def test_album_and_version_attribution(replay, album, marker, error):
    provider, telegram = replay
    _, page, media, *_ = telegram.load("p2-quality")
    page.message = page.message.replace("不潮不用花钱 - 林俊杰", "雨葵 (Explicit) - 石进", 1)
    audio = media.document.attributes[0]
    audio.title, audio.performer = "雨葵" + marker, "石进"
    media.message = "Album: " + album if album else ""
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]
    result = observe(provider, page, album="夜的钢琴曲 石进原创钢琴曲14首")
    assert result.get("error", "") == error, result
    row = result["default_media_candidates"][0]
    assert row["content_version"]["status"] == (
        "conflict" if "Clean" in marker else "match" if marker else "missing"
    )
    if error:
        assert "selected_media" not in result and result["late_response_guard_seconds"] == 30
    else:
        assert result["selected_media"] == row
        assert row["album_matches"] is (True if album else None)


def test_missing_album_cannot_replace_direct_association(replay):
    provider, telegram = replay
    _, page, media, *_ = telegram.load("p2-quality")
    media.message = ""
    media.reply_to_msg_id = None
    evidence, selected, error = provider._media_evidence(
        [media], page, binding(provider, page), "", need_album_or_direct=True,
    )
    assert selected is None and error == "ambiguous_media"
    assert evidence[0]["direct_association_required"]

def test_quality_change_cannot_reverse_default_marker(replay):
    provider, telegram = replay
    _, page, default, alternate, *_ = telegram.load("p2-quality")
    default.document.attributes[0].title += " (Explicit)"
    alternate.document.attributes[0].title += " [Clean]"
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [default]
    telegram.on_click[(default.id, "HQ")] = [alternate]
    result = observe(provider, page, "HQ")
    assert result["error"] == "media_content_version_conflict"
    assert result["quality_media_candidates"][0]["content_version"]["source"] == "default_media"
    assert "selected_media" not in result


def test_shared_page_reply_does_not_prove_expected_album(replay):
    provider, telegram = replay
    _, _, page, media, *_ = telegram.load("p1-candidates")
    candidate = binding(provider, page)
    assert candidate["same_name_indexes"]
    media.message = ""
    media.reply_to_msg_id = page.id
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]
    assert observe(provider, page)["error"] == "media_album_unconfirmed"

def test_yukui_unique_unmarked_recording(replay):
    provider, telegram = replay
    _, page, media, *_ = telegram.load("p2-quality")
    page.message = page.message.replace("不潮不用花钱 - 林俊杰", "雨葵 - 石进", 1)
    audio = media.document.attributes[0]
    audio.title, audio.performer = "雨葵", "石进"
    media.message = "Album: 夜的钢琴曲--石进原创钢琴曲14首"
    telegram.messages[page.id] = page
    telegram.on_click[(page.id, page.buttons[0][0].text)] = [media]
    result = observe(provider, page, album="夜的钢琴曲 石进原创钢琴曲14首")
    assert result["selected_media"]["album_evidence"]["status"] == "equivalent_display_variant"
    assert result["media_msg_id"] == media.id
