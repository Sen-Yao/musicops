# Action Contract

## Envelope

```json
{
  "action": "audio.transcribe",
  "input": {
    "file_path": "Artist/Album/Song.flac",
    "start_seconds": 31.5,
    "end_seconds": 38.0,
    "quality": "balanced"
  },
  "request_id": "stt-song-window-001"
}
```

Submit it with `POST /operations` and poll
`GET /operations/{operation_id}` until `succeeded`, `failed`,
`uncertain`, or `cancelled`. Use `?full=true` only when a large result is
needed. The authoritative catalog is `GET /actions`; use
`GET /actions?name=library.search&full=true` for one input schema.

Every authenticated request uses:

```http
Authorization: Bearer <token>
```

No request accepts an uploaded file. `file_path` and temporary-file IDs are
resolved inside MusicOps on Yggdrasil.

## Catalog

| Area | Actions |
|---|---|
| Library read | `library.search`, `library.read`, `library.album_diagnose`, `library.album_metadata_audit` |
| Library mutation | `library.import`, `library.add`, `library.update_metadata`, `library.update_lyrics`, `library.update_cover`, `library.move`, `library.delete` |
| Download | `download.search`, `download.inspect`, `download.fetch` |
| Canonical metadata | `metadata.search`, `metadata.fetch` |
| Lyrics/language | `lyrics.search`, `lyrics.fetch`, `lyrics.translate`, `lyrics.resolve_masks` |
| Audio | `audio.transcribe` |
| Navidrome | `navidrome.search`, `navidrome.verify`, `navidrome.refresh` |
| Temporary files | `temporary.inspect`, `temporary.delete`, `library.import.prepare` |

Mutation actions follow the live execution policy: `personal_auto` persists a
server mutation snapshot and returns an operation; `strict` returns an approval
preview. The approval workflow is documented in [approval.md](approval.md).

Each descriptor includes an input `schema_digest`, a static
`contract_digest`, availability, risk, and a confirmation policy. The policy
is `none`, `explicit_intent_sufficient`, or
`explicit_preview_approval`. Configured processor actions identify their
data-handling boundary.

### Ordinary discovery and direct selection

Use one ordinary music search, `navidrome.search` with `query` (title, artist,
album, or partial keywords). It returns Navidrome candidates without a physical
tag scan, including e.g. Explicit suffix variants. The provider controls
recall and order; typo tolerance is not guaranteed. Refine a query only when
the candidates are insufficient. A miss describes the index, not every disk file.

Choose a returned song ID. Use the indexed properties for routine questions
when labeled as index evidence; use `library.read` with `source` (the search
Operation ID and member ID) for live data such as lyrics. Do not repeat an
exact search or locate the file first.

For explicit edits to metadata, lyrics or cover, each patch/item can use:

```json
{
  "target": {"operation_id": "op_search", "member": "returned-song-id"},
  "fields": {"album": "Example Album"}
}
```

This is an item for `library.update_metadata`. For lyrics or cover supply
the respective existing payload instead of `fields`. The server verifies
the retained member, pins a live relative path and hash in the approval
preview, then uses that fixed path for resource locking and execution.
No automatic re-search or rebinding occurs at approval/execution. Existing
`file_path` inputs remain supported; supply exactly one selector.
Permanent deletion and moves still require confirmed explicit paths.

`navidrome.search` returns index evidence with `path_kind: "index_record"`.
Indexed paths can be stale. The result rows provide `bitRate` in kbps,
`samplingRate` in Hz, `bitDepth` in bits per sample, `suffix`, `size` in bytes,
`duration` in seconds, and `path`. Unavailable audio properties are null.
Audio filtering, bitrate sorting and album-ID lookup remain available.
Legacy title/artist/album fields still impose exact normalized equality,
but are deprecated in ordinary discovery and omitted from compact contracts.

`library.search` is a specialist physical-file investigation, not a second
ordinary search. Its legacy path and index-ID locators remain compatible in the
full contract; use `library.read` for an already selected song or path. For
intentional bounded physical lookup use `scope: "locate"` with title and artist.
Use `scope: "complete"` and `match_mode: "all"` for deliberate tag audits.
Never automatically escalate a routine index miss into a complete scan.
A physical absence decision requires `search_exhaustive: true` with no
warning or partial scan state.

