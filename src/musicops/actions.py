from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
from pathlib import Path
import re
import shutil
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from musicops.identity import (
    album_key, artist_identity_compatible, compare_track_identities, compare_versions,
    identity_compatible as _identity_compatible, title_parts,
)
from musicops.library import LibraryInspector
from musicops.lyrics_provider import LyricsProviderClient
from musicops.lyrics_translation import LyricsTranslator, TranslationError
from musicops.masked_lyrics import MASK_PATTERN, resolve_masked_lyrics
from musicops.metadata_dates import RELEASE_DATE_DESCRIPTION, valid_release_date
from musicops.store import MusicOpsStore, OperationRecord
from musicops.vmomo import VmomoClient, file_facts, media_matches_keywords


Quality = Literal["fast", "balanced", "accurate"]
VmomoQuality = Literal["default", "HQ", "SQ", "Hi-Res"]
DownloadProfile = Literal["normalized_staged", "audio_only"]
MetadataProvider = Literal["musicbrainz", "netease", "qq", "apple_music", "spotify"]
MetadataSupplementField = Literal["title", "artist", "album", "album_artist", "date", "cover"]
ConfirmationPolicy = Literal["none", "explicit_intent_sufficient", "explicit_preview_approval"]
Availability = Callable[["ActionContext"], tuple[str, str]]
ResourceResolver = Callable[[BaseModel], list[tuple[str, str]]]
Handler = Callable[["ActionContext", OperationRecord, BaseModel], "ActionResult"]
PreviewBuilder = Callable[["ActionContext", BaseModel], dict[str, Any]]


