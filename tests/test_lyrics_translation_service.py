from __future__ import annotations

import hashlib
import json
import subprocess
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from musicops.api import create_app
from musicops.library import LibraryInspector
from musicops.lyrics_translation import LyricsTranslator, TranslationConfig, TranslationError
from musicops.topics import PREFERENCES
from conftest import TOKEN, HEADERS, FakeLibrary, FakeNavidrome, submit, approve, wait_for_operation

CANONICAL = '[ar:Fixture Artist]\n[00:01.00]A little lantern\n[00:02.00]静静等候\n[00:03.00]\n[00:04.00][00:05.00]A little lantern\n'
LINES = ['小小的灯笼', '静静等候', '', '小小的灯笼']
BILINGUAL = '[ar:Fixture Artist]\n[00:01.00]A little lantern\n[00:01.00]小小的灯笼\n[00:02.00]静静等候\n[00:02.00]静静等候\n[00:03.00]\n[00:04.00][00:05.00]A little lantern\n[00:04.00][00:05.00]小小的灯笼\n'
IDENTITY = {'title': 'One', 'artist': 'Artist', 'album': 'Album'}
PROVENANCE = {'kind': 'catalogue', 'provider': 'lrclib', 'provider_id': 'fixture'}


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def config(**kwargs):
    return TranslationConfig(**({'base_url': 'https://example.invalid/v1', 'api_key': 'fixture-key',
                                 'models': ('fast-fixture', 'strong-fixture'), 'default_model': 'fast-fixture',
                                 'allowed_lyric_providers': frozenset({'lrclib'})} | kwargs))


def response(lines=LINES, *, reason='stop', refusal=None):
    return httpx.Response(200, json={'model': 'fixture-reported', 'choices': [{'finish_reason': reason,
        'message': {'content': json.dumps({'translated_lines': lines}, ensure_ascii=False), 'refusal': refusal}}]})


def translator(calls, *, lines=LINES, cfg=None):
    def handler(request):
        assert str(request.url) == 'https://example.invalid/v1/chat/completions'
        assert request.headers['Authorization'] == 'Bearer fixture-key'
        body = json.loads(request.content)
        assert PREFERENCES['translation'] in body['messages'][0]['content']
        assert body['stream'] is False
        assert json.loads(body['messages'][1]['content'])['records'] == ['A little lantern', '静静等候', '', 'A little lantern']
        calls.append(body)
        return response(lines)
    return LyricsTranslator(cfg or config(), transport=httpx.MockTransport(handler))


class Source:
    def __init__(self, identity=IDENTITY):
        self.identity = identity
        self.fetches = []

    def search(self, **kwargs):
        return {'ok': True, 'candidates': [{'provider': 'lrclib', 'provider_id': 'fixture', **self.identity, 'duration_seconds': 3}], 'warnings': []}

    def fetch(self, **kwargs):
        self.fetches.append(kwargs)
        return {'ok': True, 'canonical_lrc': CANONICAL, 'canonical_lrc_sha256': digest(CANONICAL), 'identity': self.identity, **kwargs}


def run(client, action, data, rid):
    submitted = submit(client, action, data, rid)
    assert submitted.status_code in (200, 202), submitted.text
    return wait_for_operation(client, submitted.json()['operation']['operation_id'])


def fetch(client, rid='fixture'):
    search = run(client, 'lyrics.search', {'title': 'One', 'artist': 'Artist'}, rid+'-search')
    candidate = search['result']['candidates'][0]
    assert candidate['source_alias'] == 'A'
    fetched = run(client, 'lyrics.fetch', {'search_operation_id': search['operation_id'], 'candidate_ref': candidate['candidate_ref']}, rid+'-fetch')
    assert fetched['status'] == 'succeeded', fetched
    assert fetched['result']['canonical_lrc'] == CANONICAL
    return search, fetched