The start topic provides a quick read-only submission/observation contract
and a combined search/read compact link. The full execution topic remains
authoritative for writes, approvals and recovery.

### Lyrics source lookup

LRCLIB, NetEase Cloud Music and QQ Music are the built-in technical sources for
`lyrics.search` and `lyrics.fetch`. Search using the known title, artist and
album, select a returned candidate, then fetch with its `search_operation_id` and
`candidate_ref`. Source aliases distinguish providers without requiring provider-specific routing. The existing provider and provider_id input pair remains supported for legacy clients; truthful source provenance is retained. The succeeded `lyrics.fetch` Operation ID is the resource
reference for a later lyrics update. Provider availability and returned
content do not establish permission to reuse lyrics or translations. Follow
the applicable content rights and the live write contract before any update.

`library.read` with `include: ["audio"]` uses a confirmed MusicOps file path
and returns `audio.evidence_source: "live_file"`, `bitrate_bps`,
`sample_rate_hz`, `bit_depth`, and `bitrate_mode` when the file exists.
Unknown properties are null. An absent path returns `exists: false`.

## Vmomo candidate evidence

Vmomo is the sole audio acquisition provider. Public release information
can support identity comparisons. A provider failure leaves availability
unknown.

Start with `download.search` and a `query`. The result includes the current
page version, candidate references and paging availability. To navigate one
page, use `download.search` with `page.search_operation_id` and
`page.direction`. Use the resulting operation and candidate reference.
An in-place edit can invalidate the old page or candidate binding.

Use `download.inspect` with `search_operation_id` and `candidate_ref` for
a comparison that requires no audio transfer. The first click may cause
Vmomo to send an audio document. An explicit quality request can trigger
one additional click on an observed control. Inspection records description
and attribution evidence, including candidates from an ambiguous batch.
Declared duration and file size can yield an estimated average data rate.
Actual encoding, sample rate and bit depth require file verification.

The default observation describes default media. HQ, SQ, or Hi-Res evidence
requires inspecting that exact displayed control. A search result or an
unattributed button does not prove tier availability. `ambiguous_media` means
the current candidate or returned media could not be attributed confidently.
It does not invalidate other identity-supported candidates or songs.
Navidrome results describe indexed state, while `library.read` inspects the
current file.

When the selected media is acceptable, pass its `inspect_ref` to
`download.fetch`. For example, the audio-only input is
`{"operation_profile":"audio_only","inspect_ref":"<inspect operation ID>"}`.
For normalized staging, send the reference with `metadata_operation_id`,
`manifest_sha256` and `provider_track_id`. The reference binds the original
search snapshot, candidate and exact selected tier. Conflicting selectors,
album constraints and keywords fail before transfer. An observed button on
default media cannot authorize a different tier.

`inspect_ref_expires_at` is an upper bound in Unix seconds, limited by
both Operation payloads and any known message expiry. Each transfer reads
the selected message again. A renewed transport reference is valid when the
message version matches. Edits, document replacement, deletion and expiry
require fresh evidence. Expiry during transfer discards the partial file. The server never reclicks on reference failure.
Older observations without a version require fresh inspection.

Without a reference, provide `candidate_index`, `vmomo_quality` and a trusted
search binding to request new media. Legacy first-page `audio_only` inputs
can recover a recent versioned search by message ID. Later pages require
the explicit search Operation and candidate reference.

After an unresolved media click, the shared client defers new media clicks
for 30 seconds. `provider_settling` leaves search and reference transfers
available. Telegram wait errors yield `provider_rate_limited` across all
Vmomo calls. These timers are local to the running client. Read
`error.detail.retry_after_seconds` for the longer applicable wait.
`blocked_before_io=true` indicates a refusal without a new interaction or
timer extension. Review any earlier clicked failure before choosing further
work. A new attempt requires a new request ID. Reuse the original ID only
for transport recovery.

## Normalized Import

The normal import path is:

1. Start with ordinary `navidrome.search` using `query` (title and/or artist).
   Reuse its selected member; read the live file only when that evidence matters.
   An index miss leaves physical presence unknown. Reserve `scope=complete`
   tag scans for deliberate audits.
2. Select one canonical release with `metadata.search` and `metadata.fetch`
   only when acquisition remains necessary.
