"""Task guidance for the authenticated protocol. Contracts stay in the registry."""

from typing import Any


# Keep directory labels short. Details are served only for the selected task.
TOPICS = {
    "files": (
        "Verify files, missing tracks or duplicates",
        ("library.read", "library.search"),
        "For routine lookup use navidrome.search with query. Select a returned member; "
        "use library.read only for requested live properties or file-only information such as lyrics. "
        "An index miss leaves physical presence unknown; do not automatically scan tags. "
        "For an intentional physical-file investigation use library.search with explicit scope: "
        "locate is bounded; complete is a deliberate tag audit. Negative physical evidence "
        "requires search_exhaustive=true, partial=false and no metadata errors.",
    ),
    "quality": (
        "Compare possible audio upgrades without downloading",
        ("navidrome.search", "download.search", "download.inspect"),
        "Find a bounded indexed candidate using the audio filter or bitrate_asc. "
        "Only Vmomo supplies audio. Public discographies can support identity only. "
        "Check artist, recording and edition, supply a reliable expected_album and "
        "require confirmation for same-name alternatives. Search rank or a missing album "
        "cannot confirm identity. Inspect default media first, then a displayed tier only "
        "if needed. Report attribution and unresolved options. Stop when the question is "
        "answered. Never fetch to settle uncertainty or bypass an inspection refusal.",
    ),
    "lyrics": (
        "Check, copy or update embedded lyrics",
        ("library.read", "library.update_lyrics"),
        'For presence alone read the selected file with include=["lyrics_summary"] and stop. '
        "For an existing target use library.update_lyrics with the selected search member directly. lyrics_source can "
        "copy from a distinct library_file selected by tag or hash, or a successful "
        "lyrics.fetch, or use type=lyrics_translation to apply a succeeded lyrics.translate bilingual result. Verify text separately from format, language and description.",
    ),
    "sources": (
        "Find canonical lyrics or resolve masked words",
        ("lyrics.search", "lyrics.fetch", "lyrics.resolve_masks", "audio.transcribe"),
        "Use lyrics.search by title, artist and album as available, then choose a returned "
        "candidate and use lyrics.fetch with its search_operation_id and candidate_ref. Provider-specific selectors are unnecessary. Provenance is retained. "
        "The succeeded lyrics.fetch "
        "Operation ID can be cited as a lyrics resource. Provider availability does not establish "
        "permission to reuse returned text. Resolve directly only when visible text makes the word unambiguous. Bare asterisks "
        "need more than context. If useful and authorized, use one bounded masked_lyrics_stt "
        "observation as a hint, never a rating transcript. Decide against timestamp, token "
        "and canonical bindings. Preserve credits and unresolved masks verbatim. Use the exact "
        "confirmed canonical for translation. Proceed only if the live write contract allows it.",
    ),
    "translation": (
        "Translate canonical lyrics using the owner's style",
        ("lyrics.fetch", "lyrics.translate", "library.update_lyrics"),
        "For permitted material, submit lyrics.translate with the selected canonical source Operation. "
        "Choose an enabled model or omit it for the configured default. The server applies the full owner preferences and assembles bilingual LRC. "
        "Use its Operation ID as type=lyrics_translation in library.update_lyrics or library.import.prepare. "
        "Translation does not publish or overwrite files. Respect source-use constraints and external processor refusals. "
        "Keep third-party translation and generated translation distinct.",
    ),
    "cover": (
        "Inspect or change artwork",
        ("library.read", "library.update_cover"),
        "For advice only, describe selection and review without writing. Confirm edition "
        "and target files. Use the selected search member as target. Read cover_summary and select a specific image by hash if needed. "
        "An existing target accepts a distinct library_file or metadata_fetch cover_source. "
        "Resolve conflicting artwork before applying changes.",
    ),
    "album": (
        "Diagnose album splits, repair tags or track positions",
        ("library.album_diagnose", "library.update_metadata", "navidrome.verify"),
        "Use scoped live evidence and one authoritative edition manifest. Similar names, "
        "locations or display groups alone cannot merge Deluxe, Clean, Explicit, regional "
        "or reissue editions. Use the canonical album owner, authoritative disc and track "
        "map, separate recording and release dates and preserve date precision. Change only "
        "requested fields. Report unrelated differences, unresolved files and missing tracks "
        "within scope. Stop at contract limits. Distinguish verified tags from index convergence.",
    ),
    "acquire": (
        "Select and download an authorized recording",
        ("metadata.search", "metadata.fetch", "download.search", "download.inspect", "download.fetch"),
        "Check for duplicates using ordinary query search, reusing prior results. Establish recording, release, mix and version with release "
        "IDs and track lists. Resolve material ambiguity. Keep the same manifest across tracks "
        "of one edition. Leave missing optional data unset and report material warnings. "
        "Use Vmomo only. Start with the current page and expand when useful, retaining each "
        "page's binding. Compare stronger displayed tiers across compatible candidates before "
        "settling. Consider HQ or default before abandoning a preferred recording. A text "
        "warning alone need not disqualify it. quality_selection_unavailable excludes that "
        "tier for this attempt only. Timeout or ambiguous_media leaves availability open. "
        "Never fetch to bypass inspection. Read error.detail and honor retry_after_seconds. "
        "For retryable=false or binding failures require changed input or evidence. "
        "Prefer an accepted inspect_ref for the same tier. "
        "Reinspect if changed or expired. For direct fetch bind the current page's search "
        "Operation, candidate reference, index and displayed tier or default. Include search "
        "message ID for audio_only. Use normalized_staged with metadata Operation, manifest digest and track "
        "ID unless audio_only is explicitly requested. Transfer retries share the timeout. "
        "Track album progress, report chosen recording, attributed tier, tradeoffs and pending "
        "tracks. Continue independent tracks when blocked.",
    ),
    "rating": (
        "Assess Explicit or Clean evidence",
        ("audio.transcribe", "library.import.prepare"),
        "Reject media marked opposite to the chosen candidate. Missing markers leave the "
        "version unlabeled. A Vmomo Explicit title suffix supports explicit without STT "
        "unless contradicted, including by canonical metadata. If identity is otherwise "
        "resolved, report the conflict and use unknown where allowed or obtain positive "
        "audio evidence. When authorized, bind a bounded content_rating_stt observation to "
        "the same temporary_file.temporary_file_id and supply content_rating_stt_operation_id "
        "and reason. Hearing the token supports uncensored, positive censorship or replacement "
        "supports clean. A miss, empty or failed transcript is inconclusive. If Explicit is "
        "required and the default is disabled, require positive uncensored evidence before "
        "staging. Otherwise leave pending. Report material uncertainty at approval and delivery. "
        "Clean up only that exact temporary ID if authorized, otherwise let it expire.",
    ),
    "import": (
        "Stage and publish an authorized acquisition",
        ("library.import.prepare", "library.import", "navidrome.verify"),
        "Use full contracts for nested inputs. Prefer download_ref. For the explicit fallback "
        "bind temporary_file.temporary_file_id to the matching metadata Operation, manifest "
        "digest and provider track ID. Check existing lyrics and artwork before "
        "upgrading even across paths. Select an existing cover_source or lyrics_source when "
        "appropriate. Choose canonical lyrics, bound translation or an evidenced status. "
        "Treat unknown and unchecked separately. Override album artist only if established. "
        "Review source, staged hash, target, metadata, resource losses, warnings and skipped "
        "items. Confirm the bound target and artifact at approval. Resolve replacement_decision_required "
        "before another write. For an explicitly authorized same-path switch, retain the moved "
        "original as backup through readback and visibility checks. Successful publication "
        "consumes staging and the source download. Use the published file for further edits. "
        "Publication already verifies file hash, metadata, lyrics and artwork; do not repeat those reads "
        "unless investigating a discrepancy. Recheck index visibility separately when relevant, without resubmitting import.",
    ),
    "manage": (
        "Move or permanently delete library files",
        ("library.move", "library.delete"),
        "Verify exact live targets and collisions. Preserve the old version until disposition "
        "is decided. Never infer permanent deletion from an upgrade request.",
    ),
}