class ActionFailure(RuntimeError):
    def __init__(self, code: str, *, detail: Any = None, retryable: bool = False, uncertain: bool = False,
                 error_type: str | None = None, field: str | None = None, message: str | None = None,
                 suggested_action: str | None = None, retry_with: dict[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail
        self.retryable = retryable
        self.uncertain = uncertain
        self.error_type = error_type
        self.field = field
        self.message = message
        self.suggested_action = suggested_action
        self.retry_with = retry_with

    def to_dict(self) -> dict[str, Any]:
        payload = {"code": self.code, "detail": self.detail, "retryable": self.retryable, "uncertain": self.uncertain}
        for key in ("error_type", "field", "message", "suggested_action", "retry_with"):
            value = getattr(self, key)
            if value is not None:
                payload[key] = value
        return payload


@dataclass
class ActionResult:
    payload: dict[str, Any]


@dataclass
class ActionContext:
    store: MusicOpsStore
    data_path: Path
    temporary_dir: Path
    vmomo_client: VmomoClient
    library_inspector: LibraryInspector
    navidrome_client: Any
    lyrics_provider: LyricsProviderClient
    metadata_provider: Any
    remote_stt_runner: Any
    lyrics_translator: LyricsTranslator = field(default_factory=LyricsTranslator)

    def progress(self, operation_id: str, stage: str, **details: Any) -> dict[str, Any]:
        payload = {"stage": stage, **details}
        self.store.append_operation_event(operation_id, "progress", payload)
        return payload

    def raise_if_cancel_requested(self, operation_id: str) -> None:
        if self.store.is_cancel_requested(operation_id):
            raise ActionFailure("operation_cancelled")


def _available(_context: ActionContext) -> tuple[str, str]:
    return "available", ""


@dataclass
class Action:
    name: str
    input_model: type[BaseModel]
    handler: Handler
    risk: str = "read_only"
    requires_approval: bool = False
    confirmation_policy: ConfirmationPolicy = "none"
    data_handling: dict[str, Any] | None = None
    operation_profile: str | None = None
    lease_recovery_safe: bool = True
    max_attempts: int = 2
    availability: Availability = _available
    resources: ResourceResolver = field(default=lambda _model: [])
    preview: PreviewBuilder | None = None
    guidance: dict[str, Any] = field(default_factory=dict)

    def contract_descriptor(self) -> dict[str, Any]:
        schema = self.input_model.model_json_schema()
        confirmation_policy: ConfirmationPolicy = (
            "explicit_preview_approval" if self.requires_approval else self.confirmation_policy
        )
        row = {
            "name": self.name,
            "input_schema": schema,
            "schema_digest": hashlib.sha256(_canonical_json(schema).encode("utf-8")).hexdigest(),
            "risk": self.risk,
            "requires_approval": self.requires_approval,
            "confirmation_policy": confirmation_policy,
            "execution": "asynchronous",
            "operation_max_attempts": self.max_attempts,
            "lease_recovery_safe": self.lease_recovery_safe,
        }
        if self.data_handling is not None:
            row["data_handling"] = self.data_handling
        if self.operation_profile is not None:
            row["operation_profile"] = self.operation_profile
        if self.guidance:
            row["guidance"] = self.guidance
        return row

    def schema_digest(self) -> str:
        schema = self.input_model.model_json_schema()
        return hashlib.sha256(_canonical_json(schema).encode("utf-8")).hexdigest()

    def contract_digest(self) -> str:
        return hashlib.sha256(_canonical_json(self.contract_descriptor()).encode("utf-8")).hexdigest()

    def descriptor(self, context: ActionContext) -> dict[str, Any]:
        row = self.contract_descriptor()
        row["contract_digest"] = hashlib.sha256(_canonical_json(row).encode("utf-8")).hexdigest()
        availability, reason = self.availability(context)
        row["availability"] = availability
        if reason:
            row["availability_reason"] = reason
        return row


    def effective_descriptor(self, context: ActionContext, mutation_mode: str, *, full: bool = True) -> dict[str, Any]:
        row = self.descriptor(context)
        if not full:
            row.pop("input_schema", None)
            guidance = row.get("guidance")
            if isinstance(guidance, dict) and "example" in guidance:
                row["guidance"] = {key: value for key, value in guidance.items() if key != "example"}
        row.update({"mutation_mode": mutation_mode, "execution_mode": "asynchronous"})
        if self.requires_approval:
            auto = mutation_mode == "personal_auto"
            policy = "auto_mutation" if auto else "strict_approval"
            row.update({
                "requires_approval": not auto,
                "confirmation_policy": "none" if auto else "explicit_preview_approval",
                "execution_mode": policy,
                "mutation_policy": policy,
            })
        return row


class ActionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NoInput(ActionInput):
    pass


class LibrarySearchInput(ActionInput):
    index_song_id: str | None = Field(default=None, min_length=1, max_length=500, json_schema_extra={"deprecated": True}, description="Legacy index locator. Use library.read for a selected song.")
    query: str | None = Field(default=None, min_length=1, max_length=2000, description="Physical tag-audit text. Use scope=complete for deliberate coverage. Legacy path input remains supported.")
    title: str | None = Field(default=None, min_length=1, max_length=500, description="Exact track title. Supply with artist in place of query.")
    artist: str | None = Field(default=None, min_length=1, max_length=500, description="Exact track artist. Supply with title in place of query.")
    limit: int = Field(default=20, ge=1, le=100)
    max_scanned: int = Field(default=5000, ge=1, le=50000)
    match_mode: Literal["all", "any"] = Field(
        default="all",
        description="all returns every match. any may stop after one verified physical match; ordinary discovery uses navidrome.search.",
    )
    search_mode: Literal["exact_path", "bounded", "filename", "text"] | None = Field(
        default=None, json_schema_extra={"deprecated": True}, description="Legacy physical search modes. Prefer explicit scope for audits or library.read for one path."
    )
    scope: Literal["locate", "complete"] | None = Field(
        default=None, description="locate verifies a bounded set of filename candidates; complete requests a physical tag scan. Supply title and artist for locate. Omit only for legacy behavior.",
    )
    max_tag_reads: int | None = Field(default=None, ge=1, le=100, description="locate/bounded tag-read budget, default 20.")
    include: list[Literal["lyrics_summary"]] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_search_selector(self) -> LibrarySearchInput:
        if self.scope is not None and self.search_mode is not None:
            raise ValueError("scope_and_search_mode_are_exclusive")
        mode = self.selected_mode()
        if self.max_tag_reads is not None and mode != "bounded":
            raise ValueError("max_tag_reads_requires_bounded_search")
        if mode == "bounded" and not ((self.title or "").strip() and (self.artist or "").strip()):
            raise ValueError("bounded_search_requires_title_and_artist")
        if self.scope == "complete" and self.match_mode != "all":
            raise ValueError("complete_scope_requires_match_mode_all")
        if self.index_song_id is not None:
            if self.query is None and self.title is None and self.artist is None and mode is None:
                return self
            raise ValueError("index_song_id_is_exclusive")
        if self.title is None and self.artist is None and self.query is not None:
            return self
        if self.query is None and mode in (None, "text", "bounded") and (self.title or "").strip() and (self.artist or "").strip():
            return self
        raise ValueError("supply query or both title and artist")

    def selected_mode(self) -> Literal["exact_path", "bounded", "filename", "text"] | None:
        if self.scope == "locate":
            return "bounded"
        if self.scope == "complete":
            return "text"
        return self.search_mode


class LibraryReadSource(ActionInput):
    operation_id: str = Field(min_length=1, max_length=200, description="Succeeded navidrome.search or library.search Operation.")
    member: str = Field(min_length=1, max_length=2000, description="Returned song id for an index result, or file_path for a verified file result.")



class LibraryReadInput(ActionInput):
    file_path: str | None = Field(default=None, min_length=1, max_length=2000, description="Known MusicOps relative file path.")
    index_song_id: str | None = Field(default=None, min_length=1, max_length=500, description="Resolve and verify one current Navidrome song against its live file.")
    source: LibraryReadSource | None = Field(default=None, description="Read a selected search member without converting its path on the caller.")
    include: list[Literal["metadata", "audio", "lyrics_summary", "lyrics_text", "cover_summary", "cover_data"]] = Field(
        default_factory=lambda: ["metadata", "audio", "lyrics_summary", "cover_summary"]
    )


    @model_validator(mode="after")
    def validate_selector(self) -> LibraryReadInput:
        if sum(value is not None for value in (self.file_path, self.index_song_id, self.source)) != 1:
            raise ValueError("library_read_requires_exactly_one_identity")
        return self


class SearchResultSource(ActionInput):
    operation_id: str = Field(min_length=1, max_length=200, description="Succeeded library.search or navidrome.search Operation.")
    include_members: list[str] | None = Field(default=None, min_length=1, max_length=100, description="Select returned file paths or Navidrome song IDs. Omit to use the whole returned set.")
    exclude_members: list[str] = Field(default_factory=list, max_length=100, description="Exclude explicit returned file paths or song IDs.")


class AlbumDiagnoseInput(ActionInput):
    album: str = Field(min_length=1, max_length=500)
    artist: str = Field(default="", max_length=500)
    canonical_tracks: list[dict[str, Any]] = Field(default_factory=list, max_length=500)
    candidate_paths: list[str] = Field(default_factory=list, max_length=500)
    index_song_ids: list[str] | None = Field(default=None, min_length=2, max_length=20, description="Optional selected Navidrome song IDs; compare actual album IDs and reported grouping fields. Supply candidate_paths to bound the local diagnosis.")
    max_scanned: int = Field(default=50000, ge=1, le=100000)
    candidate_source: SearchResultSource | None = None
    metadata_operation_id: str | None = Field(default=None, min_length=1, max_length=200, description="Succeeded metadata.fetch manifest supplying canonical tracks for the requested album.")

    @model_validator(mode="after")
    def validate_index_scope(self) -> "AlbumDiagnoseInput":
        if self.candidate_source is not None and (self.candidate_paths or self.index_song_ids is not None):
            raise ValueError("candidate_source_is_exclusive")
        if self.metadata_operation_id is not None and self.canonical_tracks:
            raise ValueError("canonical_tracks_and_metadata_operation_id_are_exclusive")
        if self.index_song_ids is not None and (not self.candidate_paths or len(set(self.index_song_ids)) < 2 or any(not value.strip() or len(value) > 500 for value in self.index_song_ids)):
            raise ValueError("index_group_diagnosis_requires_candidate_paths_and_distinct_song_ids")
        return self


class AlbumMetadataAuditInput(ActionInput):
    """Read-only full-library ALBUM completeness audit."""

    max_scanned: int = Field(default=50000, ge=1, le=100000)
    lookup_candidates: bool = True
    candidate_limit: int = Field(default=5, ge=1, le=20)


class NavidromeTrackFilter(ActionInput):
    suffix: str | None = Field(default=None, pattern=r"^[a-zA-Z0-9]{1,12}$")
    min_bitrate_kbps: int | None = Field(default=None, ge=1)
    max_bitrate_kbps: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def check_range(self) -> NavidromeTrackFilter:
        if self.suffix is None and self.min_bitrate_kbps is None and self.max_bitrate_kbps is None:
            raise ValueError("index_filter_requires_a_constraint")
        if self.min_bitrate_kbps is not None and self.max_bitrate_kbps is not None:
            if self.min_bitrate_kbps > self.max_bitrate_kbps:
                raise ValueError("index_bitrate_range_invalid")
        return self


class NavidromeSearchInput(ActionInput):
    query: str | None = Field(default=None, min_length=1, max_length=500, description="Ordinary music search: title, artist, album or partial keywords. Returns candidates including version variants.")
    title: str | None = Field(default=None, min_length=1, max_length=500, json_schema_extra={"deprecated": True}, description="Legacy exact normalized title filter. Use query for ordinary discovery.")
    artist: str | None = Field(default=None, min_length=1, max_length=500, json_schema_extra={"deprecated": True}, description="Legacy exact normalized artist filter. Use query for ordinary discovery.")
    album: str | None = Field(default=None, min_length=1, max_length=500, json_schema_extra={"deprecated": True}, description="Legacy exact normalized album filter. Use query for ordinary discovery; album_id lists a selected album.")
    album_id: str | None = Field(default=None, min_length=1, max_length=500, description="List the tracks of one indexed album using getAlbum.")
    limit: int = Field(default=20, ge=1, le=100)
    audio: NavidromeTrackFilter | None = Field(default=None, description="Filter indexed audio format and bitrate. May be used without a text query.")
    sort: Literal["relevance", "bitrate_asc", "bitrate_desc"] | None = None
    offset: int | None = Field(default=None, ge=0, le=20000, description="Skip matches after filtering and sorting.")
    max_index_rows: int | None = Field(default=None, ge=1, le=20000, description="Bound extended index enumeration. Default 10,000 rows.")

    @model_validator(mode="after")
    def validate_scope(self) -> NavidromeSearchInput:
        text = (self.query, self.title, self.artist, self.album, self.album_id)
        if any(value is not None and not value.strip() for value in text):
            raise ValueError("index_query_blank")
        if self.album_id is not None and self.query is not None:
            raise ValueError("album_id_and_query_are_exclusive")
        if not any(text) and self.audio is None and self.sort not in {"bitrate_asc", "bitrate_desc"}:
            raise ValueError("index_search_requires_query_filter_or_bitrate_sort")
        return self


class NavidromeAlbumGroupExpectation(ActionInput):
    album_id: str | None = Field(default=None, min_length=1, max_length=500)
    release_date: str | None = Field(default=None, description="Exact indexed release date from getAlbum. Empty string expects the field to be unreported.")

    @model_validator(mode="after")
    def validate_expectation(self) -> "NavidromeAlbumGroupExpectation":
        if self.album_id is None and self.release_date is None:
            raise ValueError("album_group_expectation_requires_album_id_or_release_date")
        if self.release_date is not None and not valid_release_date(self.release_date, allow_empty=True):
            raise ValueError("invalid_index_release_date")
        return self


class NavidromeVerifyInput(ActionInput):
    file_path: str = Field(min_length=1, max_length=2000)
    query: str = Field(default="", max_length=500)
    expected_metadata: dict[str, Any] = Field(
        default_factory=dict, description="Compare indexed title, artist, album and album_artist. Use library.read for file dates and expected_album_group for indexed release_date.",
    )
    expected_present: bool = True
    match_strategy: Literal["exact_path", "unique_metadata"] = "exact_path"
    expected_album_group: NavidromeAlbumGroupExpectation | None = Field(
        default=None, description="Require an observed Navidrome album ID or release date for an exact-path presence check.",
    )

    @model_validator(mode="after")
    def validate_match_strategy(self) -> "NavidromeVerifyInput":
        if self.match_strategy == "unique_metadata" and not self.expected_metadata:
            raise ValueError("expected_metadata_required_for_unique_metadata")
        if self.expected_metadata.keys() & {"date", "release_date", "releasedate", "original_date", "originaldate", "year"}:
            raise ValueError("Date fields require library.read or expected_album_group.release_date")
        if self.expected_album_group is not None and (not self.expected_present or self.match_strategy != "exact_path"):
            raise ValueError("album_group_expectation_requires_exact_path_presence")
        return self


class DownloadPageInput(ActionInput):
    search_operation_id: str = Field(min_length=1, max_length=200, description="Succeeded search operation for the current page.")
    direction: Literal["previous", "next"]


class DownloadSearchInput(ActionInput):
    query: str | None = Field(default=None, min_length=1, max_length=500, description="Start a new Vmomo search on the first page.")
    page: DownloadPageInput | None = Field(default=None, description="Explicitly turn one page from a succeeded search operation.")
    timeout: int = Field(default=90, ge=5, le=300)

    @model_validator(mode="after")
    def validate_search_path(self) -> "DownloadSearchInput":
        if (self.query is None) == (self.page is None):
            raise ValueError("download_search_requires_query_or_page")
        return self


class DownloadInspectInput(ActionInput):
    search_operation_id: str = Field(min_length=1, max_length=200, description="Succeeded download.search operation ID.")
    candidate_ref: str = Field(pattern=r"^[0-9a-f]{64}$", description="Opaque candidate reference from that search result.")
    vmomo_quality: VmomoQuality = Field(
        default="default", description="default observes the ordinary click; an explicit label also clicks that displayed control.",
    )
    expected_album: str = Field(
        default="", max_length=500, description="Compare declared albums when present. Missing album evidence cannot disambiguate candidates.",
    )
    timeout: int = Field(default=30, ge=10, le=120, description="Total observation deadline in seconds.")


class DownloadFetchInput(ActionInput):
    model_config = ConfigDict(json_schema_extra={"anyOf": [
        {"required": ["inspect_ref"], "properties": {"inspect_ref": {"type": "string"}}},
        {"required": ["candidate_index", "vmomo_quality"],
         "properties": {"candidate_index": {"type": "integer"}, "vmomo_quality": {"type": "string"}}},
    ]})
    inspect_ref: str | None = Field(
        default=None, min_length=1, max_length=200,
        description="Reuse the selected media of a succeeded download.inspect Operation. Derives search, candidate and tier. No Bot click or fallback.",
    )
    search_msg_id: int | None = Field(
        default=None,
        gt=0,
        description="Required for audio_only without inspect_ref. normalized_staged derives it from search_operation_id.",
    )
    search_operation_id: str = Field(
        default="",
        max_length=200,
        description="Succeeded download.search Operation. Required for normalized_staged without inspect_ref.",
    )
    candidate_index: int | None = Field(default=None, ge=1, le=100, description="Required without inspect_ref.")
    candidate_ref: str | None = Field(
        default=None, pattern=r"^[0-9a-f]{64}$",
        description="Optional opaque candidate_ref from the specified search operation. Recommended for both profiles.",
    )
    vmomo_quality: VmomoQuality | None = Field(default=None, description="Required without inspect_ref. Must match the inspected tier when supplied.")
    operation_profile: DownloadProfile = Field(
        default="normalized_staged",
        description="normalized_staged requires search and canonical metadata bindings; audio_only uses a trusted search result.",
    )
    metadata_operation_id: str = Field(default="", max_length=200, description="Required for normalized_staged.")
    manifest_sha256: str = Field(default="", max_length=64, description="Required for normalized_staged.")
    provider_track_id: str = Field(default="", max_length=200, description="Required for normalized_staged.")
    keywords: list[str] = Field(default_factory=list, max_length=20)
    expected_album: str = Field(default="", max_length=500, description="Compare declared albums when present. A conflicting claim blocks transfer.")
    timeout: int = Field(
        default=300,
        ge=30,
        le=1800,
        description="Total download.fetch deadline in seconds across quality selection, media wait, and all transfer attempts.",
    )
    retries: int = Field(
        default=2,
        ge=0,
        le=5,
        description="Maximum additional media-transfer attempts within the total timeout; this is separate from operation_max_attempts.",
    )

    @model_validator(mode="after")
    def validate_download_binding(self) -> "DownloadFetchInput":
        if "inspect_ref" in self.model_fields_set and self.inspect_ref is None:
            raise ValueError("inspect_ref_requires_operation_id")
        if not self.inspect_ref and (self.candidate_index is None or self.vmomo_quality is None):
            raise ValueError("download_requires_inspect_ref_or_candidate_and_quality")
        if self.candidate_ref and not self.search_operation_id and not self.inspect_ref:
            raise ValueError("candidate_ref_requires_search_operation")
        if self.operation_profile == "normalized_staged":
            if self.search_msg_id is not None:
                raise ValueError("normalized_download_uses_search_operation")
            if not (self.search_operation_id or self.inspect_ref) or not self.metadata_operation_id or not self.provider_track_id:
                raise ValueError("normalized_download_requires_search_and_metadata_binding")
            if not re.fullmatch(r"[0-9a-fA-F]{64}", self.manifest_sha256):
                raise ValueError("normalized_download_manifest_sha256_required")
        elif self.operation_profile == "audio_only":
            if self.search_msg_id is None and not self.inspect_ref:
                raise ValueError("audio_only_download_requires_search_msg_id")
            if self.metadata_operation_id or self.manifest_sha256 or self.provider_track_id:
                raise ValueError("audio_only_download_cannot_use_normalized_binding")
        return self


class MetadataSearchInput(ActionInput):
    query: str = Field(min_length=1, max_length=500)
    artist: str = Field(default="", max_length=500)
    album: str = Field(default="", max_length=500)
    limit: int = Field(default=10, ge=1, le=50)


class MetadataSupplementalSource(ActionInput):
    provider: MetadataProvider
    provider_release_id: str = Field(min_length=1, max_length=200)
    market: str = Field(default="", max_length=20)
    fields: list[MetadataSupplementField] = Field(min_length=1, max_length=6)


class MetadataFetchInput(ActionInput):
    provider: MetadataProvider
    provider_release_id: str = Field(min_length=1, max_length=200)
    market: str = Field(default="", max_length=20)
    supplemental_sources: list[MetadataSupplementalSource] = Field(default_factory=list, max_length=4)


class LyricsSearchInput(ActionInput):
    title: str = Field(min_length=1, max_length=500)
    artist: str = Field(default="", max_length=500)
    album: str = Field(default="", max_length=500)
    quality: Quality = "balanced"
    limit: int = Field(default=10, ge=1, le=50)


class LyricsFetchInput(ActionInput):
    model_config = ConfigDict(json_schema_extra={"anyOf": [
        {"required": ["search_operation_id", "candidate_ref"]},
        {"required": ["provider", "provider_id"]},
    ]})
    search_operation_id: str | None = Field(default=None, min_length=1, max_length=200)
    candidate_ref: str | None = Field(default=None, min_length=1, max_length=200)
    provider: Literal["lrclib", "netease", "qq"] | None = Field(default=None, json_schema_extra={"deprecated": True})
    provider_id: str | None = Field(default=None, min_length=1, max_length=200, json_schema_extra={"deprecated": True})

    @model_validator(mode="after")
    def check_selection(self) -> "LyricsFetchInput":
        if self.search_operation_id is not None or self.candidate_ref is not None:
            if not self.search_operation_id or not self.candidate_ref or self.provider is not None or self.provider_id is not None:
                raise ValueError("lyrics_candidate_selection_invalid")
        elif not self.provider or not self.provider_id:
            raise ValueError("lyrics_candidate_selection_required")
        return self


class LyricsTranslateInput(ActionInput):
    source_operation_id: str = Field(min_length=1, max_length=200, description="Succeeded lyrics.fetch or library.read with lyrics_text and metadata, or lyrics.resolve_masks Operation.")
    source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$", description="Optional additional canonical digest check.")
    model: str | None = Field(default=None, min_length=1, max_length=200, description="Choose an enabled model from protocol topic=translation; omit for the default.")



class MusicIdentity(ActionInput):
    identity_status: Literal["confirmed", "external_confirmed"]
    title: str = Field(min_length=1, max_length=500)
    artist: str = Field(min_length=1, max_length=500)
    album: str = Field(default="", max_length=500)
    source_kind: Literal["library", "provider", "user_approved"]
    source_ref: str = Field(min_length=1, max_length=2000)


class AudioTranscribeInput(ActionInput):
    file_path: str | None = Field(default=None, min_length=1, max_length=2000)
    temporary_file_id: str | None = Field(default=None, min_length=1, max_length=200)
    start_seconds: float = Field(default=0, ge=0)
    end_seconds: float | None = Field(default=None, gt=0)
    quality: Quality = "balanced"
    purpose: Literal["content_rating_stt", "masked_lyrics_stt"] = "content_rating_stt"
    canonical_source_operation_id: str = Field(default="", max_length=200)
    canonical_lrc_sha256: str = Field(default="", pattern=r"^(?:[0-9a-fA-F]{64})?$")
    music_identity: MusicIdentity | None = None

    @model_validator(mode="after")
    def validate_window(self) -> "AudioTranscribeInput":
        if (self.file_path is None) == (self.temporary_file_id is None):
            raise ValueError("provide_file_path_or_temporary_file_id")
        if self.end_seconds is not None:
            if self.end_seconds <= self.start_seconds:
                raise ValueError("end_seconds_must_exceed_start_seconds")
            if self.end_seconds - self.start_seconds > 60:
                raise ValueError("transcription_window_exceeds_60_seconds")
        if self.purpose == "masked_lyrics_stt":
            if self.end_seconds is None:
                raise ValueError("masked_lyrics_stt_requires_bounded_window")
            if self.end_seconds - self.start_seconds > 15:
                raise ValueError("masked_lyrics_stt_window_exceeds_15_seconds")
            if not self.canonical_source_operation_id or not self.canonical_lrc_sha256 or self.music_identity is None:
                raise ValueError("masked_lyrics_stt_provenance_required")
        return self


class MaskedLyricResolution(ActionInput):
    canonical_timestamp: str = Field(pattern=r"^\d{1,3}:[0-5]\d(?:[.:]\d{1,3})?$")
    original_text: str = Field(min_length=1, max_length=200)
    replacement_text: str = Field(min_length=1, max_length=200)
    method: Literal["agent_inferred", "agent_resolved_with_stt_hint"]
    stt_operation_id: str = Field(default="", max_length=200)

    @model_validator(mode="after")
    def validate_resolution(self) -> "MaskedLyricResolution":
        if any(character.isspace() for character in self.original_text + self.replacement_text):
            raise ValueError("masked_lyrics_resolution_must_use_single_tokens")
        if self.original_text == self.replacement_text:
            raise ValueError("masked_lyrics_resolution_must_change_text")
        if MASK_PATTERN.search(self.replacement_text) or re.search(r"\[\d{1,3}:[0-5]\d", self.replacement_text):
            raise ValueError("masked_lyrics_replacement_text_invalid")
        if self.method == "agent_inferred" and self.stt_operation_id:
            raise ValueError("agent_inferred_must_not_reference_stt")
        if self.method == "agent_resolved_with_stt_hint" and not self.stt_operation_id:
            raise ValueError("stt_hint_operation_required")
        return self


class ResolveMaskedLyricsInput(ActionInput):
    canonical_source_operation_id: str = Field(min_length=1, max_length=200)
    canonical_lrc_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    identity_evidence_operation_id: str = Field(min_length=1, max_length=200)
    music_identity: MusicIdentity
    resolutions: list[MaskedLyricResolution] = Field(min_length=1, max_length=100)


class TemporaryInput(ActionInput):
    temporary_file_id: str = Field(min_length=1, max_length=200)


MetadataSourceField = Literal["title", "artist", "album", "album_artist", "date", "track_number",
                              "track_total", "disc_number", "disc_total"]


class MetadataTrackSource(ActionInput):
    operation_id: str = Field(min_length=1, max_length=200, description="Succeeded metadata.fetch Operation.")
    provider_track_id: str = Field(min_length=1, max_length=200)
    fields: list[MetadataSourceField] = Field(min_length=1, max_length=9, description="Only copy these fields from the selected track.")


class LibraryMutationTarget(ActionInput):
    file_path: str | None = Field(default=None, min_length=1, max_length=2000, description="Known verified MusicOps relative path.")
    target: LibraryReadSource | None = Field(default=None, description="Select a member of a succeeded search. The server verifies and pins its live path before approval.")

    @model_validator(mode="after")
    def validate_mutation_target(self) -> "LibraryMutationTarget":
        if (self.file_path is None) == (self.target is None):
            raise ValueError("library_mutation_requires_path_or_target")
        return self


class MetadataPatchItem(LibraryMutationTarget):
    fields: dict[str, Any] = Field(
        default_factory=dict, max_length=20,
        description=("Supported fields: title, artist, album, album_artist, date, release_date, "
                     "track_number, track_total, disc_number, disc_total. " + RELEASE_DATE_DESCRIPTION),
    )
    metadata_source: MetadataTrackSource | None = None

    @model_validator(mode="after")
    def validate_release_date(self) -> "MetadataPatchItem":
        if not self.fields and self.metadata_source is None:
            raise ValueError("metadata_fields_or_source_required")
        if self.metadata_source and self.fields.keys() & set(self.metadata_source.fields):
            raise ValueError("metadata_source_fields_overlap_literal_fields")
        if "release_date" in self.fields and not valid_release_date(self.fields["release_date"], allow_empty=True):
            raise ValueError("invalid_release_date: " + RELEASE_DATE_DESCRIPTION)
        return self


class UpdateMetadataInput(ActionInput):
    patches: list[MetadataPatchItem] = Field(min_length=1, max_length=500)


class FileLyricsSource(ActionInput):
    type: Literal["library_file"]
    file_path: str = Field(min_length=1, max_length=2000)
    tag: str | None = Field(default=None, min_length=1, max_length=500, description="Select an exact library.read lyrics.choices tag when multiple texts exist.")
    expected_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


class OperationLyricsSource(ActionInput):
    type: Literal["lyrics_fetch"]
    operation_id: str = Field(min_length=1, max_length=200)
    variant: Literal["canonical", "translated"]


class TranslationLyricsSource(ActionInput):
    type: Literal["lyrics_translation"]
    operation_id: str = Field(min_length=1, max_length=200)


class LyricsUpdateItem(LibraryMutationTarget):
    lyrics: str = Field(default="", max_length=500000)
    lyrics_sha256: str = Field(default="", pattern=r"^$|^[0-9a-fA-F]{64}$")
    source_operation_id: str = Field(default="", max_length=200, description="Required for original, translated, and translation_failed; use the succeeded lyrics.fetch Operation ID.")
    source_sha256: str = Field(default="", pattern=r"^$|^[0-9a-fA-F]{64}$", description="Only for translated status: canonical source lyric SHA-256. Omit for original.")
    translated_lines: list[str] = Field(default_factory=list, max_length=5000, description="Only for translated status; match the bound source lines.")
    evidence_operation_ids: list[str] = Field(default_factory=list, max_length=20)
    lyrics_source: FileLyricsSource | OperationLyricsSource | TranslationLyricsSource | None = Field(default=None, discriminator="type")

    @model_validator(mode="after")
    def validate_payload(self) -> "LyricsUpdateItem":
        agent_payload = bool(self.source_operation_id or self.source_sha256 or self.translated_lines or self.evidence_operation_ids)
        if sum((bool(self.lyrics), agent_payload, self.lyrics_source is not None)) != 1:
            raise ValueError("lyrics_update_payload_must_be_exactly_one_mode")
        if agent_payload and (not self.source_operation_id or not self.source_sha256):
            raise ValueError("lyrics_source_binding_required")
        if (agent_payload or self.lyrics_source is not None) and self.lyrics_sha256:
            raise ValueError("lyrics_hash_not_allowed_with_agent_payload")
        if self.lyrics_sha256 and hashlib.sha256(self.lyrics.encode("utf-8")).hexdigest() != self.lyrics_sha256.lower():
            raise ValueError("lyrics_sha256_mismatch")
        if self.lyrics:
            self.lyrics_sha256 = hashlib.sha256(self.lyrics.encode("utf-8")).hexdigest()
        return self


class UpdateLyricsInput(ActionInput):
    items: list[LyricsUpdateItem] = Field(min_length=1, max_length=500)


class FileCoverSource(ActionInput):
    type: Literal["library_file"]
    file_path: str = Field(min_length=1, max_length=2000)
    cover_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$", description="Required when the source has more than one distinct cover. See library.read cover.choices.")


class OperationCoverSource(ActionInput):
    type: Literal["metadata_fetch"]
    operation_id: str = Field(min_length=1, max_length=200)


class CoverUpdateItem(LibraryMutationTarget):
    cover_base64: str | None = Field(default=None, min_length=1, max_length=20_000_000)
    media_type: Literal["image/jpeg", "image/png"] | None = None
    cover_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")
    cover_source: FileCoverSource | OperationCoverSource | None = Field(default=None, discriminator="type")

    @model_validator(mode="after")
    def validate_cover(self) -> "CoverUpdateItem":
        supplied = (self.cover_base64, self.media_type, self.cover_sha256)
        if self.cover_source is not None:
            if any(supplied):
                raise ValueError("cover_source_is_exclusive")
            return self
        if not all(supplied):
            raise ValueError("cover_source_or_inline_cover_required")
        assert self.cover_base64 is not None and self.cover_sha256 is not None
        try:
            data = base64.b64decode(self.cover_base64, validate=True)
        except Exception as exc:
            raise ValueError("invalid_cover_base64") from exc
        if hashlib.sha256(data).hexdigest() != self.cover_sha256.lower():
            raise ValueError("cover_sha256_mismatch")
        return self


class UpdateCoverInput(ActionInput):
    items: list[CoverUpdateItem] = Field(min_length=1, max_length=100)


class MoveItem(ActionInput):
    file_path: str = Field(min_length=1, max_length=2000)
    target_file_path: str = Field(min_length=1, max_length=2000)


class MoveInput(ActionInput):
    items: list[MoveItem] = Field(min_length=1, max_length=500)


class DeleteItem(ActionInput):
    file_path: str = Field(min_length=1, max_length=2000)


class DeleteInput(ActionInput):
    items: list[DeleteItem] = Field(min_length=1, max_length=500)


class AddItem(ActionInput):
    temporary_file_id: str = Field(min_length=1, max_length=200)
    target_file_path: str = Field(min_length=1, max_length=2000)


class AddInput(ActionInput):
    items: list[AddItem] = Field(min_length=1, max_length=500)


class StagedLyricsInput(ActionInput):
    model_config = ConfigDict(json_schema_extra={
        "allOf": [
            {
                "if": {"properties": {"status": {"enum": ["translated", "original", "translation_failed"]}}},
                "then": {"required": ["source_operation_id"], "properties": {"source_operation_id": {"minLength": 1}}},
            },
            {
                "if": {"properties": {"status": {"const": "translated"}}},
                "then": {"required": ["source_sha256"], "properties": {"source_sha256": {"pattern": "^[0-9a-fA-F]{64}$"}}},
                "else": {"properties": {"source_sha256": {"const": ""}, "translated_lines": {"maxItems": 0}}},
            },
            {
                "if": {"properties": {"status": {"enum": ["translation_failed", "unavailable", "instrumental"]}}},
                "then": {"required": ["reason"], "properties": {"reason": {"minLength": 1}}},
            },
        ],
    })

    status: Literal["translated", "original", "translation_failed", "unavailable", "instrumental"]
    source_operation_id: str = Field(default="", max_length=200)
    source_sha256: str = Field(default="", pattern=r"^$|^[0-9a-fA-F]{64}$")
    translated_lines: list[str] = Field(default_factory=list, max_length=5000)
    evidence_operation_ids: list[str] = Field(default_factory=list, max_length=20)
    source_language: str = Field(default="unknown", min_length=2, max_length=30)
    reason: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def validate_evidence(self) -> "StagedLyricsInput":
        if self.status in {"translated", "original", "translation_failed"} and not self.source_operation_id:
            raise ValueError("lyrics_source_operation_required")
        if self.status == "translated" and not self.source_sha256:
            raise ValueError("lyrics_source_sha256_required")
        if self.status != "translated" and (self.source_sha256 or self.translated_lines):
            raise ValueError("translated_payload_requires_translated_status")
        if self.status in {"translation_failed", "unavailable", "instrumental"} and not self.reason.strip():
            raise ValueError("lyrics_status_reason_required")
        return self


class StagedImportPrepareInput(ActionInput):
    temporary_file_id: str = Field(default="", max_length=200)
    metadata_operation_id: str = Field(default="", max_length=200)
    manifest_sha256: str = Field(default="", max_length=64)
    provider_track_id: str = Field(default="", max_length=200)
    download_ref: str | None = Field(default=None, min_length=1, max_length=200, description="Succeeded download.fetch Operation whose verified temporary file and bindings are reused.")
    lyrics: StagedLyricsInput | None = None
    lyrics_source: FileLyricsSource | TranslationLyricsSource | None = Field(default=None, discriminator="type", description="Copy selected embedded text or the bilingual result of a succeeded lyrics.translate Operation, in place of lyrics.")
    cover_source: FileCoverSource | OperationCoverSource | None = Field(
        default=None, discriminator="type", description="Use the specified cover instead of the optional manifest cover."
    )
    album_artist_override: str | None = Field(default=None, min_length=1, max_length=500, description="Explicit album artist for the staged tags; does not change the canonical manifest.")
    content_rating: Literal["explicit", "clean", "unknown"]
    content_rating_stt_operation_id: str = Field(default="", max_length=200)
    content_rating_reason: str = Field(default="", max_length=1000)

    @model_validator(mode="after")
    def check_selected_resources(self) -> StagedImportPrepareInput:
        if self.download_ref is None:
            if not self.temporary_file_id or not self.metadata_operation_id or not self.provider_track_id or not re.fullmatch(r"[0-9a-fA-F]{64}", self.manifest_sha256):
                raise ValueError("staged_import_requires_download_binding")
        if (self.lyrics is None) == (self.lyrics_source is None):
            raise ValueError("staged_import_requires_lyrics_or_lyrics_source")
        if self.album_artist_override is not None:
            self.album_artist_override = self.album_artist_override.strip()
            if not self.album_artist_override:
                raise ValueError("album_artist_override_blank")
        return self


class StagedImportInput(ActionInput):
    staged_file_id: str = Field(min_length=1, max_length=200)
    target_file_path: str | None = Field(default=None, min_length=1, max_length=2000)
    manifest_sha256: str | None = Field(default=None, pattern=r"^[0-9a-fA-F]{64}$")


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _normalized_text(value: str) -> str:
    return " ".join(value.casefold().split())


def _vmomo_available(context: ActionContext) -> tuple[str, str]:
    check = getattr(context.vmomo_client, "availability", None)
    if callable(check):
        return check()
    return "available", ""


def _navidrome_available(context: ActionContext) -> tuple[str, str]:
    return ("available", "") if context.navidrome_client.configured() else ("unavailable", "navidrome_not_configured")


def _translation_available(context: ActionContext) -> tuple[str, str]:
    return ("available", "") if context.lyrics_translator.config.configured() else ("unavailable", "translation_not_configured")


def _metadata_available(context: ActionContext) -> tuple[str, str]:
    configured = getattr(context.metadata_provider, "configured", None)
    return ("available", "") if callable(configured) and configured() else ("unavailable", "metadata_provider_not_configured")


def _library_resource(model: BaseModel, mode: str) -> list[tuple[str, str]]:
    paths: list[str] = []
    if getattr(model, "file_path", None):
        paths.append(str(model.file_path))
    for name in ("items", "patches"):
        for item in list(getattr(model, name, []) or []):
            paths.append(str(getattr(item, "file_path", "") or getattr(item, "target_file_path", "")))
            target = str(getattr(item, "target_file_path", "") or "")
            if target:
                paths.append(target)
    resources = [(mode, f"library:{path}") for path in sorted(set(paths)) if path]
    for item in getattr(model, "items", []):
        source = getattr(item, "cover_source", None) or getattr(item, "lyrics_source", None)
        if source and source.type == "library_file":
            resources.append(("read", f"library:{source.file_path}"))
    writes = {key for lock_mode, key in resources if lock_mode == "write"}
    return sorted({(lock_mode, key) for lock_mode, key in resources if lock_mode == "write" or key not in writes})


def _audio_resource(model: BaseModel) -> list[tuple[str, str]]:
    temporary_file_id = str(getattr(model, "temporary_file_id", "") or "")
    if temporary_file_id:
        return [("read", f"temporary:{temporary_file_id}")]
    return _library_resource(model, "read")


def _add_resources(model: BaseModel) -> list[tuple[str, str]]:
    resources = _library_resource(model, "write")
    resources.extend(
        ("read", f"temporary:{item.temporary_file_id}")
        for item in list(getattr(model, "items", []) or [])
        if getattr(item, "temporary_file_id", None)
    )
    return sorted(set(resources))


def _prepare_import_resources(model: StagedImportPrepareInput) -> list[tuple[str, str]]:
    resources = set()
    if model.temporary_file_id:
        resources.add(("read", f"temporary:{model.temporary_file_id}"))
    if model.download_ref:
        resources.add(("read", f"operation:{model.download_ref}"))
    for source in (model.cover_source, model.lyrics_source):
        if source is not None and source.type == "library_file":
            resources.add(("read", f"library:{source.file_path}"))
    return sorted(resources)


def _staged_import_resources(model: BaseModel) -> list[tuple[str, str]]:
    staged_file_id = str(getattr(model, "staged_file_id", "") or "")
    target_file_path = str(getattr(model, "target_file_path", "") or "")
    resources = []
    if staged_file_id:
        resources.append(("write", f"temporary:{staged_file_id}"))
    if target_file_path:
        resources.append(("write", f"library:{target_file_path}"))
    return sorted(set(resources))


def _resolve_audio_source(context: ActionContext, model: AudioTranscribeInput) -> tuple[Path, dict[str, Any]]:
    if model.file_path is not None:
        resolved = context.library_inspector.resolve_path(model.file_path)
        if not resolved.get("ok") or not resolved.get("exists") or not resolved.get("is_file"):
            raise ActionFailure(
                "audio_source_unavailable",
                detail={"source_kind": "library", "file_path": model.file_path, "path_evidence": resolved},
            )
        return Path(str(resolved["resolved_path"])), {"kind": "library", "file_path": model.file_path}

    assert model.temporary_file_id is not None
    record = context.store.get_temporary_file(model.temporary_file_id)
    if record is None:
        raise ActionFailure("temporary_file_not_found")
    if record.deleted_at is not None or record.expires_at <= time.time():
        raise ActionFailure("temporary_file_unavailable", detail={"temporary_file_id": record.id})
    path = Path(record.path).resolve()
    root = context.temporary_dir.resolve()
    if root not in path.parents or not path.is_file():
        raise ActionFailure("temporary_source_invalid", detail={"temporary_file_id": record.id})
    current = file_facts(path)
    if str(current.get("sha256") or "") != record.sha256:
        raise ActionFailure("temporary_source_stale", detail={"temporary_file_id": record.id})
    return path, {"kind": "temporary", "temporary_file_id": record.id, "sha256": record.sha256}


def _require_ok(payload: dict[str, Any], code: str, *, retryable: bool = False) -> dict[str, Any]:
    if payload.get("ok") is False or payload.get("success") is False:
        raise ActionFailure(code, detail=payload, retryable=retryable)
    return payload


def _library_search(context: ActionContext, _operation: OperationRecord, model: LibrarySearchInput) -> ActionResult:
    if model.index_song_id is not None:
        index = _require_ok(context.navidrome_client.song_by_id(model.index_song_id), "navidrome_lookup_failed", retryable=True)
        return ActionResult(context.library_inspector.locate_index_song(
            model.index_song_id, index.get("song"), limit=model.limit, max_scanned=model.max_scanned,
        ))
    kwargs = {"include": set(model.include)} if model.include else {}
    if model.match_mode != "all":
        kwargs["match_mode"] = model.match_mode
    if model.title is not None:
        kwargs.update(title=model.title, artist=model.artist)
    if mode := model.selected_mode():
        kwargs["search_mode"] = mode
    if model.scope is not None:
        kwargs["scope"] = model.scope
    if model.max_tag_reads is not None:
        kwargs["max_tag_reads"] = model.max_tag_reads
    return ActionResult(context.library_inspector.search_files(model.query or "", model.limit, model.max_scanned, **kwargs))


def _library_read(context: ActionContext, _operation: OperationRecord, model: LibraryReadInput) -> ActionResult:
    from musicops.resource_refs import read_library_track

    return ActionResult(read_library_track(context, model))


def _album_diagnose(context: ActionContext, _operation: OperationRecord, model: AlbumDiagnoseInput) -> ActionResult:
    from musicops.identity import identity_key
    from musicops.resource_refs import diagnose_search_collection, release_manifest

    params = model.model_dump(exclude={"index_song_ids", "candidate_source", "metadata_operation_id"})
    params["candidate_paths"] = model.candidate_paths or None
    manifest_source = None
    if model.metadata_operation_id:
        manifest, digest = release_manifest(context, model.metadata_operation_id)
        if album_key(manifest.get("album")) != album_key(model.album) or (
            model.artist and identity_key(manifest.get("album_artist")) != identity_key(model.artist)
        ):
            raise ActionFailure("resource_metadata_album_mismatch", detail={"operation_id": model.metadata_operation_id})
        params["canonical_tracks"] = manifest["tracks"]
        manifest_source = {"operation_id": model.metadata_operation_id, "manifest_sha256": digest}
    collection, songs = None, []
    if model.candidate_source:
        verified, collection, songs = diagnose_search_collection(context, model.candidate_source, max_scanned=model.max_scanned)
        params["candidate_paths"] = list(verified)
        params["candidate_evidence"] = verified
    result = _require_ok(context.library_inspector.diagnose_album(**params), "album_diagnose_failed")
    if manifest_source:
        result["canonical_source"] = manifest_source
    if collection:
        result["candidate_collection"] = collection
        result["candidate_scope"] = collection["album_scope"]
        result["missing_tracks_scope"] = "verified_selected_files_only"
        result["partial"] = result["partial"] or not collection["selected_members_resolved"] or (
            collection["search_partial"] or collection["limit_reached"] or collection["subset_selected"]
        )
    groups = None
    navidrome = context.navidrome_client
    if model.index_song_ids is not None:
        groups = navidrome.selected_album_group_evidence(model.index_song_ids) if navidrome.configured() else {
            "observation_status": "inconclusive", "reason": "navidrome_not_configured",
        }
    elif collection and collection["action"] == "navidrome.search" and navidrome.configured():
        seen = {song["id"] for song in songs}
        unavailable = [
            {"song_id": row["member"], "status": row["status"]}
            for row in collection["unresolved_members"]
            if row.get("member") and row["member"] not in seen
        ]
        groups = navidrome.observed_album_group_evidence(songs, unavailable)
    if groups is not None:
        result["index_group_evidence"] = groups
        if any(row["field"] == "release_date" for row in groups.get("group_field_differences", [])):
            result["release_date_mapping"] = {
                "index_source": "navidrome_getAlbum",
                "file_source": "local_tracks[].date_tags.release_date",
                "patch_action": "library.update_metadata",
                "patch_field": "release_date",
                "description": RELEASE_DATE_DESCRIPTION,
            }
    return ActionResult(result)


def _candidate_match_evidence(item: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    metadata = item.get("metadata") or {}
    expected_artist = str(metadata.get("artist") or metadata.get("album_artist") or "").strip()
    candidate_artist = str(candidate.get("album_artist") or "").strip()
    artist_match = artist_identity_compatible(expected_artist, candidate_artist)
    return {
        "query_title": str(metadata.get("title") or ""),
        "query_artist": expected_artist,
        "artist_match": artist_match,
        "identity_basis": "track title and artist were used as the provider search query; provider returned an album candidate",
        "evidence_sufficient_for_write": False,
        "track_matches": [],
    }


def _audit_album_metadata(context: ActionContext, operation: OperationRecord, model: AlbumMetadataAuditInput) -> ActionResult:
    payload = context.library_inspector.scan_missing_album(
        max_scanned=model.max_scanned,
        cancel_check=lambda: context.store.is_cancel_requested(operation.id),
    )
    _require_ok(payload, "library_album_metadata_audit_failed")
    lookup_failed = 0
    lookup_attempted = 0
    for item in payload.get("missing_items") or []:
        if not model.lookup_candidates:
            item["candidate_status"] = "not_requested"
            item["candidates"] = []
            continue
        lookup_attempted += 1
        metadata = item.get("metadata") or {}
        title = str(metadata.get("title") or "").strip()
        artist = str(metadata.get("artist") or metadata.get("album_artist") or "").strip()
        if not title and not artist:
            item["candidate_status"] = "insufficient_identity"
            item["candidate_reason"] = "title_and_artist_missing"
            item["candidates"] = []
            lookup_failed += 1
            continue
        try:
            result = context.metadata_provider.search(query=title or artist, artist=artist, album="", limit=model.candidate_limit)
        except Exception as exc:
            result = {"ok": False, "error": f"{exc.__class__.__name__}:{exc}", "candidates": []}
        candidates = []
        for candidate in list(result.get("candidates") or []):
            row = dict(candidate)
            evidence = _candidate_match_evidence(item, row)
            fetch_fn = getattr(context.metadata_provider, "fetch", None)
            provider_id = str(row.get("provider_release_id") or "")
            if callable(fetch_fn) and provider_id:
                try:
                    fetched = fetch_fn(
                        provider=str(row.get("provider") or ""),
                        provider_release_id=provider_id,
                        market=str(row.get("market") or ""),
                    )
                except Exception as exc:
                    fetched = {"ok": False, "error": f"{exc.__class__.__name__}:{exc}"}
                row["source_fetch"] = {
                    "ok": bool(fetched.get("ok")),
                    "manifest_sha256": fetched.get("manifest_sha256") or "",
                    "error": fetched.get("error") if not fetched.get("ok") else "",
                }
                tracks = list((fetched.get("manifest") or {}).get("tracks") or []) if fetched.get("ok") else []
                expected_title = str(metadata.get("title") or "")
                expected_artist = str(metadata.get("artist") or metadata.get("album_artist") or "")
                evidence["track_matches"] = [
                    {
                        "track_number": track.get("track_number"),
                        "disc_number": track.get("disc_number"),
                        "identity": compare_track_identities(
                            {"title": expected_title, "artist": expected_artist},
                            {"title": track.get("title"), "artist": track.get("artist")},
                        ),
                    }
                    for track in tracks
                    if compare_track_identities(
                        {"title": expected_title, "artist": expected_artist},
                        {"title": track.get("title"), "artist": track.get("artist")},
                    ).get("compatible")
                ]
                evidence["evidence_sufficient_for_write"] = len(evidence["track_matches"]) == 1 and evidence["artist_match"]
            row["match_evidence"] = evidence
            row["source"] = {
                "provider": row.get("provider"),
                "provider_release_id": row.get("provider_release_id"),
                "market": row.get("market") or "",
                "search_source_sha256": result.get("source_sha256") or "",
                "search_fetched_at": result.get("fetched_at"),
            }
            candidates.append(row)
        compatible = [
            row for row in candidates
            if (row.get("match_evidence") or {}).get("evidence_sufficient_for_write")
        ]
        if not result.get("ok"):
            item["candidate_status"] = "lookup_failed"
            item["candidate_reason"] = result.get("error") or "metadata_provider_search_failed"
            lookup_failed += 1
        elif len(compatible) == 1:
            item["candidate_status"] = "suggested"
            item["candidate_reason"] = "single_track_identity_match_requires_existing_approval_flow"
        elif len(compatible) > 1:
            item["candidate_status"] = "needs_manual_review"
            item["candidate_reason"] = "multiple_artist_compatible_candidates"
        else:
            item["candidate_status"] = "needs_manual_review"
            item["candidate_reason"] = "no_artist_compatible_candidate"
        item["candidates"] = candidates
        item["candidate_count"] = len(candidates)
    payload["candidate_lookup_attempted"] = lookup_attempted
    payload["candidate_lookup_failed_count"] = lookup_failed
    payload["candidate_lookup_status"] = (
        "not_requested" if not model.lookup_candidates else ("partial" if lookup_failed else "complete")
    )
    payload["overall_status"] = "complete" if payload.get("complete") and not lookup_failed else "partial"
    payload["write_back"] = {"performed": False, "reason": "audit_is_read_only; use library.update_metadata approval flow"}
    return ActionResult(payload)


def _navidrome_search(context: ActionContext, _operation: OperationRecord, model: NavidromeSearchInput) -> ActionResult:
    if all(value is None for value in (model.audio, model.sort, model.offset, model.max_index_rows, model.title, model.artist, model.album, model.album_id)):
        result = context.navidrome_client.db_search_evidence(query=model.query or "", limit=model.limit)
    else:
        audio = model.audio
        result = context.navidrome_client.browse_songs(
            query=model.query or "", suffix=audio.suffix.casefold() if audio and audio.suffix else None,
            min_bitrate_kbps=audio.min_bitrate_kbps if audio else None,
            max_bitrate_kbps=audio.max_bitrate_kbps if audio else None,
            sort=model.sort or "relevance", limit=model.limit, offset=model.offset or 0,
            max_index_rows=model.max_index_rows or 10000, album_id=model.album_id,
            fields={key: value for key in ("title", "artist", "album") if (value := getattr(model, key)) is not None},
        )
    return ActionResult(_require_ok(result, "navidrome_search_failed", retryable=True))


def _navidrome_verify(context: ActionContext, _operation: OperationRecord, model: NavidromeVerifyInput) -> ActionResult:
    payload = _require_ok(
        context.navidrome_client.path_evidence(
            file_path=model.file_path,
            query=model.query,
            expected_metadata=model.expected_metadata,
            match_strategy=model.match_strategy,
        ),
        "navidrome_verify_failed",
        retryable=True,
    )
    payload["expected_present"] = model.expected_present
    if model.match_strategy == "unique_metadata" and payload.get("metadata_ambiguous"):
        payload["verified"] = False
        payload["verification_status"] = "ambiguous"
        raise ActionFailure("navidrome_metadata_ambiguous", detail=payload, retryable=False)
    payload["verified"] = bool(payload.get("matched")) == model.expected_present
    if not payload["verified"]:
        # Preserve the legacy error for lightweight clients that return only
        # matched. Full MusicOps evidence includes path_status and receives the
        # more actionable classification below.
        if "path_status" not in payload:
            raise ActionFailure("navidrome_expectation_not_met", detail=payload, retryable=True)
        if model.expected_present and not payload.get("path_matched"):
            payload["verification_status"] = "not_visible"
            raise ActionFailure("navidrome_expectation_not_met", detail=payload, retryable=True)
        if model.expected_present and payload.get("path_matched") and payload.get("metadata_matched") is False:
            payload["verification_status"] = "metadata_mismatch"
            raise ActionFailure("navidrome_metadata_mismatch", detail=payload, retryable=False)
        payload["verification_status"] = "actual_mismatch"
        raise ActionFailure("navidrome_actual_mismatch", detail=payload, retryable=False)
    payload["verification_status"] = "verified"
    if model.expected_album_group is not None:
        expected = model.expected_album_group.model_dump(exclude_none=True)
        rows = payload["matched_rows"]
        album_id = rows[0].get("albumId") if len(rows) == 1 else None
        navidrome = context.navidrome_client
        observed = navidrome.album_identity_by_id(album_id) if album_id else {}
        scanning = navidrome.scan_in_progress()
        confirmed = scanning is False and observed.get("status") == "observed"
        payload["album_group_evidence"] = {"expected": expected, "observed": observed, "scan_in_progress": scanning}
        payload["verified"] = confirmed and all(observed.get(key) == value for key, value in expected.items())
        if not payload["verified"]:
            code = "navidrome_album_group_mismatch" if confirmed else "navidrome_album_group_unconfirmed"
            raise ActionFailure(code, detail=payload, retryable=True)
    return ActionResult(payload)


def _navidrome_refresh(context: ActionContext, _operation: OperationRecord, _model: NoInput) -> ActionResult:
    return ActionResult(_require_ok(context.navidrome_client.start_scan(), "navidrome_refresh_failed", retryable=True))


def _download_search(context: ActionContext, operation: OperationRecord, model: DownloadSearchInput) -> ActionResult:
    if model.page is None:
        assert model.query is not None
        payload = context.vmomo_client.search(model.query, timeout=model.timeout)
    else:
        search = _download_search_operation(context, model.page.search_operation_id)
        page = (search.result or {}).get("page")
        if not page:
            raise ActionFailure("provider_page_binding_required", suggested_action="Run a fresh download.search.")
        payload = context.vmomo_client.turn_page(
            page, model.page.direction, timeout=model.timeout,
            cancel_requested=lambda: context.store.is_cancel_requested(operation.id),
        )
    payload.pop("messages", None)
    payload["provider"] = "vmomo"
    if payload.get("success") is False or payload.get("ok") is False:
        raise _download_observation_failure(payload)
    return ActionResult(payload)


def _download_candidate_snapshot(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        key: candidate.get(key)
        for key in ("index", "title", "artist", "song_id", "msg_id")
    }


def _download_candidate_sha256(candidate: dict[str, Any]) -> str:
    return hashlib.sha256(_canonical_json(_download_candidate_snapshot(candidate)).encode("utf-8")).hexdigest()


def _download_search_operation(context: ActionContext, operation_id: str) -> OperationRecord:
    search = context.store.get_operation(operation_id)
    if search is None:
        raise ActionFailure("download_search_operation_not_found")
    if search.action != "download.search":
        raise ActionFailure("download_search_operation_action_mismatch")
    if search.status != "succeeded" or not search.result:
        raise ActionFailure("download_search_operation_not_succeeded", detail={"status": search.status})
    return search


def _download_search_candidate(
    context: ActionContext, operation_id: str, index: int | None = None, *, candidate_ref: str | None = None,
) -> dict[str, Any]:
    search = _download_search_operation(context, operation_id)
    assert search.result is not None
    candidates = [
        dict(candidate)
        for candidate in list(search.result.get("candidates") or [])
        if (index is None or candidate.get("index") == index)
        and (candidate_ref is None or candidate.get("candidate_ref") == candidate_ref)
    ]
    if len(candidates) != 1:
        raise ActionFailure("download_candidate_identity_not_unique", detail={
            "candidate_index": index, "candidate_ref": candidate_ref,
        })
    candidate = candidates[0]
    if not candidate.get("title") or not candidate.get("artist") or int(candidate.get("msg_id") or 0) <= 0:
        raise ActionFailure("download_candidate_identity_missing", detail={"candidate": candidate})

    return candidate


def _audio_only_candidate(context: ActionContext, model: DownloadFetchInput) -> dict[str, Any] | None:
    if model.search_operation_id:
        candidate = _download_search_candidate(
            context, model.search_operation_id, model.candidate_index, candidate_ref=model.candidate_ref,
        )
        if candidate["msg_id"] != model.search_msg_id:
            raise ActionFailure("download_search_message_mismatch")
        return candidate

    # The legacy request names the originating search page, never a later
    # pagination result. A bounded lookup may require an explicit operation ID.
    matches = {
        candidate["candidate_ref"]: candidate
        for search in context.store.list_operations(action="download.search", status="succeeded", limit=500)
        if search.input.get("query") and search.result
        for candidate in search.result.get("candidates", [])
        if candidate.get("msg_id") == model.search_msg_id
        and candidate.get("index") == model.candidate_index
        and candidate.get("candidate_ref")
    }
    return next(iter(matches.values())) if len(matches) == 1 else None


def _download_binding_for_fetch(context: ActionContext, model: DownloadFetchInput) -> dict[str, Any] | None:
    if model.operation_profile == "audio_only":
        return None

    candidate = _download_search_candidate(
        context, model.search_operation_id, model.candidate_index, candidate_ref=model.candidate_ref,
    )
    metadata = context.store.get_operation(model.metadata_operation_id)
    if metadata is None:
        raise ActionFailure("metadata_operation_not_found")
    if metadata.action != "metadata.fetch":
        raise ActionFailure("metadata_operation_action_mismatch")
    if metadata.status != "succeeded" or not metadata.result:
        raise ActionFailure("metadata_operation_not_succeeded", detail={"status": metadata.status})
    manifest = dict(metadata.result.get("manifest") or {})
    actual_manifest_sha256 = hashlib.sha256(_canonical_json(manifest).encode("utf-8")).hexdigest()
    if (
        actual_manifest_sha256 != model.manifest_sha256.lower()
        or str(metadata.result.get("manifest_sha256") or "").lower() != actual_manifest_sha256
    ):
        raise ActionFailure("manifest_sha256_mismatch")
    tracks = [
        dict(track)
        for track in list(manifest.get("tracks") or [])
        if str(track.get("provider_track_id") or "") == model.provider_track_id
    ]
    if len(tracks) != 1:
        raise ActionFailure("manifest_track_identity_not_unique", detail={"provider_track_id": model.provider_track_id})
    identity_match = compare_track_identities(tracks[0], candidate)
    warnings = [] if identity_match["compatible"] else [{
        "code": "identity_comparison_warning",
        "identity_match": identity_match,
    }]
    return {
        "search_operation_id": model.search_operation_id,
        "search_msg_id": int(candidate["msg_id"]),
        "candidate_index": model.candidate_index,
        "candidate": candidate,
        "candidate_sha256": _download_candidate_sha256(candidate),
        "metadata_operation_id": metadata.id,
        "manifest_sha256": actual_manifest_sha256,
        "provider_track_id": model.provider_track_id,
        "canonical_track": tracks[0],
        "identity_match": identity_match,
        "warnings": warnings,
    }


def _download_observation_failure(result: dict[str, Any]) -> ActionFailure:
    code = str(result.get("error") or "download_candidate_failed")
    interacted = any(step.get("click_attempted") for step in result.get("interactions", {}).values())
    stale = code in {"candidate_binding_required", "stale_candidate", "stale_provider_control", "stale_provider_page"}
    if stale:
        suggestion = "Run a fresh download.search and use its candidate binding."
    elif result.get("retry_after_seconds"):
        suggestion = "Wait at least error.detail.retry_after_seconds before a new attempt."
        if interacted:
            suggestion += " Review the recorded evidence before any further click."
        if not result.get("rate_limit_seconds"):
            suggestion += " Existing inspect_ref transfers remain available during settling."
    elif interacted:
        suggestion = "Review the observed messages and operation outcome before requesting another click."
    else:
        suggestion = None
    return ActionFailure(
        code, detail=result,
        retryable=not interacted and code in {
            "provider_connection_failed", "provider_timeout", "provider_settling", "provider_rate_limited",
        },
        suggested_action=suggestion,
    )


def _download_inspect(context: ActionContext, operation: OperationRecord, model: DownloadInspectInput) -> ActionResult:
    candidate = _download_search_candidate(context, model.search_operation_id, candidate_ref=model.candidate_ref)

    def report_progress(event: dict[str, Any]) -> None:
        payload = dict(event)
        context.progress(operation.id, str(payload.pop("stage")), **payload)

    observed = context.vmomo_client.request_media(
        candidate["msg_id"], candidate["index"], model.vmomo_quality, [],
        timeout=model.timeout,
        on_progress=report_progress,
        cancel_requested=lambda: context.store.is_cancel_requested(operation.id),
        expected_candidate=candidate,
        expected_album=model.expected_album,
    )
    result = {
        **observed,
        "provider": "vmomo",
        "search_operation_id": model.search_operation_id,
        "candidate": candidate,
        "audio_transferred": False,
        "audio_availability": "observed" if observed.get("success") is True else "unknown",
    }
    if observed.get("success") is not True:
        raise _download_observation_failure(result)
    if result.get("media_version") and result.get("selected_media"):
        search = _download_search_operation(context, model.search_operation_id)
        expiry = min(operation.payload_expires_at, search.payload_expires_at)
        if result.get("media_expires_at") is not None:
            expiry = min(expiry, result["media_expires_at"])
        result["inspect_ref_expires_at"] = expiry
        if expiry > time.time():
            result["inspect_ref"] = operation.id
    return ActionResult({"ok": True, **result})


def _resolve_inspect_ref(
    context: ActionContext, model: DownloadFetchInput,
) -> tuple[DownloadFetchInput, dict[str, Any]]:
    from musicops.resource_refs import succeeded_source

    source = succeeded_source(context, model.inspect_ref, {"download.inspect"})
    result = source.result or {}
    candidate = result.get("candidate") or {}
    media = result.get("selected_media") or {}
    quality = result.get("quality_selection") or {}
    expiry = result.get("inspect_ref_expires_at")
    if not isinstance(expiry, (int, float)) or not re.fullmatch(r"[0-9a-f]{64}", result.get("media_version") or ""):
        raise ActionFailure("inspect_reference_incomplete", suggested_action="Obtain a fresh attributable download.inspect result.")
    if expiry <= time.time():
        raise ActionFailure("resource_expired", detail={"operation_id": source.id},
                            suggested_action="Inspect a current candidate again before fetching.")
    derived = {
        "search_operation_id": source.input.get("search_operation_id"),
        "candidate_ref": source.input.get("candidate_ref"),
        "candidate_index": candidate.get("index"),
        "vmomo_quality": source.input.get("vmomo_quality"),
    }
    if model.operation_profile == "audio_only":
        derived["search_msg_id"] = candidate.get("msg_id")
    if (
        not all(derived.values()) or result.get("inspect_ref") != source.id or result.get("provider") != "vmomo"
        or (result.get("candidate_identity") or {}).get("snapshot") != candidate
        or result.get("success") is not True or result.get("audio_availability") != "observed"
        or not result.get("media_msg_id") or media.get("media_msg_id") != result["media_msg_id"]
        or media.get("identity_matches") is not True
        or result.get("search_operation_id") != derived["search_operation_id"]
        or result.get("candidate_index") != derived["candidate_index"]
        or result.get("search_msg_id") != candidate.get("msg_id")
        or candidate.get("candidate_ref") != derived["candidate_ref"]
        or quality.get("selected") != derived["vmomo_quality"]
    ):
        raise ActionFailure("inspect_reference_binding_mismatch", detail={"operation_id": source.id})
    for field, expected in derived.items():
        supplied = getattr(model, field)
        if supplied not in (None, "") and supplied != expected:
            raise ActionFailure("inspect_reference_conflict", detail={"field": field, "operation_id": source.id})
    return model.model_copy(update=derived), result


def _download_fetch(context: ActionContext, operation: OperationRecord, model: DownloadFetchInput) -> ActionResult:
    inspected = None
    if model.inspect_ref:
        model, inspected = _resolve_inspect_ref(context, model)
    download_binding = _download_binding_for_fetch(context, model)
    search_msg_id = int((download_binding or {}).get("search_msg_id") or model.search_msg_id or 0)
    expected_candidate = download_binding["candidate"] if download_binding else _audio_only_candidate(context, model)
    expected_album = model.expected_album or str(((download_binding or {}).get("canonical_track") or {}).get("album") or "")
    output_dir = context.temporary_dir / operation.id
    started_monotonic = time.monotonic()
    deadline_monotonic = started_monotonic + model.timeout
    deadline_at = time.time() + model.timeout

    def report_progress(event: dict[str, Any]) -> None:
        payload = dict(event)
        stage = str(payload.pop("stage", "running"))
        context.progress(
            operation.id,
            stage,
            **payload,
            elapsed_seconds=round(time.monotonic() - started_monotonic, 3),
            remaining_seconds=round(max(0.0, deadline_monotonic - time.monotonic()), 3),
            deadline_at=deadline_at,
            total_budget_seconds=model.timeout,
        )

    context.progress(
        operation.id,
        "media_revalidation" if inspected else "quality_selection",
        search_msg_id=search_msg_id,
        candidate_index=model.candidate_index,
        requested_quality=model.vmomo_quality,
        attempts_total=model.retries + 1,
        remaining_seconds=float(model.timeout),
        deadline_at=deadline_at,
        total_budget_seconds=model.timeout,
    )
    if inspected is not None:
        if inspected["candidate"] != expected_candidate:
            raise ActionFailure("inspect_reference_binding_mismatch", detail={"operation_id": model.inspect_ref})
        selected = inspected["selected_media"]
        # Re-evaluate even pre-upgrade inspections under the current version policy.
        comparison = compare_track_identities({**expected_candidate, "album": expected_album}, selected["declared"])
        if not comparison["compatible"]:
            field = "expected_album" if comparison["fields"]["album"]["status"] == "mismatch" else "identity"
            raise ActionFailure("inspect_reference_conflict", detail={
                "field": field, "operation_id": model.inspect_ref, "comparison": comparison,
            })
        if expected_album and expected_candidate.get("same_name_indexes") and not selected["declared"].get("album"):
            raise ActionFailure("inspect_reference_conflict", detail={"field": "expected_album", "operation_id": model.inspect_ref})
        if not media_matches_keywords(selected, model.keywords):
            raise ActionFailure("inspect_reference_conflict", detail={"field": "keywords", "operation_id": model.inspect_ref})
        requested = inspected
    else:
        requested = context.vmomo_client.request_media(
            search_msg_id,
            model.candidate_index,
            model.vmomo_quality,
            model.keywords,
            timeout=max(1, int(deadline_monotonic - time.monotonic())),
            on_progress=report_progress,
            cancel_requested=lambda: context.store.is_cancel_requested(operation.id),
            expected_candidate=expected_candidate,
            expected_album=expected_album,
        )
    if requested.get("success") is False or requested.get("ok") is False:
        code = str(requested.get("error") or "download_candidate_failed")
        if code == "operation_cancelled":
            raise ActionFailure("operation_cancelled", detail=requested)
        raise _download_observation_failure(requested)
    media_msg_id = int(requested.get("media_msg_id") or 0)
    if media_msg_id <= 0:
        raise ActionFailure("download_media_id_missing", detail=requested)
    quality_selection = dict(requested.get("quality_selection") or {})
    media_title = ((requested.get("selected_media") or {}).get("declared") or {}).get("title")
    default_marker = requested.get("default_marker", "")
    if inspected and "default_marker" not in inspected and model.vmomo_quality != "default":
        # P0 recorded the selected menu ID and the observed default documents.
        for row in inspected.get("default_media_candidates") or []:
            if row.get("media_msg_id") == quality_selection.get("quality_menu_msg_id"):
                default_marker = title_parts((row.get("declared") or {}).get("title"))[1]
    version = compare_versions(default_marker, title_parts(media_title)[1])
    if version["status"] == "conflict":
        raise ActionFailure("media_content_version_conflict", detail={"default_to_selected": version})
    candidate = dict(requested.get("candidate") or {})
    candidate_identity = dict(requested.get("candidate_identity") or {})
    provider_labels = list(requested.get("provider_labels") or [])
    if download_binding is not None:
        actual_candidate_sha256 = _download_candidate_sha256(candidate)
        if actual_candidate_sha256 != str(download_binding.get("candidate_sha256") or ""):
            raise ActionFailure(
                "download_candidate_changed_since_search",
                detail={
                    "failure_stage": "candidate_binding",
                    "selected_candidate": download_binding.get("candidate") or {},
                    "downloaded_candidate": candidate,
                    "selected_candidate_sha256": download_binding.get("candidate_sha256"),
                    "downloaded_candidate_sha256": actual_candidate_sha256,
                    "search_operation_id": model.search_operation_id,
                },
            )
    if str(quality_selection.get("selected") or "") != model.vmomo_quality:
        raise ActionFailure(
            "quality_selection_unavailable",
            detail={
                "failure_stage": "quality_selection",
                "requested_quality": model.vmomo_quality,
                "selected_quality": quality_selection.get("selected"),
                "quality_selection": quality_selection,
                "candidate": candidate,
                "candidate_identity": candidate_identity,
                "provider_labels": provider_labels,
                "media_msg_id": media_msg_id,
            },
        )
    if model.vmomo_quality != "default" and quality_selection.get("quality_button_clicked") is not True:
        raise ActionFailure(
            "quality_selection_evidence_missing",
            detail={
                "failure_stage": "quality_selection",
                "requested_quality": model.vmomo_quality,
                "selected_quality": quality_selection.get("selected"),
                "media_msg_id": media_msg_id,
                "quality_selection": quality_selection,
                "candidate": candidate,
                "candidate_identity": candidate_identity,
                "provider_labels": provider_labels,
            },
        )
    try:
        context.raise_if_cancel_requested(operation.id)
        remaining = deadline_monotonic - time.monotonic()
        if remaining <= 0:
            raise ActionFailure(
                "download_deadline_exceeded",
                detail={
                    "failure_stage": "media_download",
                    "media_msg_id": media_msg_id,
                    "requested_quality": model.vmomo_quality,
                    "selected_quality": quality_selection.get("selected"),
                    "quality_selection": quality_selection,
                    "candidate_identity": candidate_identity,
                    "provider_labels": provider_labels,
                },
                retryable=True,
            )
        payload = context.vmomo_client.stage_download(
            media_msg_id,
            output_dir,
            timeout=remaining,
            retries=model.retries,
            deadline_monotonic=deadline_monotonic,
            on_progress=report_progress,
            cancel_requested=lambda: context.store.is_cancel_requested(operation.id),
            **({"expected_media_version": requested["media_version"]} if requested.get("media_version") else {}),
            **({"media_expires_at": inspected["inspect_ref_expires_at"]} if inspected else {}),
        )
        if payload.get("success") is False or payload.get("ok") is False:
            error = str(payload.get("error") or "download_failed")
            if error == "operation_cancelled":
                raise ActionFailure("operation_cancelled", detail=payload)
            detail = {
                **payload,
                "failure_stage": str(payload.get("failure_stage") or "media_download"),
                "requested_quality": model.vmomo_quality,
                "selected_quality": quality_selection.get("selected"),
                "quality_selection": quality_selection,
                "candidate": candidate,
                "candidate_identity": candidate_identity,
                "provider_labels": provider_labels,
                "media_msg_id": media_msg_id,
            }
            code = "download_deadline_exceeded" if error == "download_deadline_exceeded" else "download_fetch_failed"
            if error in {"stale_media", "media_message_not_found", "resource_expired"}:
                raise ActionFailure(error, detail=detail, suggested_action="Inspect a current candidate again before fetching.")
            if error == "provider_rate_limited":
                if inspected:
                    detail["inspect_ref"] = model.inspect_ref
                else:
                    detail["interactions"] = requested.get("interactions", {})
                raise _download_observation_failure(detail)
            raise ActionFailure(code, detail=detail, retryable=False)
        path = Path(str(payload.get("file_path") or "")).resolve()
        root = context.temporary_dir.resolve()
        if root not in path.parents or not path.is_file():
            raise ActionFailure("download_output_invalid", detail={"path": str(path)})
        report_progress({"stage": "hashing", "media_msg_id": media_msg_id})
        facts = file_facts(path)
        report_progress({"stage": "staging", "media_msg_id": media_msg_id, "size": facts.get("size")})
        filename_quality = next(
            (value for value in ("SQ", "HQ") if re.search(rf"(^|[^A-Z0-9]){value}([^A-Z0-9]|$)", path.name.upper())),
            "",
        )
        quality_filename_warning = None
        if model.vmomo_quality != "default" and filename_quality and filename_quality != model.vmomo_quality:
            quality_filename_warning = {
                "code": "filename_quality_untrusted",
                "filename_quality": filename_quality,
                "selected_quality": model.vmomo_quality,
            }
        record = context.store.create_temporary_file(
            kind="downloaded_audio",
            path=str(path),
            sha256=str(facts["sha256"]),
            size=int(facts["size"]),
            media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
            source_operation_id=operation.id,
            metadata={
                "provider": "vmomo",
                **({"inspect_ref": model.inspect_ref} if inspected else {}),
                "media_msg_id": media_msg_id,
                "media_title": media_title,
                "default_marker": default_marker,
                "search_msg_id": search_msg_id,
                "candidate_index": model.candidate_index,
                "vmomo_quality": model.vmomo_quality,
                "quality_selection": quality_selection,
                "provider_labels": provider_labels,
                "candidate": candidate,
                "candidate_identity": candidate_identity,
                "filename": path.name,
                "quality_filename_warning": quality_filename_warning,
                "operation_profile": model.operation_profile,
                "search_operation_id": model.search_operation_id,
                "metadata_operation_id": model.metadata_operation_id,
                "manifest_sha256": model.manifest_sha256.lower(),
                "provider_track_id": model.provider_track_id,
                "candidate_sha256": (download_binding or {}).get("candidate_sha256"),
                "identity_match": (download_binding or {}).get("identity_match"),
                "warnings": (download_binding or {}).get("warnings") or [],
            },
        )
    except Exception:
        shutil.rmtree(output_dir, ignore_errors=True)
        raise
    return ActionResult({
        "ok": True,
        "provider": "vmomo",
        "candidate": candidate,
        "candidate_identity": candidate_identity,
        "provider_labels": provider_labels,
        "quality_selection": quality_selection,
        "media_description": requested.get("selected_media"),
        **({"inspect_ref": model.inspect_ref} if inspected else {}),
        "transfer": {
            "attempts": payload.get("attempts"),
            "attempts_total": model.retries + 1,
            "duration_seconds": payload.get("duration_seconds"),
            "errors": payload.get("errors") or [],
            "total_budget_seconds": model.timeout,
        },
        "quality_filename_warning": quality_filename_warning,
        "operation_profile": model.operation_profile,
        "search_msg_id": search_msg_id,
        "candidate_index": model.candidate_index,
        "search_operation_id": model.search_operation_id,
        "metadata_operation_id": model.metadata_operation_id,
        "manifest_sha256": model.manifest_sha256.lower(),
        "provider_track_id": model.provider_track_id,
        "candidate_sha256": (download_binding or {}).get("candidate_sha256"),
        "identity_match": (download_binding or {}).get("identity_match"),
        "warnings": (download_binding or {}).get("warnings") or [],
        "temporary_file": record.to_dict(),
    })


def _metadata_search(context: ActionContext, _operation: OperationRecord, model: MetadataSearchInput) -> ActionResult:
    payload = context.metadata_provider.search(**model.model_dump())
    return ActionResult(_require_ok(payload, "metadata_search_failed", retryable=True))


def _metadata_fetch(context: ActionContext, _operation: OperationRecord, model: MetadataFetchInput) -> ActionResult:
    payload = context.metadata_provider.fetch(**model.model_dump(exclude_defaults=True))
    return ActionResult(_require_ok(payload, "metadata_fetch_failed", retryable=True))


def _lyrics_search(context: ActionContext, _operation: OperationRecord, model: LyricsSearchInput) -> ActionResult:
    payload = context.lyrics_provider.search(**model.model_dump())
    if payload.get("ok") is False and not payload.get("warnings"):
        raise ActionFailure("lyrics_search_failed", detail=payload, retryable=True)
    # Stable members are bound to this exact search snapshot. Provider details
    # remain truthful provenance and legacy selectors, not required routing inputs.
    aliases = {"lrclib": "A", "netease": "B", "qq": "C"}
    payload = {**payload, "candidates": [
        {**candidate, "source_alias": aliases.get(candidate.get("provider"), "unknown"),
         "candidate_ref": f"{_operation.id}:{index}"}
        for index, candidate in enumerate(payload.get("candidates") or [])
    ]}
    return ActionResult(payload)


def _lyrics_fetch(context: ActionContext, _operation: OperationRecord, model: LyricsFetchInput) -> ActionResult:
    from musicops.resource_refs import succeeded_source

    if model.candidate_ref is None:
        return ActionResult(_require_ok(context.lyrics_provider.fetch(provider=model.provider, provider_id=model.provider_id), "lyrics_fetch_failed", retryable=True))
    search = succeeded_source(context, model.search_operation_id, {"lyrics.search"})
    matches = [row for row in search.result.get("candidates", []) if row.get("candidate_ref") == model.candidate_ref]
    if len(matches) != 1:
        raise ActionFailure("lyrics_candidate_ref_invalid")
    selected = matches[0]
    if selected.get("provider") not in {"lrclib", "netease", "qq"} or not selected.get("provider_id"):
        raise ActionFailure("lyrics_candidate_ref_invalid")
    payload = _require_ok(context.lyrics_provider.fetch(provider=selected["provider"], provider_id=selected["provider_id"]), "lyrics_fetch_failed", retryable=True)
    identity = payload.get("identity") or {}
    if payload.get("provider", selected["provider"]) != selected["provider"] or str(payload.get("provider_id", selected["provider_id"])) != str(selected["provider_id"]):
        raise ActionFailure("lyrics_candidate_binding_conflict")
    if not _identity_compatible(selected, identity):
        raise ActionFailure("lyrics_candidate_identity_conflict")
    return ActionResult({**payload, "search_operation_id": search.id, "candidate_ref": model.candidate_ref,
                         "source_alias": selected.get("source_alias"),
                         "identity": {key: identity.get(key) or selected.get(key) or "" for key in ("title", "artist", "album")}})


def _lyrics_translate(context: ActionContext, operation: OperationRecord, model: LyricsTranslateInput) -> ActionResult:
    from musicops.translation_resource import canonical_translation_source

    canonical, digest, identity, provenance = canonical_translation_source(context, model.source_operation_id)
    if model.source_sha256 and digest != model.source_sha256.lower():
        raise ActionFailure("canonical_sha256_mismatch")
    context.raise_if_cancel_requested(operation.id)
    try:
        result = context.lyrics_translator.translate(canonical_lrc=canonical, canonical_sha256=digest,
                                                     identity=identity, provenance=provenance, model=model.model)
    except (TranslationError, ValueError) as exc:
        raise ActionFailure(str(exc), retryable=False) from exc
    context.raise_if_cancel_requested(operation.id)
    return ActionResult({"ok": True, "source_operation_id": model.source_operation_id,
                         "identity": identity, "provenance": provenance, **result})


def _lyrics_resolve_masks(
    context: ActionContext,
    _operation: OperationRecord,
    model: ResolveMaskedLyricsInput,
) -> ActionResult:
    source = context.store.get_operation(model.canonical_source_operation_id)
    if source is None:
        raise ActionFailure("canonical_lyrics_operation_not_found")
    if source.action != "lyrics.fetch":
        raise ActionFailure("canonical_lyrics_operation_action_mismatch")
    if source.status != "succeeded" or not source.result:
        raise ActionFailure("canonical_lyrics_operation_not_succeeded")
    canonical_lrc = str(source.result.get("canonical_lrc") or "").strip()
    actual_sha256 = hashlib.sha256(canonical_lrc.encode("utf-8")).hexdigest()
    if (
        not canonical_lrc
        or actual_sha256 != model.canonical_lrc_sha256.lower()
        or str(source.result.get("canonical_lrc_sha256") or "").lower() != actual_sha256
    ):
        raise ActionFailure("canonical_lrc_sha256_mismatch")

    provider = str(source.result.get("provider") or source.input.get("provider") or "")
    provider_id = str(source.result.get("provider_id") or source.input.get("provider_id") or "")
    identity = model.music_identity.model_dump(mode="json")
    accepted_refs = {f"{provider}:{provider_id}"}
    if source.result.get("candidate_ref"):
        accepted_refs.add(source.result["candidate_ref"])
    if (
        identity.get("source_kind") != "provider"
        or identity.get("source_ref") not in accepted_refs
    ):
        raise ActionFailure("canonical_music_identity_source_mismatch")
    identity_operation = context.store.get_operation(model.identity_evidence_operation_id)
    if identity_operation is None:
        raise ActionFailure("lyrics_identity_operation_not_found")
    if identity_operation.action != "lyrics.search":
        raise ActionFailure("lyrics_identity_operation_action_mismatch")
    if identity_operation.status != "succeeded" or not identity_operation.result:
        raise ActionFailure("lyrics_identity_operation_not_succeeded")
    if identity.get("source_ref") == source.result.get("candidate_ref") and identity_operation.id != source.result.get("search_operation_id"):
        raise ActionFailure("lyrics_identity_evidence_mismatch")
    candidates = list(identity_operation.result.get("candidates") or [])
    matching_candidates = [
        candidate
        for candidate in candidates
        if str(candidate.get("provider") or "") == provider
        and str(candidate.get("provider_id") or "") == provider_id
    ]
    if len(matching_candidates) != 1:
        raise ActionFailure("lyrics_identity_evidence_mismatch")

    identity_warnings = [] if _identity_compatible(identity, matching_candidates[0]) else [{"code": "lyrics_identity_warning", "identity_match": compare_track_identities(identity, matching_candidates[0])}]

    for resolution in model.resolutions:
        if resolution.method != "agent_resolved_with_stt_hint":
            continue
        stt_operation = context.store.get_operation(resolution.stt_operation_id)
        if stt_operation is None:
            raise ActionFailure("stt_operation_not_found")
        if stt_operation.action != "audio.transcribe":
            raise ActionFailure("stt_operation_action_mismatch")
        if stt_operation.status != "succeeded":
            raise ActionFailure("stt_operation_not_succeeded")
        if stt_operation.input.get("purpose") != "masked_lyrics_stt":
            raise ActionFailure("stt_purpose_mismatch")
        if (
            stt_operation.input.get("canonical_source_operation_id") != source.id
            or str(stt_operation.input.get("canonical_lrc_sha256") or "").lower() != actual_sha256
            or stt_operation.input.get("music_identity") != identity
        ):
            raise ActionFailure("stt_lyrics_provenance_mismatch")
    try:
        payload = resolve_masked_lyrics(
            canonical_lrc=canonical_lrc,
            canonical_lrc_sha256=model.canonical_lrc_sha256,
            resolutions=[resolution.model_dump(mode="json") for resolution in model.resolutions],
        )
    except ValueError as exc:
        raise ActionFailure(str(exc)) from exc
    payload.update({
        "canonical_source_operation_id": source.id,
        "canonical_provider": provider,
        "canonical_provider_id": provider_id,
        "warnings": identity_warnings,
        "identity_evidence_operation_id": identity_operation.id,
        "music_identity": identity,
    })
    return ActionResult(payload)


def _audio_transcribe(context: ActionContext, operation: OperationRecord, model: AudioTranscribeInput) -> ActionResult:
    audio_path, source = _resolve_audio_source(context, model)
    payload = context.remote_stt_runner(
        audio_path,
        {"request_id": operation.request_id, "source": source, **model.model_dump()},
    )
    return ActionResult(_require_ok(payload, "audio_transcribe_failed", retryable=True))


def _prepare_staged_import(
    context: ActionContext,
    operation: OperationRecord,
    model: StagedImportPrepareInput,
) -> ActionResult:
    from musicops.normalized_import import prepare_staged_import

    return ActionResult(prepare_staged_import(context, operation, model))


def _temporary_inspect(context: ActionContext, _operation: OperationRecord, model: TemporaryInput) -> ActionResult:
    record = context.store.get_temporary_file(model.temporary_file_id)
    if record is None:
        raise ActionFailure("temporary_file_not_found")
    path = Path(record.path)
    payload = record.to_dict()
    payload["exists"] = path.is_file()
    if path.is_file():
        payload["current_sha256"] = file_facts(path)["sha256"]
    return ActionResult({"ok": True, "temporary_file": payload})


def _temporary_delete(context: ActionContext, _operation: OperationRecord, model: TemporaryInput) -> ActionResult:
    record = context.store.get_temporary_file(model.temporary_file_id)
    if record is None:
        raise ActionFailure("temporary_file_not_found")
    path = Path(record.path).resolve()
    if context.temporary_dir.resolve() not in path.parents:
        raise ActionFailure("temporary_path_outside_root")
    path.unlink(missing_ok=True)
    updated = context.store.mark_temporary_deleted(record.id)
    return ActionResult({"ok": not path.exists(), "temporary_file": updated.to_dict()})


def _staged_preview_item(context: ActionContext, model: StagedImportInput) -> dict[str, Any]:
    from musicops.normalized_import import preview_staged_import

    return preview_staged_import(context, model)


def _approval_for(context: ActionContext, operation: OperationRecord) -> dict[str, Any]:
    if operation.mutation_plan is not None:
        return operation.mutation_plan
    if not operation.approval_id:
        raise ActionFailure("approval_missing")
    approval = context.store.get_approval(operation.approval_id)
    if approval is None:
        raise ActionFailure("approval_missing")
    return approval.preview


def _preview_item(preview: dict[str, Any], index: int) -> dict[str, Any]:
    items = preview.get("items") or []
    if index >= len(items):
        raise ActionFailure("approval_preview_invalid")
    return items[index]


def _snapshot_matches(context: ActionContext, expected: dict[str, Any], file_path: str) -> bool:
    version = expected.get("selected_file_version_sha256")
    if version:
        from musicops.resource_refs import selected_target_version_matches

        if not selected_target_version_matches(context, file_path, version):
            return False
    current = context.library_inspector.file_snapshot(file_path)
    matches = bool(current.get("exists")) == bool(expected.get("exists")) and str(current.get("sha256") or "") == str(expected.get("sha256") or "")
    return matches and (not version or selected_target_version_matches(context, file_path, version))


def _finish_batch(context: ActionContext, results: list[dict[str, Any]]) -> ActionResult:
    succeeded = sum(bool(row.get("ok")) for row in results)
    navidrome: dict[str, Any] | None = None
    if succeeded and context.navidrome_client.configured():
        try:
            navidrome = context.navidrome_client.start_scan()
        except Exception as exc:
            navidrome = {"ok": False, "detail": f"{exc.__class__.__name__}:{exc}"}
    return ActionResult({
        "ok": succeeded == len(results),
        "overall_status": "succeeded" if succeeded == len(results) else "partial_success" if succeeded else "failed",
        "item_count": len(results),
        "succeeded_count": succeeded,
        "failed_count": len(results) - succeeded,
        "results": results,
        "navidrome_refresh": navidrome,
    })


def _resolved_update_lyrics(context: ActionContext, item: LyricsUpdateItem) -> tuple[str, str, dict[str, Any] | None]:
    from musicops.normalized_import import lyrics_for_existing_update
    from musicops.resource_refs import lyrics_resource

    if item.lyrics_source is None:
        text, digest = lyrics_for_existing_update(context, item)
        return text, digest, None
    if item.lyrics_source.type == "lyrics_translation":
        from musicops.translation_resource import translated_resource

        target = context.library_inspector.evidence_for_file(item.file_path, include={"metadata"})
        if not target.get("ok") or not target.get("exists"):
            raise ActionFailure("lyrics_update_target_unavailable")
        text, source = translated_resource(context, item.lyrics_source.operation_id, track=target.get("metadata") or {})
    else:
        text, source = lyrics_resource(context, item.lyrics_source, target_file_path=item.file_path)
    return text, source["sha256"], source


def _resource_failure(index: int, file_path: str, exc: ActionFailure) -> dict[str, Any]:
    return {"ok": False, "index": index, "file_path": file_path, "error": exc.code, "resource_error": exc.to_dict()}


def _check_bound_source(resolved: dict[str, Any] | None, preview_item: dict[str, Any]) -> None:
    if resolved != preview_item.get("resource_source"):
        raise ActionFailure("resource_source_changed")


def _update_metadata(context: ActionContext, operation: OperationRecord, model: UpdateMetadataInput) -> ActionResult:
    preview = _approval_for(context, operation)
    results = []
    for index, patch in enumerate(model.patches):
        expected = _preview_item(preview, index)["before"]
        if not _snapshot_matches(context, expected, patch.file_path):
            results.append({"ok": False, "index": index, "file_path": patch.file_path, "error": "stale_approval"})
            continue
        fields, source = patch.fields, None
        if patch.metadata_source:
            from musicops.resource_refs import metadata_resource

            try:
                fields, source = metadata_resource(context, patch)
                _check_bound_source(source, _preview_item(preview, index))
                if fields != _preview_item(preview, index)["target"]["metadata"]:
                    raise ActionFailure("resource_source_changed")
            except ActionFailure as exc:
                results.append(_resource_failure(index, patch.file_path, exc))
                continue
        result = context.library_inspector.metadata_patch(patches=[{"file_path": patch.file_path, "fields": fields}], apply=True)
        row = (result.get("results") or [result])[0]
        results.append({"index": index, **row, **({"resource_source": source} if source else {})})
    return _finish_batch(context, results)


def _update_lyrics(context: ActionContext, operation: OperationRecord, model: UpdateLyricsInput) -> ActionResult:
    preview = _approval_for(context, operation)
    results = []
    for index, item in enumerate(model.items):
        expected = _preview_item(preview, index)["before"]
        if not _snapshot_matches(context, expected, item.file_path):
            results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "stale_approval"})
            continue
        row_preview = _preview_item(preview, index)
        if item.lyrics_source:
            try:
                lyrics, lyrics_sha256, source = _resolved_update_lyrics(context, item)
                _check_bound_source(source, row_preview)
            except ActionFailure as exc:
                results.append(_resource_failure(index, item.file_path, exc))
                continue
        else:
            lyrics, lyrics_sha256, source = _resolved_update_lyrics(context, item)
        expected_sha256 = str((row_preview.get("target") or {}).get("lyrics_sha256") or "")
        if not expected_sha256 or lyrics_sha256 != expected_sha256:
            results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "stale_lyrics_payload"})
            continue
        row = context.library_inspector.lyrics_write(
            file_path=item.file_path,
            lyrics=lyrics,
            lyrics_sha256=lyrics_sha256,
            reason="approved_musicops_operation",
            apply=True,
            **({"verify_exact": True} if source else {}),
        )
        if MASK_PATTERN.search(lyrics):
            row.setdefault("warnings", []).append({"code": "lyrics_masks_preserved"})
        if source:
            row["resource_source"] = source
        results.append({"index": index, **row})
    return _finish_batch(context, results)