def test_config_model_discovery_and_defaults(tmp_path):
    calls = []
    app = create_app(tmp_path, TOKEN, lyrics_translator=translator(calls), lyrics_provider=Source())
    with TestClient(app) as client:
        assert client.get('/protocol?topic=translation').status_code == 401
        topic = client.get('/protocol?topic=translation', headers=HEADERS).json()
        assert topic['owner_preferences'] == PREFERENCES['translation']
        assert topic['translation_service'] == {'available': True, 'models': ['fast-fixture', 'strong-fixture'], 'default_model': 'fast-fixture'}
        assert 'fixture-key' not in json.dumps(topic) and 'example.invalid' not in json.dumps(topic)
        _, fetched = fetch(client)
        data = {'source_operation_id': fetched['operation_id'], 'model': 'strong-fixture'}
        translated = run(client, 'lyrics.translate', data, 'translation-strong')
        assert translated['status'] == 'succeeded', translated
        result = translated['result']
        assert result['bilingual_lrc'] == BILINGUAL and result['bilingual_lrc_sha256'] == digest(BILINGUAL)
        assert result['canonical_lrc'] == CANONICAL and result['preferences_sha256'] == digest(PREFERENCES['translation'])
        assert calls[0]['model'] == 'strong-fixture'
        assert json.loads(calls[0]['messages'][1]['content'])['provenance']['provider'] == 'lrclib'
        assert run(client, 'lyrics.translate', data, 'translation-strong')['operation_id'] == translated['operation_id']
        assert len(calls) == 1
        assert run(client, 'lyrics.translate', {'source_operation_id': fetched['operation_id']}, 'translation-default')['status'] == 'succeeded'
        assert calls[-1]['model'] == 'fast-fixture'
        wrong = run(client, 'lyrics.translate', {**data, 'model': 'unknown'}, 'translation-invalid-model')
        assert wrong['error']['code'] == 'translation_model_not_allowed' and len(calls) == 2


def test_candidate_binding_and_legacy_replay(tmp_path):
    provider = Source()
    app = create_app(tmp_path, TOKEN, lyrics_provider=provider)
    with TestClient(app) as client:
        first, fetched = fetch(client)
        second = run(client, 'lyrics.search', {'title': 'One'}, 'second-search')
        bad = run(client, 'lyrics.fetch', {'search_operation_id': second['operation_id'], 'candidate_ref': first['result']['candidates'][0]['candidate_ref']}, 'cross-search-fetch')
        assert bad['error']['code'] == 'lyrics_candidate_ref_invalid'
        assert len(provider.fetches) == 1
        # A legacy request saved before the schema change must replay unchanged.
        old, _ = app.state.store.create_operation(action='lyrics.fetch', input={'provider': 'lrclib', 'provider_id': 'fixture'}, request_id='legacy-fetch')
        app.state.store.finish(old.id, status='succeeded', result={'canonical_lrc': CANONICAL})
        replay = submit(client, 'lyrics.fetch', {'provider': 'lrclib', 'provider_id': 'fixture'}, 'legacy-fetch')
        assert replay.json()['operation']['operation_id'] == old.id
        assert len(provider.fetches) == 1
        assert submit(client, 'lyrics.fetch', {'provider': 'lrclib', 'provider_id': 'fixture', 'candidate_ref': 'x'}, 'mixed-binding').status_code == 422


@pytest.mark.parametrize('suffix', ['mp3', 'flac'])
@pytest.mark.parametrize('mode', ['strict', 'personal_auto'])
def test_actual_file_write_after_translation(tmp_path, suffix, mode):
    music = tmp_path/'music'; music.mkdir()
    path = music/f'One.{suffix}'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=frequency=440:duration=0.2',
                    '-metadata', 'title=One', '-metadata', 'artist=Artist', '-metadata', 'album=Album', str(path)], check=True)
    before = path.read_bytes()
    calls = []
    app = create_app(tmp_path/'data', TOKEN, library_inspector=LibraryInspector(music), lyrics_provider=Source(),
                     lyrics_translator=translator(calls), mutation_mode=mode)
    with TestClient(app) as client:
        _, fetched = fetch(client)
        translated = run(client, 'lyrics.translate', {'source_operation_id': fetched['operation_id']}, 'translate-file')
        assert translated['status'] == 'succeeded', translated
        assert path.read_bytes() == before
        source = {'type': 'lyrics_translation', 'operation_id': translated['operation_id']}
        submitted = submit(client, 'library.update_lyrics', {'items': [{'file_path': path.name, 'lyrics_source': source}]}, 'write-fixture')
        assert submitted.status_code in (200, 202), submitted.text
        if mode == 'strict':
            approval = submitted.json()['approval']
            assert path.read_bytes() == before
            review = client.get(approval['review_path'], headers=HEADERS)
            assert review.status_code == 200 and '小小的灯笼' in review.text
            result = approve(client, approval['approval_id'], 'approve-fixture')
        else:
            result = wait_for_operation(client, submitted.json()['operation']['operation_id'])
        assert result['status'] == 'succeeded', result
        evidence = run(client, 'library.read', {'file_path': path.name, 'include': ['lyrics_text', 'metadata']}, 'read-back-file')
        assert evidence['result']['lyrics']['text'] == BILINGUAL
        exact, _, _ = app.state.action_context.library_inspector.embedded_lyrics_resource(path.name, None, digest(BILINGUAL))
        assert exact == BILINGUAL
        assert evidence['result']['metadata']['title'] == 'One'
        subprocess.run(['ffmpeg','-v','error','-i',str(path),'-f','null','-'],check=True)