PREFERENCES = {
    "quality": "Prefer uncensored recordings, then the highest supported quality among comparable versions.",
    "acquire": (
        "Prefer uncensored recordings first, then the best supported quality (often SQ or "
        "Hi-Res). Positive uncensored evidence on a base title can qualify alongside an "
        "uncontradicted Explicit marker. Use clean or unknown only if the request permits "
        "that tradeoff. Honor hard requirements."
    ),
    "translation": (
        "Write finished idiomatic Simplified Chinese for the whole song. Understand voice, "
        "addressee, agency, relationships, emotional arc, dramatic function, recurring images "
        "and indispensable narrative events. Preserve every Chinese span verbatim and in order, "
        "including mixed lines. Translate all other semantic content including ad-libs and "
        "parentheses. Keep hooks recognizable as register and feeling evolve. Use natural "
        "pronouns or meaningful roles. Compose across adjacent lines while preserving exactly "
        "one translation entry per timestamped canonical record in order. Never regenerate "
        "timestamps, merge, invent or omit records. Preserve the original LRC. "
        "Convey replaceable blunt sexual, medical, racialized, drug, criminal or violent details "
        "through imagery, implication, gesture, atmosphere, relationship or consequence. State "
        "a direct fact only when indispensable to the story. Deepen existing imagery or connections "
        "without adding events, people or plots. Names, brands, numbers and labels may remain. "
        "Use established Simplified Chinese names and place names when available. Copy nonsemantic "
        "vocalizations exactly including case. Preserve unresolved masks. "
        "Emit __MUSICOPS_REMOVE_CREDIT__ alone in the translation entry only for unmistakable "
        "non-lyric credits, personnel, production metadata or title–artist identification. "
        "Only that corresponding canonical credit may be removed by the builder. Translate "
        "ambiguous text normally. Preserve positions of empty lines and section labels per "
        "contract. Review coverage, Chinese spans, credit decisions, indispensable facts, voice, "
        "fidelity and literary quality before delivery."
    ),
}