def _update_cover(context: ActionContext, operation: OperationRecord, model: UpdateCoverInput) -> ActionResult:
    preview = _approval_for(context, operation)
    results = []
    for index, item in enumerate(model.items):
        expected = _preview_item(preview, index)["before"]
        if not _snapshot_matches(context, expected, item.file_path):
            results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "stale_approval"})
            continue
        source = None
        if item.cover_source:
            from musicops.resource_refs import cover_resource

            try:
                cover_data, media_type, source = cover_resource(context, item.cover_source, target_file_path=item.file_path)
                _check_bound_source(source, _preview_item(preview, index))
                digest = source["sha256"]
            except ActionFailure as exc:
                results.append(_resource_failure(index, item.file_path, exc))
                continue
        else:
            try:
                cover_data = base64.b64decode(item.cover_base64, validate=True)
            except (ValueError, TypeError):
                results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "invalid_cover_base64"})
                continue
            media_type, digest = item.media_type, item.cover_sha256
        row = context.library_inspector.cover_write(
            file_path=item.file_path,
            cover_data=cover_data,
            media_type=media_type,
            cover_sha256=digest,
        )
        results.append({"index": index, **row, **({"resource_source": source} if source else {})})
    return _finish_batch(context, results)


def _move(context: ActionContext, operation: OperationRecord, model: MoveInput) -> ActionResult:
    preview = _approval_for(context, operation)
    results = []
    for index, item in enumerate(model.items):
        row_preview = _preview_item(preview, index)
        if not _snapshot_matches(context, row_preview["before"], item.file_path):
            results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "stale_approval"})
            continue
        target = context.library_inspector.file_snapshot(item.target_file_path)
        if bool(target.get("exists")) != bool((row_preview.get("target_before") or {}).get("exists")):
            results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "stale_target"})
            continue
        results.append({"index": index, **context.library_inspector.move_file(**item.model_dump())})
    return _finish_batch(context, results)