3. Use `download.search` and select a recording. Prefer `inspect_ref` from
   an accepted `download.inspect` when available. Otherwise supply the current
   candidate binding and quality. Both routes to `download.fetch` require the
   canonical metadata operation, manifest digest and track ID for normalized import.
4. Resolve content rating and best-effort lyrics/translation/cover evidence.
5. Call `library.import.prepare` with the successful `download.fetch` Operation
   ID as `download_ref` to create one normalized staged artifact. The download
   result exposes the file ID as `temporary_file.temporary_file_id`. The server
   revalidates the temporary file and its manifest binding. The four explicit
   binding fields remain supported for callers that supply them directly.
6. Submit `library.import` with `staged_file_id` from
   `staged_file.temporary_file_id`. The server binds the path and digest in
   the preview. Legacy `target_file_path` and `manifest_sha256` are optional
   assertions. Review the exact artifact when the policy requires approval.
7. Inspect the publication read-back. Run `navidrome.verify` with
   `expected_present: true` when playback visibility is requested or when
   troubleshooting indexing.

The library write is complete after its file and managed metadata read-back
passes. Navidrome visibility may lag; do not repeat the import just because
indexing is delayed.

For `navidrome.verify`, an explicit `query` controls candidate retrieval.
Otherwise an available `expected_metadata.title` is used, with the file path
as the fallback for `exact_path`. Exact-path verification still requires the
reported path or its configured library-relative mapping to match. Inspect
`path_reason` for `no_candidates`, `index_root_unmapped` (with the unmapped
candidate count), or `path_mismatch`. A bounded query with no candidates only
describes that search result. Use `library.read` for live file evidence.

The target filename and metadata are server-derived. Existing different bytes
produce `replacement_decision_required`; MusicOps never overwrites or adds a
numeric suffix. Staged artifacts expire after 30 days and downloaded temporary
audio after seven days. `library.add` is an explicit audio-only legacy path.

The selected search candidate's comparison with canonical metadata remains
advisory and is recorded through import review. To transfer the file, MusicOps
also verifies media attribution against that candidate. Compare any declared
album with `expected_album` or the canonical album. Spacing and repeated
dash separators can be equivalent. Missing albums provide no evidence for
disambiguation. For same-name candidates an expected album must be
confirmed, even on a reply to the search page. Without an album match,
tier changes need direct association. Competing messages still count.

A missing title marker carries no Clean or Explicit claim. Opposite candidate
and document markers block selection. A Vmomo candidate marked `(Explicit)`
or `[Explicit]` supports `explicit` unless contradicted. A contrary canonical
marker disables this default. Use `unknown` for uncertainty or provide
`content_rating_stt_operation_id` for this file and a reason explaining the
positive evidence. A missing word alone cannot prove censorship.

Candidate binding, manifest and file hashes, target
collision checks, and the configured execution policy remain mandatory.

## Lyrics And Metadata

Provider results are candidates, not identity proof. Agent-generated lyrics
translations must bind the canonical source operation and its SHA-256, plus
identity evidence, to the exact target. MusicOps assembles bilingual LRC
deterministically from ordered translation entries. For authorized material, `lyrics.translate` now calls an owner-configured model and applies the same full owner preferences. Submit through the live-supported `library.import.prepare`
or `library.update_lyrics` contract. The write follows the live execution policy.

Canonical metadata comes from a succeeded metadata operation, not filenames,
model knowledge, or a mixture of releases. Update only fields in the approved
preview. For masked lyrics, resolve every remaining mask through the documented
`lyrics.resolve_masks` contract before translation or write-back.

`library.album_metadata_audit` scans audio files directly and reports
`scan_status`, counts, relative paths, readable metadata, read failures, and
files skipped by a scan budget or interruption. An absent, empty, or
whitespace-only `album` value is missing. Provider lookups are evidence-bound
candidate suggestions; ambiguous or insufficient matches remain
`needs_manual_review`. The audit never writes library files. Any write must go
through `library.update_metadata` and its existing approval preview.

## Projection And Failure Semantics

Default operation responses summarize large lyrics, images, transcripts, and raw
provider payloads. Full values are available only through an authenticated
`?full=true` request and follow ledger retention rules. Secrets, credentials,
and authenticated URLs never appear in input or output.

- `failed`: no uncertain side effect remains.
- `uncertain`: a non-repeatable action may have side effects; inspect the
  original operation and do not blindly resubmit.