RELATED = {
    "quality": ("acquire",),
    "lyrics": ("sources", "translation"),
    "sources": ("translation",),
    "translation": ("sources", "import"),
    "acquire": ("quality", "rating", "import"),
    "import": ("rating", "lyrics", "translation", "cover", "manage"),
}

SEMANTICS = {
    "quality": ("vmomo_media", "vmomo_recovery"),
    "acquire": ("inspect_ref", "vmomo_media", "vmomo_recovery"),
    "import": ("download_ref", "staged_file_id", "lyrics", "cover"),
    "lyrics": ("lyrics",),
    "cover": ("cover",),
}


def topic_path(name: str) -> str:
    return f"/protocol?topic={name}"


def topic_view(guide: dict[str, Any], topic: str) -> dict[str, Any]:
    result = {k: guide[k] for k in ("ok", "service", "protocol_version", "git_commit", "schema_digest")}
    if topic == "start":
        return {
            **result,
            "purpose": "MusicOps manages the authorized personal music library. Choose only the relevant topic or contract.",
            "find": (
                "Use navidrome.search with query for ordinary music lookup and duplicates. "
                "Choose a relevant returned member, including version variants; no exact re-search is needed. "
                "Indexed audio can answer routine quality questions when labeled as index evidence. "
                "For live properties or lyrics use library.read. For metadata, lyric or cover edits pass "
                "the selected search member as target. An index miss leaves physical presence unknown; do not automatically scan files."
            ),
            "lookup": "/actions?names=navidrome.search&view=compact",
            "lookup_and_read": "/actions?names=navidrome.search,library.read&view=compact",
            "quick_read": {
                "submit": guide["submit"],
                "observe": guide["operations"]["wait"],
                "active": guide["operations"]["active"],
                "terminal": guide["operations"]["terminal"],
                "result": guide["operations"]["result"],
                "views": {"tracks": guide["operations"]["views"]["tracks"],
                          "evidence": guide["operations"]["views"]["evidence"]},
            },
            "topics": {name: {"for": entry[0], "get": topic_path(name)} for name, entry in TOPICS.items()},
            "catalog": guide["discovery"]["catalog"],
            "contracts": "Use compact for selected actions only. Follow full_contract for nested fields, "
                         "advanced options or validation. Use catalog for other capabilities.",
            "policy": "Discussion stays read-only. Require explicit intent for downloads, writes and "
                      "overwrites, separate explicit authorization for permanent deletion and live "
                      "approval policy throughout. Resolve significant identity or target ambiguity first.",
            "execution": topic_path("execution"),
            "when_ready": "For normal read-only calls quick_read is sufficient. Read execution for writes, approval, cancellation or recovery. Protect approval URLs.",
            "complete_protocol": "/protocol",
        }
    result["start"] = topic_path("start")
    if topic == "execution":
        return {
            **result, **{k: guide[k] for k in ("submit", "operations", "approval")},
            "https": "Reuse the in-memory header within one invocation. With curl --header @- "
                     "reserve stdin for authorization and use --json @FILE for a UTF-8 body only. "
                     "Check HTTP status and structured errors even on nonzero exit.",
        }
    title, actions, advice = TOPICS[topic]
    result.update(
        purpose=title, guidance=advice,
        contracts={a: f"/actions?name={a}&view=compact" for a in actions},
        execution=topic_path("execution"),
    )
    if topic in SEMANTICS:
        result["evidence"] = {k: guide["resource_semantics"][k] for k in SEMANTICS[topic]}
    if topic in PREFERENCES:
        result["owner_preferences"] = PREFERENCES[topic]
    if topic in RELATED:
        result["related"] = {key: topic_path(key) for key in RELATED[topic]}
    return result