def _delete(context: ActionContext, operation: OperationRecord, model: DeleteInput) -> ActionResult:
    preview = _approval_for(context, operation)
    results = []
    for index, item in enumerate(model.items):
        expected = _preview_item(preview, index)["before"]
        if not _snapshot_matches(context, expected, item.file_path):
            results.append({"ok": False, "index": index, "file_path": item.file_path, "error": "stale_approval"})
            continue
        results.append({"index": index, **context.library_inspector.delete_file(file_path=item.file_path)})
    return _finish_batch(context, results)


def _add(context: ActionContext, operation: OperationRecord, model: AddInput) -> ActionResult:
    preview = _approval_for(context, operation)
    results = []
    for index, item in enumerate(model.items):
        row_preview = _preview_item(preview, index)
        record = context.store.get_temporary_file(item.temporary_file_id)
        target = context.library_inspector.file_snapshot(item.target_file_path)
        if (
            record is None
            or record.deleted_at is not None
            or record.expires_at <= time.time()
            or record.sha256 != str((row_preview.get("source") or {}).get("sha256") or "")
        ):
            results.append({"ok": False, "index": index, "target_file_path": item.target_file_path, "error": "stale_temporary_source"})
            continue
        if bool(target.get("exists")) != bool((row_preview.get("target_before") or {}).get("exists")):
            results.append({"ok": False, "index": index, "target_file_path": item.target_file_path, "error": "stale_target"})
            continue
        result = context.library_inspector.add_file(source_path=Path(record.path), target_file_path=item.target_file_path, expected_sha256=record.sha256)
        if result.get("ok"):
            Path(record.path).unlink(missing_ok=True)
            context.store.mark_temporary_deleted(record.id)
        results.append({"index": index, **result})
    return _finish_batch(context, results)