- `partial_success`: item results contain both successes and failures.
- `stale_approval`: create and review a new preview.
- `published_pending_visibility`: the library write passed readback but
  Navidrome visibility is not yet proven.

After a successful library mutation, inspect read-back facts and verify
Navidrome visibility. Deletion uses `expected_present: false` and is
permanent.


### Best-effort preparation and compatibility

Text identity disagreements, unknown content rating without STT, untranslated
original lyrics, skipped lyrics candidates, unresolved masks, missing optional
metadata, skipped supplemental sources, and rejected optional cover data produce
structured warnings. Preparation and import review retain those warnings. Invalid
cover bytes are omitted; incompatible supplemental releases are never merged.
Essential title/artist and provider binding, hashes, quality evidence, file
confinement, collision checks and exact readback remain enforced.

`MUSICOPS_MUTATION_MODE=personal_auto` automatically executes every requested
library mutation, including add, normalized import, metadata, lyrics, cover,
move and delete. Each operation persists its server-generated mutation snapshot
and retains hash/staleness checks and readback. `strict` requires exact preview
approval for those same actions. The live catalog reports the effective policy;
read-only, download and preparation actions remain asynchronous in both modes.
Stable request retries return the original operation and snapshot, including
after a source has been consumed or a file moved/deleted. Lyric requests may omit the payload hash; the server derives it and still
verifies exact readback. Explicitly supplied incorrect hashes remain rejected.
Translation prompt `gateway_v15` preserves unresolved masks without guessing.

### Owner-private ChatGPT access (optional)

An independent bearer may be enabled with `MUSICOPS_CHATGPT_TOKEN_SHA256`,
the SHA-256 of a separately generated 32-byte lowercase-hex token. The raw
token belongs only in the private connector's server-side secret store.
Unset or rotate the digest to revoke it; the existing API token is unchanged.
The credential represents the same trusted owner and can access all existing
protected business endpoints, including discovery, the 27 Actions, Operation
observation/cancellation and Approval read/execute. It does not add new admin
endpoints, roles, tables, approval modes, or namespaces. The normal live
mutation policy, explicit user intent, strict previews, resource binding and
readback rules still apply. Never expose this credential to the browser/model
or make the connector public. This does not grant permission to reuse third-party
content. The connector should use live contracts and preserve idempotency.

### Configured lyrics translation

`GET /protocol?topic=translation` lists enabled model IDs, default and full owner preferences.
Configure `MUSICOPS_TRANSLATION_BASE_URL`, `MUSICOPS_TRANSLATION_API_KEY`,
`MUSICOPS_TRANSLATION_MODELS` (comma-separated), `MUSICOPS_TRANSLATION_DEFAULT_MODEL`
and, only for appropriately authorized catalogue content,
`MUSICOPS_TRANSLATION_ALLOWED_LYRIC_PROVIDERS` on the server. No configuration
values containing secrets are exposed in discovery. The optional action is
unavailable when configuration is absent or invalid; no other action depends
on the translation service. HTTPS is required except for loopback testing.
Use the existing secret provisioning and DockerMan mechanisms.

Submit `lyrics.translate` with `source_operation_id` from a succeeded `lyrics.fetch`,
`lyrics.resolve_masks` or `library.read` (request both metadata and lyrics_text).
Only process material you are permitted to send to the external processor.
Select `model` from the configured list or omit it. The canonical digest may be
provided as an optional additional check. The external model receives the owner
preferences, identity, provenance and ordered lyric records. No automatic fallback
model or retry occurs on a refusal; the operator must respect it. A bounded
response must have one translation string per timestamped record. The existing
assembler retains timestamps and source text apart from its existing explicit
credit-marker rule. Semantic accuracy still requires an appropriate review.
Plain unsynchronized lyrics are not supported by this translation action.

A succeeded translation Operation returns the canonical and bilingual LRC,
digests, model and preference digest. Use `lyrics_source` with
`{"type": "lyrics_translation", "operation_id": "op_example_translation"}`
in `library.update_lyrics` or `library.import.prepare`. The server validates the
source, rebuilds the bilingual text and verifies target identity; the existing
publication policy still applies. Translation alone does not change the library.
The old provider translation and agent-assembled translation paths remain
compatible. Source records follow ordinary Ledger retention.