def test_identity_and_digest_fail_before_write_or_external_io(tmp_path):
    calls = []
    library = FakeLibrary()
    app = create_app(tmp_path, TOKEN, library_inspector=library, lyrics_provider=Source(), lyrics_translator=translator(calls), mutation_mode='strict')
    with TestClient(app) as client:
        _, fetched = fetch(client)
        data = {'source_operation_id': fetched['operation_id']}
        wrong = run(client, 'lyrics.translate', {**data, 'source_sha256': '0'*64}, 'translate-bad-hash')
        assert wrong['error']['code'] == 'canonical_sha256_mismatch' and not calls
        result = run(client, 'lyrics.translate', data, 'translate-ok')
        assert result['status'] == 'succeeded', result
        body = {'items': [{'file_path': 'Artist/Album/Two.flac', 'lyrics_source': {'type': 'lyrics_translation', 'operation_id': result['operation_id']}}]}
        invalid = submit(client, 'library.update_lyrics', body, 'wrong-target')
        assert invalid.status_code == 422 and invalid.json()['detail'] == 'lyrics_identity_unconfirmed'
        # A retained result whose hash or source changed cannot become an approval.
        with app.state.store._connect() as conn:
            conn.execute('UPDATE operations SET payload_expires_at = ? WHERE id = ?', (time.time()-1, result['operation_id']))
        body['items'][0]['file_path'] = 'Artist/Album/One.flac'
        invalid = submit(client, 'library.update_lyrics', body, 'expired-translation')
        assert invalid.status_code == 422 and invalid.json()['detail'] == 'resource_expired'
        assert library.files['Artist/Album/One.flac']['lyrics'] == '[00:01.00]original line'


@pytest.mark.parametrize('reply,code', [
    (lambda: response(['only one']), 'translated_line_count_mismatch'),
    (lambda: response(['有\n换行', LINES[1], '', LINES[3]]), 'translation_line_invalid'),
    (lambda: response(['[00:01.00]另一个时间', *LINES[1:]]), 'translation_line_invalid'),
    (lambda: response([LINES[0], LINES[1], 'not blank', LINES[3]]), 'translation_blank_record_mismatch'),
    (lambda: response(reason='length'), 'translation_upstream_incomplete'),
    (lambda: response(reason='content_filter'), 'translation_upstream_refused'),
    (lambda: response(refusal='cannot process'), 'translation_upstream_refused'),
    (lambda: httpx.Response(401, text='private diagnostic fixture-key'), 'translation_upstream_http_401'),
    (lambda: httpx.Response(302, headers={'location': 'https://other.invalid/'}), 'translation_upstream_http_302'),
    (lambda: httpx.Response(200, text='not JSON'), 'translation_response_invalid'),
])
def test_upstream_errors_are_terminal(reply, code):
    calls = []
    def handler(request):
        calls.append(request)
        return reply()
    t = LyricsTranslator(config(), transport=httpx.MockTransport(handler))
    with pytest.raises(TranslationError, match=code):
        t.translate(canonical_lrc=CANONICAL, canonical_sha256=digest(CANONICAL), identity=IDENTITY, provenance=PROVENANCE)
    assert len(calls) == 1


def test_disabled_source_and_unconfigured_service_fail_closed(tmp_path):
    calls = []
    t = translator(calls, cfg=config(allowed_lyric_providers=frozenset()))
    with pytest.raises(TranslationError, match='translation_source_not_enabled'):
        t.translate(canonical_lrc=CANONICAL, canonical_sha256=digest(CANONICAL), identity=IDENTITY, provenance=PROVENANCE)
    assert not calls
    assert not config(base_url='http://example.invalid').configured()
    assert not config(base_url='https://user:password@example.invalid').configured()
    assert not config(default_model='not-allowed').configured()
    app = create_app(tmp_path, TOKEN, lyrics_translator=LyricsTranslator(TranslationConfig()))
    with TestClient(app) as client:
        assert submit(client, 'lyrics.translate', {'source_operation_id': 'op_fixture'}, 'disabled-translation').status_code == 503
        assert app.state.store.list_operations() == []