def _staged_import(context: ActionContext, operation: OperationRecord, model: StagedImportInput) -> ActionResult:
    from musicops.normalized_import import publish_staged_import

    return ActionResult(publish_staged_import(context, operation, model))


REFERENCE_TARGET_ACTIONS = {"library.update_metadata", "library.update_lyrics", "library.update_cover"}


def bind_mutation_targets(model: BaseModel, preview: dict[str, Any]) -> BaseModel:
    """Use the path pinned in the preview, never re-resolve a mutable search at execution."""
    field = "patches" if isinstance(model, UpdateMetadataInput) else "items"
    bound = []
    for index, item in enumerate(getattr(model, field)):
        if item.target is not None:
            row = _preview_item(preview, index)
            path = row.get("file_path")
            before = row.get("before") or {}
            if (row.get("target_ref") != item.target.model_dump()
                    or not isinstance(path, str) or not path
                    or before.get("file_path") != path or not before.get("exists")
                    or not before.get("sha256")
                    or not before.get("selected_file_version_sha256")):
                raise ActionFailure("resource_target_binding_invalid")
            item = item.model_copy(update={"file_path": path})
        bound.append(item)
    return model.model_copy(update={field: bound})


def _mutation_target_snapshot(context: ActionContext, item: LibraryMutationTarget) -> tuple[Any, dict[str, Any], dict[str, Any]]:
    if item.target is None:
        return item, context.library_inspector.file_snapshot(item.file_path), {}
    from musicops.resource_refs import snapshot_selected_target

    path, snapshot = snapshot_selected_target(context, item.target)
    return item.model_copy(update={"file_path": path}), snapshot, {"target_ref": item.target.model_dump()}


def build_mutation_preview(context: ActionContext, model: BaseModel, *, action: str) -> dict[str, Any]:
    rows: list[dict[str, Any]] = []
    if action == "library.update_metadata":
        for item in getattr(model, "patches"):
            item, before, target_binding = _mutation_target_snapshot(context, item)
            fields, source = item.fields, None
            if item.metadata_source:
                from musicops.resource_refs import metadata_resource

                fields, source = metadata_resource(context, item)
            row = {"file_path": item.file_path, "before": before, "target": {"metadata": fields}, **target_binding}
            if source:
                row["resource_source"] = source
            rows.append(row)
    elif action == "library.update_lyrics":
        for item in getattr(model, "items"):
            item, before, target_binding = _mutation_target_snapshot(context, item)
            lyrics, lyrics_sha256, source = _resolved_update_lyrics(context, item)
            if source is None:
                current = context.library_inspector.evidence_for_file(item.file_path, include={"lyrics_text"})
                current_text = str((current.get("lyrics") or {}).get("text") or "")
                if current_text:
                    before.setdefault("lyrics", {})["text"] = current_text
            rows.append({
                **({"resource_source": source} if source else {}),
                **target_binding,
                "file_path": item.file_path,
                "before": before,
                "warnings": [{"code": "lyrics_masks_preserved"}] if MASK_PATTERN.search(lyrics) else [],
                "target": {
                    "lyrics_sha256": lyrics_sha256,
                    "length": len(lyrics),
                    "line_count": len(lyrics.splitlines()),
                    **({} if source else {"lyrics_text": lyrics}),
                },
            })
    elif action == "library.update_cover":
        for item in getattr(model, "items"):
            item, before, target_binding = _mutation_target_snapshot(context, item)
            if item.cover_source:
                from musicops.resource_refs import cover_resource

                _, media_type, source = cover_resource(
                    context, item.cover_source, target_file_path=item.file_path, validate_image=True,
                )
                rows.append({
                    "file_path": item.file_path, "before": before, "resource_source": source, **target_binding,
                    "target": {"cover_sha256": source["sha256"], "media_type": media_type},
                })
            else:
                rows.append({
                    "file_path": item.file_path,
                    "before": before,
                    **target_binding,
                    "target": {
                        "cover_sha256": item.cover_sha256.lower(),
                        "media_type": item.media_type,
                        "data_uri": f"data:{item.media_type};base64,{item.cover_base64}",
                    },
                })
    elif action == "library.move":
        for item in getattr(model, "items"):
            rows.append({
                "file_path": item.file_path,
                "before": context.library_inspector.file_snapshot(item.file_path),
                "target_file_path": item.target_file_path,
                "target_before": context.library_inspector.file_snapshot(item.target_file_path),
            })
    elif action == "library.delete":
        for item in getattr(model, "items"):
            rows.append({"file_path": item.file_path, "before": context.library_inspector.file_snapshot(item.file_path), "permanent": True})
    elif action == "library.import":
        rows.append(_staged_preview_item(context, model))
    elif action == "library.add":
        for item in getattr(model, "items"):
            temporary = context.store.get_temporary_file(item.temporary_file_id)
            if temporary is None:
                raise ActionFailure("temporary_file_not_found", detail={"temporary_file_id": item.temporary_file_id})
            if temporary.deleted_at is not None or temporary.expires_at <= time.time():
                raise ActionFailure("temporary_file_unavailable", detail={"temporary_file_id": item.temporary_file_id})
            path = Path(temporary.path).resolve()
            if context.temporary_dir.resolve() not in path.parents or not path.is_file():
                raise ActionFailure("temporary_source_invalid", detail={"temporary_file_id": item.temporary_file_id})
            current = file_facts(path)
            if str(current.get("sha256") or "") != temporary.sha256:
                raise ActionFailure("temporary_source_stale", detail={"temporary_file_id": item.temporary_file_id})
            rows.append({
                "temporary_file_id": item.temporary_file_id,
                "import_profile": "audio_only",
                "source": temporary.to_dict(),
                "target_file_path": item.target_file_path,
                "target_before": context.library_inspector.file_snapshot(item.target_file_path),
            })
    else:
        raise ActionFailure("preview_not_supported")
    batch_sha256 = hashlib.sha256(_canonical_json(rows).encode("utf-8")).hexdigest()
    return {
        "action": action,
        "authoritative_source": "musicops_server_current_state",
        "item_count": len(rows),
        "fixed_batch_sha256": batch_sha256,
        "recommended_display": "html" if len(rows) > 1 or action in {"library.import", "library.update_lyrics", "library.update_cover"} else "chat",
        "permanent_delete": action == "library.delete",
        "items": rows,
    }