def test_translation_from_existing_lyrics_read(tmp_path):
    library = FakeLibrary()
    library.files['Artist/Album/One.flac']['lyrics'] = CANONICAL
    calls = []
    app = create_app(tmp_path, TOKEN, library_inspector=library, lyrics_translator=translator(calls))
    with TestClient(app) as client:
        read = run(client, 'library.read', {'file_path': 'Artist/Album/One.flac', 'include': ['metadata', 'lyrics_text']}, 'read-local-lyrics')
        translated = run(client, 'lyrics.translate', {'source_operation_id': read['operation_id']}, 'translate-local-lyrics')
        assert translated['status'] == 'succeeded', translated
        assert translated['result']['provenance']['kind'] == 'library_file'
        assert translated['result']['bilingual_lrc'] == BILINGUAL


def test_translation_resource_in_staged_import(tmp_path):
    from test_staged_import import _app, _seed_download, _metadata_fetch
    app, library_root, metadata, _ = _app(tmp_path, cover=False)
    app.state.action_context.lyrics_provider = Source({'title':'Canonical Song', 'artist':'Future', 'album':'Canonical Album'})
    app.state.action_context.lyrics_translator = translator([])
    with TestClient(app) as client:
        _, fetched = fetch(client)
        translated = run(client, 'lyrics.translate', {'source_operation_id': fetched['operation_id']}, 'translate-for-staging')
        assert translated['status'] == 'succeeded', translated
        source_id = _seed_download(app, explicit=True)
        metadata_id = _metadata_fetch(client, metadata)
        prepared = run(client, 'library.import.prepare', {'temporary_file_id': source_id, 'metadata_operation_id': metadata_id,
            'manifest_sha256': metadata.digest, 'provider_track_id': 'track-1', 'content_rating': 'explicit',
            'lyrics_source': {'type':'lyrics_translation','operation_id': translated['operation_id']}}, 'prepare-translated-fixture')
        assert prepared['status'] == 'succeeded', prepared
        record = app.state.store.get_temporary_file(prepared['result']['staged_file']['temporary_file_id'])
        from mutagen.flac import FLAC
        assert FLAC(record.path)['lyrics'][0] == BILINGUAL
        assert not list(library_root.iterdir())


def test_upstream_response_cannot_drop_mixed_chinese_spans():
    calls = []
    t = translator(calls, lines=[LINES[0], '另一个意思', '', LINES[3]])
    with pytest.raises(TranslationError, match='translation_required_source_span_missing'):
        t.translate(canonical_lrc=CANONICAL, canonical_sha256=digest(CANONICAL), identity=IDENTITY, provenance=PROVENANCE)


def test_legacy_fetch_still_works_with_new_candidate_contract(tmp_path):
    provider = Source()
    app = create_app(tmp_path, TOKEN, lyrics_provider=provider, lyrics_translator=translator([]))
    with TestClient(app) as client:
        op = run(client, 'lyrics.fetch', {'provider':'lrclib','provider_id':'fixture'}, 'legacy-live-fetch')
        assert op['status'] == 'succeeded'
        result = run(client, 'lyrics.translate', {'source_operation_id':op['operation_id']}, 'legacy-live-translate')
        assert result['status'] == 'succeeded', result


def test_source_selection_conflict_rejected(tmp_path):
    class ChangedSource(Source):
        def fetch(self, **kwargs):
            return {**super().fetch(**kwargs), 'identity': {'title':'Different', 'artist':'Artist'}}
    app = create_app(tmp_path, TOKEN, lyrics_provider=ChangedSource())
    with TestClient(app) as client:
        search = run(client, 'lyrics.search', {'title':'One'}, 'changed-identity-search')
        result = run(client, 'lyrics.fetch', {'search_operation_id':search['operation_id'],
            'candidate_ref':search['result']['candidates'][0]['candidate_ref']}, 'changed-identity-fetch')
        assert result['status'] == 'failed' and result['error']['code'] == 'lyrics_candidate_identity_conflict'