def build_registry() -> dict[str, Action]:
    actions = [
        Action("library.search", LibrarySearchInput, _library_search),
        Action("library.read", LibraryReadInput, _library_read, resources=lambda model: _library_resource(model, "read")),
        Action("library.album_diagnose", AlbumDiagnoseInput, _album_diagnose),
        Action("library.album_metadata_audit", AlbumMetadataAuditInput, _audit_album_metadata),
        Action("navidrome.search", NavidromeSearchInput, _navidrome_search, availability=_navidrome_available),
        Action("navidrome.verify", NavidromeVerifyInput, _navidrome_verify, availability=_navidrome_available),
        Action("navidrome.refresh", NoInput, _navidrome_refresh, risk="service_refresh", availability=_navidrome_available),
        Action(
            "download.search", DownloadSearchInput, _download_search, risk="external_service",
            availability=_vmomo_available, lease_recovery_safe=False, max_attempts=1,
        ),
        Action(
            "download.inspect", DownloadInspectInput, _download_inspect,
            risk="external_service", confirmation_policy="explicit_intent_sufficient",
            availability=_vmomo_available, lease_recovery_safe=False, max_attempts=1,
        ),
        Action("download.fetch", DownloadFetchInput, _download_fetch, risk="temporary_download", availability=_vmomo_available, lease_recovery_safe=False, max_attempts=1),
        Action("metadata.search", MetadataSearchInput, _metadata_search, risk="external_service", availability=_metadata_available),
        Action("metadata.fetch", MetadataFetchInput, _metadata_fetch, risk="external_service", availability=_metadata_available),
        Action("lyrics.search", LyricsSearchInput, _lyrics_search, risk="external_service"),
        Action("lyrics.fetch", LyricsFetchInput, _lyrics_fetch, risk="external_service"),
        Action("lyrics.translate", LyricsTranslateInput, _lyrics_translate, risk="external_service",
               confirmation_policy="explicit_intent_sufficient", availability=_translation_available,
               data_handling={"boundary": "configured_external_processor", "payload_classes": ["lyric_records", "track_identity", "owner_translation_preferences"], "purposes": ["authorized_lyrics_translation"]},
               lease_recovery_safe=False, max_attempts=1),
        Action(
            "lyrics.resolve_masks",
            ResolveMaskedLyricsInput,
            _lyrics_resolve_masks,
            operation_profile="masked_lyrics_resolution",
        ),
        Action(
            "audio.transcribe",
            AudioTranscribeInput,
            _audio_transcribe,
            risk="external_service",
            confirmation_policy="explicit_intent_sufficient",
            data_handling={
                "boundary": "configured_external_processor",
                "payload_classes": ["bounded_audio_clip"],
                "purposes": ["content_rating_stt", "masked_lyrics_stt"],
            },
            resources=_audio_resource,
        ),
        Action("temporary.inspect", TemporaryInput, _temporary_inspect),
        Action("temporary.delete", TemporaryInput, _temporary_delete, risk="temporary_delete", lease_recovery_safe=False, max_attempts=1),
        Action(
            "library.import.prepare",
            StagedImportPrepareInput,
            _prepare_staged_import,
            risk="temporary_mutation",
            operation_profile="normalized_staged",
            lease_recovery_safe=False,
            max_attempts=1,
            resources=_prepare_import_resources,
        ),
        Action(
            "library.import",
            StagedImportInput,
            _staged_import,
            risk="library_mutation",
            requires_approval=True,
            operation_profile="normalized_staged",
            lease_recovery_safe=False,
            max_attempts=1,
            resources=_staged_import_resources,
        ),
        Action("library.update_metadata", UpdateMetadataInput, _update_metadata, risk="library_mutation", requires_approval=True, lease_recovery_safe=False, max_attempts=1, resources=lambda model: _library_resource(model, "write")),
        Action("library.update_lyrics", UpdateLyricsInput, _update_lyrics, risk="library_mutation", requires_approval=True, lease_recovery_safe=False, max_attempts=1, resources=lambda model: _library_resource(model, "write")),
        Action("library.update_cover", UpdateCoverInput, _update_cover, risk="library_mutation", requires_approval=True, lease_recovery_safe=False, max_attempts=1, resources=lambda model: _library_resource(model, "write")),
        Action("library.move", MoveInput, _move, risk="library_mutation", requires_approval=True, lease_recovery_safe=False, max_attempts=1, resources=lambda model: _library_resource(model, "write")),
        Action("library.delete", DeleteInput, _delete, risk="permanent_delete", requires_approval=True, lease_recovery_safe=False, max_attempts=1, resources=lambda model: _library_resource(model, "write")),
        Action(
            "library.add",
            AddInput,
            _add,
            risk="library_mutation",
            requires_approval=True,
            operation_profile="audio_only",
            lease_recovery_safe=False,
            max_attempts=1,
            resources=_add_resources,
        ),
    ]
    for action in actions:
        action.guidance = _action_guidance(action)
        if action.requires_approval:
            action.preview = lambda context, model, action_name=action.name: build_mutation_preview(context, model, action=action_name)
    return {action.name: action for action in actions}


_ACTION_GUIDANCE_OVERRIDES: dict[str, dict[str, Any]] = {
    "library.search": {
        "summary": "Specialist physical-file audit or legacy locator (not ordinary song search).",
        "preconditions": [
            "Use navidrome.search with query for all ordinary discovery, then operate on the selected member. For one known path or song ID use library.read directly; do not locate it again.",
            "scope=locate requires title and artist. Directory enumeration selects filename candidates; up to max_tag_reads have their tags checked. A miss is inconclusive because other filenames are outside this evidence scope.",
            "scope=complete requires match_mode=all. It can read every eligible audio file within the library's searchable directories, up to max_scanned. Hidden service directories and symlinks are excluded. A complete miss requires search_exhaustive=true, partial=false, and no metadata errors. This observes a live traversal without snapshot isolation.",
            "Only use this Action when physical coverage is specifically needed. Supply explicit scope. Legacy calls without scope can scan all tags.",
        ],
        "returns": [
            "results[].file_path, metadata, duration and warnings",
            "scope, scanned_count, metadata_read_count, directory_count, partial, search_exhaustive and match_status",
        ],
        "example": {
            "input": {"title": "Example Song", "artist": "Example Artist", "scope": "locate", "match_mode": "any"},
            "request_id": "example-library-search-001",
        },
    },
    "library.read": {
        "summary": "Read live evidence for one file using a library path, indexed song ID, or retained search member.",
        "preconditions": [
            "Supply exactly one of file_path, index_song_id, or source. For source, supply operation_id and member from a succeeded search. Use the returned Navidrome song ID or a verified library search file_path.",
            "A known file_path reads directly without Navidrome. An index ID uses one current getSong, then checks the mapped path or bounded filename candidates by size and tags. No recursive tag search is implicit.",
            "A retained result is checked against its identity evidence. Missing, stale, ambiguous and unresolvable index mappings remain inconclusive. Only an absent exact file path is definitive within that path.",
        ],
        "returns": [
            "match_status, location_status, file identity and requested live evidence on success",
            "index_record and index_audio_comparison for a verified index lookup; indexed and live audio values can disagree",
            "With metadata selected, date_tags includes format-specific date tags and patch support. Selected actual audio properties have evidence_source=live_file and unknown values are null.",
        ],
        "example": {
            "input": {"index_song_id": "example-song-id", "include": ["audio"]},
            "request_id": "example-library-read-001",
        },
    },
    "library.album_diagnose": {
        "summary": "Compare library file metadata with the intended release and optionally inspect selected Navidrome album groups.",
        "preconditions": [
            "For normal album diagnosis supply candidate_source from a selected indexed album or candidate_paths. Omitting both may scan the physical library; use that only for an intentional audit.",
            "Select or exclude returned member IDs explicitly. For library.search use result file paths; for navidrome.search use result song IDs. Unverified filename candidates are excluded.",
            "Use metadata_operation_id for canonical tracks from a matching succeeded metadata.fetch release, or supply canonical_tracks directly.",
        ],
        "dependencies": [
            "Search scope, limits and unresolved members remain visible. Missing tracks are relative to verified selected files. An empty selection does not scan the library.",
            "Current song IDs are revalidated. A missing ID stays unresolved. Virtual paths use one bounded lookup and require a unique filename, size and tag match.",
        ],
        "example": {
            "input": {"album": "Example Album", "artist": "Example Artist",
                      "candidate_source": {"operation_id": "op_example_search"}},
            "request_id": "example-album-diagnosis-001",
        },
        "returns": ["File metadata with date_tags, canonical differences, dry-run repair suggestions; optional index_group_evidence with observed album IDs, scan status, and unknowns. A release-date difference includes the corresponding file and patch field."],
        "side_effects": ["Read-only. The index grouping is a separate observation from release identity; no repair is applied."],
    },
    "navidrome.search": {
        "summary": "Find music by keywords or list a selected album; returns related indexed candidates and audio quality.",
        "preconditions": [
            "For ordinary search supply query (song, artist, album, or partial keywords). Select a relevant returned song ID; no second exact search is needed. Legacy title/artist/album fields apply strict equality and are not discovery. Use album_id for a selected album; audio filters and bitrate sorting remain available.",
            "Index work makes no file tag reads. Filtering and sorting cover observed rows under max_index_rows and a 15-second budget. partial=true indicates incomplete coverage. Use next_offset to page the observed set; each request observes a mutable index.",
            "Use library.read with index_song_id or a retained result member to verify one live file. An index miss leaves disk presence unknown.",
        ],
        "returns": [
            "evidence_source=navidrome_index. reported_path_kind describes the path syntax, which may be absolute or relative/virtual. Treat it as index evidence and pass the song ID to library.read.",
            "results[].bitRate (kbps), samplingRate (Hz), bitDepth (bits per sample), suffix, size (bytes), duration (seconds), and path.",
            "Missing or invalid audio properties are null. Missing path remains an empty string.",
            "For filtered results, indexed_match_count, partial, incomplete_reason, index_requests and next_offset describe the observed scope. GET the result with view=tracks for identity and audio fields only.",
        ],
        "example": {
            "input": {"query": "Example Song Example Artist", "limit": 20},
            "request_id": "example-navidrome-search-001",
            "note": "Fictitious read-only example",
        },
    },
    "navidrome.verify": {
        "summary": "Verify an indexed path and optionally its current album group.",
        "preconditions": [
            "Use library.read for live evidence. This action checks one bounded index query, using explicit query, then expected title, then the file path for exact_path.",
            "With Report Real Path configured, a verified MusicOps relative path can match a mapped indexed path. Existing exact index paths and unique_metadata retain their meanings.",
            "expected_album_group reads getAlbum and requires a completed scan and a unique exact-path hit.",
        ],
        "returns": [
            "Path match and optional album_group_evidence with expected and observed group properties and scan status.",
            "verification_status distinguishes verified, not_visible, metadata_mismatch, actual_mismatch and ambiguous.",
            "Read path_reason to distinguish no_candidates, index_root_unmapped and path_mismatch. A search miss does not establish index delay.",
        ],
    },
    "metadata.search": {
        "summary": "Find candidate canonical releases from configured metadata providers.",
        "preconditions": ["Check for duplicates when acquiring music, unless already checked. Skip unrelated library preflight for canonical metadata lookup alone."],
        "dependencies": ["Use the selected candidate provider and release ID with metadata.fetch."],
        "returns": ["provider-scoped release candidates and their provider identifiers"],
    },
    "metadata.fetch": {
        "summary": "Fetch one bound canonical release manifest and optional cover evidence.",
        "preconditions": ["Use the selected provider and release ID from metadata.search or a known authoritative provider release ID. Do not repeat search just to fetch an already identified release."],
        "dependencies": ["Its manifest_sha256 and provider_track_id bind download.fetch and library.import.prepare."],
        "returns": ["manifest, manifest_sha256, tracks, provider identifiers, and optional cover"],
    },
    "download.search": {
        "summary": "Search Vmomo, the sole audio acquisition provider, or explicitly turn one page.",
        "preconditions": [
            "Check known tracks with navidrome.search first. An index miss is inconclusive. Reserve complete tag scans for deliberate audits.",
            "Set query for a fresh first page or page for one explicit previous/next step.",
        ],
        "side_effects": ["Sends a Telegram search or clicks one paging control, which may invalidate prior page bindings."],
        "dependencies": [
            "Use the page's operation ID and candidate_ref with download.inspect or download.fetch.",
            "For pagination use page.search_operation_id and direction when the requested control is available.",
        ],
        "returns": [
            "page version and previous/next availability, candidate_ref, display/version text and same_name_indexes",
            "song_id is a callback fingerprint scoped to a search result.",
            "A provider failure leaves resource availability unknown.",
        ],
        "example": {"input": {"query": "Example Artist Example Song"}, "request_id": "example-vmomo-search"},
    },
    "download.inspect": {
        "summary": "Observe one bound Vmomo candidate and optionally one displayed quality label without transferring audio.",
        "preconditions": [
            "Use a succeeded download.search operation ID and candidate_ref from its result.",
            "For same-name candidates, an expected album must be confirmed. Otherwise a missing album gives no supporting evidence.",
            "Use when the user requests candidate or quality evidence. For an explicit quality, use its exact advertised tier.",
        ],
        "dependencies": ["Use the candidate_ref from the search operation for each inspection."],
        "returns": [
            "For attributable reusable media, pass inspect_ref to download.fetch before inspect_ref_expires_at (Unix seconds).",
            "candidate_identity, quality_selection, interactions, and audio_transferred=false",
            "Check album_evidence and content_version on media candidates. Missing markers are inconclusive. Opposite markers block selection.",
            "default_media_candidates, optional quality_media_candidates, and selected_media if attributable",
            "media file descriptors, declared duration sources and estimated average data rates; verified_audio is null",
            "Attribution failure leaves availability unknown. Review error.detail, including retry_after_seconds, before any new interaction.",
        ],
        "side_effects": ["Clicks the Vmomo candidate and optionally one quality control. The Bot may send media messages."],
        "example": {
            "input": {"search_operation_id": "example-search-operation", "candidate_ref": "0" * 64},
            "request_id": "example-vmomo-inspect",
            "note": "Replace both references with values from the same succeeded search operation.",
        },
    },
    "download.fetch": {
        "summary": "Transfer the exact inspected media by inspect_ref or request one bound candidate from Vmomo.",
        "preconditions": [
            "Prefer inspect_ref from the accepted download.inspect result. It binds one exact document and tier. A displayed button alone cannot select a tier.",
            "Without inspect_ref, supply candidate_index and vmomo_quality plus a versioned search binding. audio_only requires search_msg_id. normalized_staged requires search_operation_id.",
            "normalized_staged always requires metadata_operation_id, manifest_sha256 and provider_track_id. Compare any declared album against expected_album or the canonical album.",
        ],
        "side_effects": ["Transfers to temporary storage. Only the path without inspect_ref clicks Vmomo controls."],
        "dependencies": [
            "inspect_ref uses the original Operation and search snapshot. Conflicting selectors fail. Expired, deleted or changed media requires fresh inspection.",
            "Wait for error.detail.retry_after_seconds on provider_settling or provider_rate_limited. Only the latter also blocks inspect_ref transfers.",
        ],
        "returns": ["temporary_file.temporary_file_id, file hash, selected quality, media description and candidate identity"],
        "example": {
            "input": {"operation_profile": "audio_only", "inspect_ref": "example-inspect-operation"},
            "request_id": "example-fetch-inspected",
        },
    },
    "library.import.prepare": {
        "summary": "Create normalized staged bytes from one downloaded temporary audio file.",
        "preconditions": [
            "The download must be normalized_staged and its temporary source must still be available. Supply download_ref from a succeeded download.fetch to reuse its verified temporary file and manifest binding, or provide the legacy explicit binding fields.",
            "An unopposed Vmomo Explicit title marker supports explicit. Use unknown for uncertainty. For a contrary rating supply bound content_rating_stt_operation_id and a reason based on positive audio evidence.",
            "Supply exactly one of lyrics or lyrics_source. Use a library_file lyrics_source to copy embedded text or type=lyrics_translation with a succeeded lyrics.translate Operation ID for a bound bilingual result.",
            "For original lyrics, supply status=original and source_operation_id from lyrics.fetch; omit source_sha256 and translated_lines.",
            "For translated lyrics, supply status=translated, source_operation_id, canonical source_sha256 and translated_lines; source binding is verified.",
            "For translation_failed, unavailable or instrumental, provide a reason; translation_failed also requires the source Operation.",
            "Optional cover_source replaces the manifest cover and must resolve to a valid image. Use the chosen source path and cover hash from library.read as needed. The original library file can remain in place during preparation.",
            "Use album_artist_override only for the explicitly chosen staged album artist. The manifest digest and bound provider track remain the same.",
        ],
        "dependencies": ["download_ref is bound to one succeeded download.fetch Operation. The server rechecks its temporary-file kind, source operation, expiry, hash and metadata binding. Explicit fields that conflict with the reference are rejected."],
        "returns": ["staged_file.temporary_file_id, target_file_path, staged hash, canonical metadata, resource semantics audit and warnings"],
        "example": {
            "input": {
                "download_ref": "op_example_normalized_fetch",
                "lyrics": {"status": "original", "source_operation_id": "op_example_lyrics"},
                "content_rating": "unknown", "content_rating_reason": "No authoritative rating evidence",
            },
            "request_id": "example-prepare-001",
            "note": "Fictitious identifiers; replace with references from the selected Operations.",
        },
    },
    "library.import": {
        "summary": "Publish one server-generated staged artifact after collision and policy checks.",
        "preconditions": ["Set staged_file_id to library.import.prepare result.staged_file.temporary_file_id."],
        "dependencies": ["The server derives the target and manifest from staging. Optional target_file_path and manifest_sha256 must agree."],
        "returns": ["verified publication result, read-back facts, and Navidrome refresh status"],
    },
    "library.update_metadata": {
        "summary": "Apply explicit metadata field patches to confirmed library paths.",
        "preconditions": [
            "Use target with the selected search Operation ID and song member, or a verified file_path. The server pins the live file before approval. Use library.read date_tags only when date-format support is needed.", RELEASE_DATE_DESCRIPTION,
            "Use fields for explicit values or metadata_source with a succeeded metadata.fetch Operation ID, a unique provider_track_id and an explicit field list. Literals may supplement distinct fields.",
        ],
        "dependencies": ["The selected manifest and field values are bound at submission and rechecked before execution."],
        "example": {
            "input": {"patches": [{"target": {"operation_id": "op_example_search", "member": "example-song-id"}, "metadata_source": {
                "operation_id": "op_example_metadata", "provider_track_id": "example-track", "fields": ["title", "album"],
            }}]},
            "request_id": "example-metadata-reference-001",
        },
        "returns": ["Per-file mutation and file-tag read-back. Use navidrome.verify for separate index confirmation."],
    },
    "library.update_cover": {
        "summary": "Write a selected image to confirmed library paths.",
        "preconditions": [
            "Use target with the selected search Operation ID and song member, or a verified file_path. Supply cover_source (library_file or metadata_fetch), or explicit cover_base64, media_type and SHA-256.",
            "Use a distinct source file; when multiple embedded images exist, select by cover_sha256 from library.read cover.choices. Operation sources must retain the available validated JPEG/PNG.",
        ],
        "dependencies": ["The source SHA-256 is bound during submission and rechecked at execution. Missing, ambiguous, expired and changed sources fail explicitly."],
        "example": {
            "input": {"items": [{"target": {"operation_id": "op_example_search", "member": "example-song-id"}, "cover_source": {
                "type": "library_file", "file_path": "Example Cover Source.flac",
            }}]},
            "request_id": "example-cover-reference-001",
        },
        "returns": ["Per-file cover hash and read-back verification."],
    },
    "library.delete": {
        "summary": "Permanently delete explicitly identified library files.",
        "preconditions": ["Use confirmed live library file paths; index paths and filename candidates alone are insufficient."],
        "returns": ["Per-file deletion result and verification."],
    },
    "lyrics.search": {
        "summary": "Find lyric candidates and select by candidate_ref.",
        "preconditions": ["Compare track title, artist, release and duration. Use the selected candidate_ref with the search Operation ID; no provider-specific routing is necessary. Provider availability does not establish reuse rights."],
        "returns": ["Candidates with source alias, candidate_ref, identity, duration and available provenance."],
    },
    "lyrics.fetch": {
        "summary": "Fetch lyrics using a selected candidate from a succeeded search.",
        "preconditions": ["Supply search_operation_id and candidate_ref from that search. Legacy provider and provider_id remain supported. Process only permitted material."],
        "returns": ["Canonical LRC, any available provider translation, hashes and source binding."],
    },
    "lyrics.translate": {
        "summary": "Translate a bound LRC resource using the configured external model and owner preferences.",
        "preconditions": ["Only translate material permitted for external processing. Read protocol topic=translation for enabled models and default. Pass the succeeded source Operation ID and optionally a model. The server applies the existing preferences. An upstream refusal is terminal; do not retry via another model to evade it."],
        "returns": ["Canonical and bilingual LRC, hashes, selected model, preference digest and source binding. No library write."],
    },
    "library.update_lyrics": {
        "summary": "Write exact lyric text to existing library files under the live mutation policy.",
        "preconditions": [
            "Use target with the selected search Operation ID and song member, or a verified file_path. The server resolves and pins the live file. Bind the intended text to the selected track; no separate locator or exact re-search is needed.",
            "Do not probe this mutation with placeholder lyrics; the server derives and verifies the submitted text hash.",
            "lyrics_source can select a distinct library_file, canonical/translated text from lyrics.fetch, or type=lyrics_translation with the succeeded lyrics.translate Operation ID. The new translation reference checks target identity; no manual text transfer is needed.",
            "For multiple embedded texts choose tag or expected_sha256 from library.read lyrics.choices. Text and LRC are copied verbatim; native binary SYLT is unsupported.",
            "The selected text hash is bound at submission. Missing, ambiguous, expired and changed sources fail explicitly.",
        ],
        "dependencies": ["Supply the chosen search member directly or a known verified path. The server binds the target snapshot before mutation."],
        "returns": ["per-file write result, derived lyric hash, read-back verification, and warnings"],
        "example": {
            "input": {
                "items": [{
                    "target": {"operation_id": "op_example_search", "member": "example-song-id"},
                    "lyrics_source": {"type": "lyrics_fetch", "operation_id": "op_example_lyrics", "variant": "canonical"},
                }]
            },
            "request_id": "example-lyrics-update-001",
            "note": "Fictitious mutation example. Follow the live mutation policy.",
        },
    },
}


def _action_guidance(action: Action) -> dict[str, Any]:
    if action.risk in {"library_mutation", "permanent_delete"}:
        side_effects = ["Writes or deletes files in the server-side music library under the live mutation policy."]
    elif action.risk == "temporary_download":
        side_effects = ["Downloads audio into server-side temporary storage; it does not publish a library file."]
    elif action.risk == "temporary_mutation":
        side_effects = ["Creates or updates server-side temporary artifacts; it does not publish a library file."]
    elif action.risk == "external_service":
        side_effects = ["Calls the configured external provider and may transmit the action's declared data class."]
    else:
        side_effects = ["Reads server-side MusicOps state without writing library files."]
    guidance = {
        "summary": f"Execute {action.name} asynchronously.",
        "preconditions": ["Check availability in the live descriptor before submitting."],
        "dependencies": [],
        "side_effects": side_effects,
        "returns": ["An operation with a terminal status and result or structured error."],
    }
    guidance.update(_ACTION_GUIDANCE_OVERRIDES.get(action.name, {}))
    if action.requires_approval:
        guidance["preconditions"] = list(guidance["preconditions"]) + [
            "The live descriptor determines whether strict approval or personal_auto applies."
        ]
    return guidance




def registry_digest(registry: dict[str, Action], _context: ActionContext | None = None) -> str:
    rows = [registry[name].contract_descriptor() for name in sorted(registry)]
    return hashlib.sha256(_canonical_json(rows).encode("utf-8")).hexdigest()
