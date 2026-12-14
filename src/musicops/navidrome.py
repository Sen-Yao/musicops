from __future__ import annotations

import hashlib
import os
import random
import string
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from musicops.identity import identity_key


SUBSONIC_NS = "{http://subsonic.org/restapi}"


@dataclass
class NavidromeConfig:
    url: str = "http://192.168.1.6:4533"
    public_url: str = "https://music.senyao.org"
    user: str = "Senyao"
    password: str = ""
    version: str = "1.16.1"
    client: str = "musicops"
    reported_music_root: str = ""

    @classmethod
    def from_env(cls) -> "NavidromeConfig":
        return cls(
            url=os.environ.get("NAVIDROME_URL", "http://192.168.1.6:4533").rstrip("/"),
            public_url=os.environ.get("NAVIDROME_PUBLIC_URL", "https://music.senyao.org").rstrip("/"),
            user=os.environ.get("NAVIDROME_USER", "Senyao"),
            password=os.environ.get("NAVIDROME_PASSWORD", ""),
            version=os.environ.get("NAVIDROME_VERSION", "1.16.1"),
            client=os.environ.get("NAVIDROME_CLIENT", "musicops"),
            reported_music_root=os.environ.get("NAVIDROME_REPORTED_MUSIC_ROOT", ""),
        )


class NavidromeClient:
    """Read-only Navidrome/Subsonic API helper.

    The client never returns the Navidrome password. It may return a short-lived
    Subsonic-style public cover URL because the existing review-page flow embeds
    such URLs in email previews; callers must avoid logging full URLs if that is
    considered sensitive in their context.
    """

    def __init__(self, config: NavidromeConfig | None = None, opener=None):
        self.config = config or NavidromeConfig.from_env()
        self.opener = opener or urllib.request.urlopen

    def configured(self) -> bool:
        return bool(self.config.password)

    def _auth(self) -> dict[str, str]:
        salt = "".join(random.choices(string.digits, k=6))
        token = hashlib.md5((self.config.password + salt).encode("utf-8")).hexdigest()
        return {"u": self.config.user, "t": token, "s": salt, "v": self.config.version, "c": self.config.client}

    def _request_text(self, endpoint: str, params: dict[str, Any] | None = None, *, timeout: float = 15) -> str:
        if not self.configured():
            raise RuntimeError("navidrome_not_configured")
        query_params = self._auth()
        if params:
            query_params.update({k: str(v) for k, v in params.items() if v is not None})
        query = urllib.parse.urlencode(query_params)
        url = f"{self.config.url}/rest/{endpoint}?{query}"
        with self.opener(urllib.request.Request(url), timeout=timeout) as response:
            return response.read().decode("utf-8")

    def start_scan(self) -> dict[str, Any]:
        try:
            xml_text = self._request_text("startScan.view")
            root = ET.fromstring(xml_text)
        except Exception as exc:
            return {"ok": False, "error_type": exc.__class__.__name__, "detail": str(exc)}
        status = root.get("status") or ""
        return {"ok": status.lower() == "ok", "status": status}

    def search_songs(self, query: str, count: int = 5) -> list[dict[str, Any]]:
        xml_text = self._request_text("search3.view", {"query": query, "songCount": count})
        root = ET.fromstring(xml_text)
        if root.get("status") != "ok":
            raise RuntimeError("navidrome_search_failed")
        return [_song_row(song) for song in root.findall(f".//{SUBSONIC_NS}song")]

    def browse_songs(
        self,
        *,
        query: str,
        suffix: str | None,
        min_bitrate_kbps: int | None,
        max_bitrate_kbps: int | None,
        sort: str,
        limit: int,
        offset: int,
        max_index_rows: int,
        fields: dict[str, str] | None = None,
        album_id: str | None = None,
    ) -> dict[str, Any]:
        """Read OpenSubsonic index pages with a row and time budget."""
        start = time.monotonic()
        deadline = start + 15
        seen: set[str] = set()
        matches: list[dict[str, Any]] = []
        rows_observed = 0
        requests = 0
        incomplete_reason = "index_row_budget"
        qualifiers = {key: identity_key(value) for key, value in (fields or {}).items()}
        term = query or next(iter((fields or {}).values()), "")
        while rows_observed < max_index_rows:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                incomplete_reason = "index_time_budget"
                break
            page_size = min(1000, max_index_rows - rows_observed)
            requests += 1
            try:
                if album_id is None:
                    text = self._request_text("search3.view", {
                        "query": term, "songCount": page_size, "songOffset": rows_observed,
                        "artistCount": 0, "albumCount": 0,
                    }, timeout=remaining)
                    root = ET.fromstring(text)
                    result = root.find(f"./{SUBSONIC_NS}searchResult3")
                    if root.get("status") != "ok" or result is None:
                        raise ValueError("navidrome_search_failed")
                    songs = result.findall(f"./{SUBSONIC_NS}song")
                    if len(songs) > page_size:
                        raise ValueError("navidrome_page_limit_ignored")
                    exhausted = len(songs) < page_size
                else:
                    root = ET.fromstring(self._request_text("getAlbum.view", {"id": album_id}, timeout=remaining))
                    album = root.find(f"./{SUBSONIC_NS}album")
                    error = root.find(f"./{SUBSONIC_NS}error")
                    if root.get("status") == "failed" and error is not None and error.get("code") == "70":
                        songs = []
                    elif root.get("status") == "ok" and album is not None and album.get("id") == album_id:
                        songs = album.findall(f"./{SUBSONIC_NS}song")
                    else:
                        raise ValueError("navidrome_album_lookup_failed")
                    exhausted = len(songs) <= max_index_rows
                    songs = songs[:max_index_rows]
            except (OSError, ET.ParseError, ValueError, RuntimeError) as exc:
                if not rows_observed:
                    return {"ok": False, "error_type": type(exc).__name__, "index_requests": requests}
                incomplete_reason = "index_page_unavailable"
                break
            duplicate = False
            rows_observed += len(songs)
            for element in songs:
                identifier = element.get("id")
                if not identifier or identifier in seen:
                    duplicate = True
                    continue
                seen.add(identifier)
                song = _song_row(element)
                if any(identity_key(song.get(key)) != value for key, value in qualifiers.items()):
                    continue
                bitrate = song["bitRate"]
                if suffix is not None and str(song.get("suffix") or "").casefold() != suffix:
                    continue
                if min_bitrate_kbps is not None and (bitrate is None or bitrate < min_bitrate_kbps):
                    continue
                if max_bitrate_kbps is not None and (bitrate is None or bitrate > max_bitrate_kbps):
                    continue
                matches.append(song)
            if duplicate:
                incomplete_reason = "index_page_changed_or_repeated"
                break
            if exhausted:
                incomplete_reason = None
                break
            if album_id is not None:
                break

        if sort != "relevance":
            direction = -1 if sort == "bitrate_desc" else 1
            matches.sort(key=lambda row: (
                row["bitRate"] is None, direction * (row["bitRate"] or 0), row["id"],
            ))
        selected = matches[offset:offset + limit]
        return {
            "ok": True,
            "query": query,
            **({"fields": fields} if fields else {}),
            **({"album_id": album_id} if album_id is not None else {}),
            "evidence_source": "navidrome_index",
            "path_kind": "index_record",
            "results": selected,
            "result_count": len(selected),
            "indexed_match_count": len(matches),
            "index_rows_observed": rows_observed,
            "index_requests": requests,
            "elapsed_seconds": round(time.monotonic() - start, 6),
            "scope": "indexed_album" if album_id is not None else "accessible_navidrome_index",
            "index_coverage": "album_response" if album_id is not None else "search3_candidates",
            "partial": incomplete_reason is not None,
            "incomplete_reason": incomplete_reason,
            "index_snapshot": False,
            "match_status": "found" if matches else ("inconclusive" if incomplete_reason else "not_found_in_index"),
            "sort": sort,
            "limit": limit,
            "offset": offset,
            "next_offset": offset + limit if len(matches) > offset + limit else None,
        }

    def song_by_id(self, song_id: str) -> dict[str, Any]:
        try:
            root = ET.fromstring(self._request_text("getSong.view", {"id": song_id}))
        except Exception as exc:
            return {"ok": False, "error_type": type(exc).__name__}
        if root.get("status") != "ok":
            error = root.find(f".//{SUBSONIC_NS}error")
            if error is not None and error.get("code") == "70":
                return {"ok": True, "song": None}
            return {"ok": False, "error_type": "navidrome_lookup_failed"}
        rows = root.findall(f".//{SUBSONIC_NS}song")
        if len(rows) != 1 or rows[0].get("id") != song_id:
            return {"ok": False, "error_type": "index_identity_unconfirmed"}
        return {"ok": True, "song": _song_row(rows[0])}

    def album_identity_by_id(self, album_id: str) -> dict[str, Any]:
        try:
            root = ET.fromstring(self._request_text("getAlbum.view", {"id": album_id}))
            element = root.find(f".//{SUBSONIC_NS}album")
        except Exception as exc:
            return {"album_id": album_id, "status": "unavailable", "error_type": type(exc).__name__}
        if root.get("status") != "ok" or element is None or element.get("id") != album_id:
            return {"album_id": album_id, "status": "unconfirmed"}
        date = element.find(f"{SUBSONIC_NS}releaseDate")
        release_date = element.get("releaseDate") or ""
        if date is not None and date.get("year"):
            release_date = date.get("year")
            for field in ("month", "day"):
                if not date.get(field):
                    break
                release_date += "-" + date.get(field).zfill(2)
        return {
            "album_id": album_id, "status": "observed",
            "album": element.get("name") or "",
            "album_artist": element.get("artist") or "",
            "album_artist_id": element.get("artistId") or "",
            "musicbrainz_album_id": element.get("musicBrainzId") or element.get("musicBrainzAlbumId") or "",
            "album_version": element.get("albumVersion") or "",
            "release_date": release_date,
            "release_date_reported": bool(release_date),
            "year": element.get("year") or "",
        }

    def selected_album_group_evidence(self, song_ids: list[str]) -> dict[str, Any]:
        """Compare current album IDs and available group evidence for explicitly selected index rows."""
        songs = []
        unavailable = []
        for song_id in dict.fromkeys(song_ids):
            lookup = self.song_by_id(song_id)
            song = lookup.get("song")
            if not lookup.get("ok") or not song or not song.get("albumId"):
                unavailable.append({"song_id": song_id, "status": "unconfirmed_or_missing"})
                continue
            songs.append(song)
        return self.observed_album_group_evidence(songs, unavailable)

    def observed_album_group_evidence(
        self, songs: list[dict[str, Any]], unavailable: list[dict[str, Any]],
    ) -> dict[str, Any]:
        groups = {
            album_id: self.album_identity_by_id(album_id)
            for album_id in dict.fromkeys(song["albumId"] for song in songs)
        }
        scanning = self.scan_in_progress()
        complete = not unavailable and len(songs) >= 2 and all(group["status"] == "observed" for group in groups.values())
        differences = []
        for field in ("album", "album_artist", "album_artist_id", "musicbrainz_album_id", "album_version", "release_date"):
            values = [{"album_id": group["album_id"], "value": group.get(field) or None} for group in groups.values()]
            if len({row["value"] for row in values}) > 1:
                differences.append({
                    "field": field, "values": values,
                    "evidence_source": "navidrome_getAlbum",
                    "has_unreported_value": any(row["value"] is None for row in values),
                })
        split = len(groups) > 1
        return {
            "evidence_source": "navidrome_index",
            "scope": "selected_index_songs",
            "observation_status": "scan_in_progress" if scanning is True else ("observed" if complete and scanning is False else "inconclusive"),
            "scan_in_progress": scanning,
            "songs": songs, "groups": list(groups.values()), "unavailable": unavailable,
            "split_observed": split,
            "same_group_observed": complete and not split and bool(groups) and scanning is False,
            "group_field_differences": differences,
            "possible_grouping_fields": ["musicbrainz_album_id", "album_artist_id", "album", "album_version", "release_date"],
            "grouping_configuration_verified": False,
            "release_identity_authority": "index_observation_only",
        }

    def scan_in_progress(self) -> bool | None:
        try:
            root = ET.fromstring(self._request_text("getScanStatus.view"))
            scan = root.find(f".//{SUBSONIC_NS}scanStatus")
            value = scan.get("scanning") if root.get("status") == "ok" and scan is not None else None
            return {"true": True, "false": False}.get(value)
        except Exception:
            return None

    def review_cover_evidence(self, title: str, artist: str, count: int = 5) -> dict[str, Any]:
        query = f"{title or ''} {artist or ''}".strip()
        if not query:
            return {"ok": False, "error_type": "empty_query"}
        try:
            songs = self.search_songs(query, count=count)
        except Exception as exc:
            return {"ok": False, "error_type": exc.__class__.__name__, "detail": str(exc)}

        matched = _select_match(songs, title)
        payload: dict[str, Any] = {
            "ok": True,
            "query": query,
            "result_count": len(songs),
            "matched_song": matched,
            "cover": {"present": False},
        }
        if not matched:
            return payload

        cover_ids = _cover_candidates(matched)
        for cover_id in cover_ids:
            cover = self._validated_cover(cover_id)
            if cover.get("present"):
                payload["cover"] = cover
                break
        return payload

    def album_tracks_evidence(self, album: str, album_artist: str = "") -> dict[str, Any]:
        query = f"album:{album or ''} {album_artist or ''}".strip()
        if not (album or "").strip():
            return {"ok": False, "error_type": "empty_album"}
        try:
            # Subsonic search3 is not a Navidrome SQLite view, but it gives a
            # bounded, read-only album track evidence path without exposing DB
            # internals or credentials to music-manager.
            songs = self.search_songs(query, count=200)
        except Exception as exc:
            return {"ok": False, "error_type": exc.__class__.__name__, "detail": str(exc)}

        album_norm = album.strip().casefold()
        artist_norm = album_artist.strip().casefold()
        tracks = []
        for song in songs:
            if album_norm and (song.get("album") or "").strip().casefold() != album_norm:
                continue
            if artist_norm and artist_norm not in (song.get("artist") or "").strip().casefold():
                continue
            path = song.get("path") or ""
            suffix = Path(path).suffix.lower().lstrip(".") if path else ""
            tracks.append(
                {
                    "path": path,
                    "title": song.get("title") or "",
                    "artist": song.get("artist") or "",
                    "album": song.get("album") or "",
                    "album_artist": song.get("albumArtist") or song.get("artist") or "",
                    "album_id": song.get("albumId") or "",
                    "mbz_album_id": song.get("musicBrainzAlbumId") or "",
                    "track_number": _safe_int(song.get("track")),
                    "disc_number": _safe_int(song.get("discNumber")) or 1,
                    "suffix": suffix,
                    "lyrics_present": bool(song.get("lyrics")),
                    "missing": False,
                }
            )
        tracks.sort(key=lambda t: ((t.get("disc_number") or 1), (t.get("track_number") or 9999), t.get("title") or ""))
        return {
            "ok": True,
            "album": album,
            "album_artist": album_artist,
            "track_count": len(tracks),
            "lyrics_missing_count": sum(1 for track in tracks if not track.get("lyrics_present")),
            "tracks": tracks,
        }

    def db_search_evidence(self, query: str, limit: int = 20) -> dict[str, Any]:
        query = (query or "").strip()
        bounded_limit = max(1, min(int(limit), 100))
        if not query:
            return {"ok": False, "error_type": "empty_query", "results": [], "result_count": 0, "limit": bounded_limit}
        try:
            songs = self.search_songs(query, count=bounded_limit)
        except Exception as exc:
            return {"ok": False, "error_type": exc.__class__.__name__, "results": [], "result_count": 0, "limit": bounded_limit, "index_requests": 1}
        return {
            "ok": True, "query": query, "limit": bounded_limit,
            "evidence_source": "navidrome_index", "path_kind": "index_record",
            "result_count": len(songs), "results": songs,
            "index_requests": 1, "index_rows_observed": len(songs),
            "scope": "accessible_navidrome_index", "index_coverage": "single_search3_page",
            "partial": len(songs) >= bounded_limit, "index_snapshot": False,
            "incomplete_reason": "single_page_limit" if len(songs) >= bounded_limit else None,
            "match_status": "found" if songs else "not_found_in_index",
        }

    def path_evidence(
        self,
        file_path: str,
        query: str = "",
        limit: int = 20,
        expected_metadata: dict[str, Any] | None = None,
        match_strategy: str = "exact_path",
    ) -> dict[str, Any]:
        expected_path = (file_path or "").strip()
        if not expected_path:
            return {"ok": False, "error_type": "empty_path", "file_path": expected_path, "matched": False, "match_type": "", "results": []}
        expected = expected_metadata or {}
        default_query = str(expected.get("title") or "").strip()
        if not default_query and match_strategy == "unique_metadata":
            default_query = str(expected.get("album") or "").strip()
        search_query = query.strip() or default_query or expected_path
        evidence = self.db_search_evidence(search_query, limit=limit)
        results = evidence.get("results") or []
        path_matched_rows = []
        unmapped_path_count = 0
        for row in results:
            reported = str(row.get("path") or "")
            kind, relative = map_index_path(reported, self.config.reported_music_root)
            if reported == expected_path or (kind == "reported_absolute" and relative == expected_path):
                path_matched_rows.append(row)
            elif kind == "index_root_unmapped":
                unmapped_path_count += 1
        metadata_candidates = [row for row in results if _metadata_row_matches(row, expected)] if expected else []
        path_matched = bool(path_matched_rows)
        if match_strategy == "unique_metadata":
            matched = len(metadata_candidates) == 1
            matched_rows = metadata_candidates if matched else []
            metadata_matched = matched
            match_type = "unique_metadata" if matched else ""
        else:
            metadata_matched_rows = [row for row in path_matched_rows if _metadata_row_matches(row, expected)] if expected else path_matched_rows
            matched_rows = metadata_matched_rows if expected else path_matched_rows
            metadata_matched = bool(metadata_matched_rows) if expected else None
            matched = path_matched and (metadata_matched if expected else True)
            match_type = "path_and_metadata" if matched and expected else ("path" if matched else "")
        if not evidence.get("ok"):
            path_reason = "index_query_failed"
        elif path_matched:
            path_reason = "exact_path_match"
        elif not results:
            path_reason = "no_candidates"
        elif unmapped_path_count:
            path_reason = "index_root_unmapped"
        else:
            path_reason = "path_mismatch"
        return {
            "ok": bool(evidence.get("ok")),
            "file_path": expected_path,
            "query": search_query,
            "match_strategy": match_strategy,
            "matched": matched,
            "path_matched": path_matched,
            "metadata_matched": metadata_matched,
            "metadata_candidate_count": len(metadata_candidates),
            "metadata_ambiguous": len(metadata_candidates) > 1,
            "path_status": "visible" if path_matched else "not_visible",
            "path_reason": path_reason,
            "unmapped_path_count": unmapped_path_count,
            "metadata_status": (
                "not_requested" if not expected else
                "matched" if metadata_matched else
                "ambiguous" if len(metadata_candidates) > 1 else "mismatch"
            ),
            "match_type": match_type,
            "matched_rows": matched_rows,
            "evidence": evidence,
        }

    def album_group_evidence(self, album: str, album_artist: str = "") -> dict[str, Any]:
        tracks_payload = self.album_tracks_evidence(album=album, album_artist=album_artist)
        if not tracks_payload.get("ok"):
            return tracks_payload
        groups: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for track in tracks_payload.get("tracks", []):
            key = (
                str(track.get("album") or ""),
                str(track.get("album_artist") or ""),
                str(track.get("album_id") or ""),
                str(track.get("mbz_album_id") or ""),
            )
            group = groups.setdefault(
                key,
                {
                    "album": key[0],
                    "album_artist": key[1],
                    "album_id": key[2],
                    "mbz_album_id": key[3],
                    "track_count": 0,
                    "tracks": [],
                    "paths": [],
                },
            )
            group["track_count"] += 1
            group["tracks"].append(
                {
                    "path": track.get("path") or "",
                    "title": track.get("title") or "",
                    "track_number": track.get("track_number"),
                    "disc_number": track.get("disc_number"),
                }
            )
            if track.get("path"):
                group["paths"].append(track.get("path"))
        group_list = list(groups.values())
        return {
            "ok": True,
            "album": album,
            "album_artist": album_artist,
            "track_count": tracks_payload.get("track_count", 0),
            "split_detected": len(group_list) > 1,
            "group_count": len(group_list),
            "groups": group_list,
        }

    def album_split_evidence(self, album: str) -> dict[str, Any]:
        return self.album_group_evidence(album=album)

    def orphan_evidence(self, query: str = "", limit: int = 100) -> dict[str, Any]:
        # Subsonic API cannot safely expose Navidrome's internal media_file table.
        # Keep this endpoint read-only and conservative: it reports candidate rows
        # whose library path is absent from the MusicOps /music mount when that
        # path can be checked, otherwise it returns an empty diagnostic set.
        search_query = (query or "").strip()
        if not search_query:
            return {"ok": True, "query": search_query, "limit": max(1, min(int(limit), 100)), "orphan_count": 0, "orphans": []}
        found = self.db_search_evidence(search_query, limit=limit)
        if not found.get("ok"):
            return {**found, "orphan_count": 0, "orphans": []}
        orphans = []
        for song in found.get("results", []):
            path = str(song.get("path") or "")
            if not path:
                continue
            library_path = Path("/music") / path
            if not library_path.exists():
                orphans.append({"path": path, "title": song.get("title") or "", "artist": song.get("artist") or "", "reason": "missing_library_file"})
        bounded_limit = max(1, min(int(limit), 100))
        return {"ok": True, "query": search_query, "limit": bounded_limit, "orphan_count": len(orphans), "orphans": orphans[:bounded_limit]}

    def _validated_cover(self, cover_id: str) -> dict[str, Any]:
        auth = self._auth()
        query_params = {"id": cover_id, "size": "300", **auth}
        query = urllib.parse.urlencode(query_params)
        validation_url = f"{self.config.url}/rest/getCoverArt?{query}"
        public_query = urllib.parse.urlencode({"id": cover_id, "size": "300"})
        safe_public_url = f"{self.config.public_url}/rest/getCoverArt?{public_query}"
        try:
            with self.opener(urllib.request.Request(validation_url), timeout=10) as response:
                content_type = response.headers.get("content-type", "")
                if getattr(response, "status", 200) == 200 and content_type.startswith("image/"):
                    return {
                        "present": True,
                        "cover_art_id": cover_id,
                        "content_type": content_type,
                        "public_url": safe_public_url,
                        "public_url_redacted": True,
                    }
        except Exception as exc:
            return {"present": False, "cover_art_id": cover_id, "error_type": exc.__class__.__name__}
        return {"present": False, "cover_art_id": cover_id}


def _song_row(song: ET.Element) -> dict[str, Any]:
    return {
        "id": song.get("id") or "",
        "title": song.get("title") or "",
        "artist": song.get("artist") or "",
        "album": song.get("album") or "",
        "duration": _safe_int(song.get("duration")),
        "path": song.get("path") or "",
        "reported_path_kind": _reported_path_kind(song.get("path")),
        "bitRate": _positive_int(song.get("bitRate")),
        "samplingRate": _positive_int(song.get("samplingRate")),
        "bitDepth": _positive_int(song.get("bitDepth")),
        "suffix": song.get("suffix") or None,
        "size": _positive_int(song.get("size")),
        "coverArt": song.get("coverArt") or "",
        "coverArtId": song.get("coverArt") or "",
        "albumId": song.get("albumId") or "",
        "albumArtist": song.get("albumArtist") or "; ".join(
            row.get("name") or "" for row in song.findall(f"{SUBSONIC_NS}albumArtists")
        ),
        "albumArtistIds": [row.get("id") for row in song.findall(f"{SUBSONIC_NS}albumArtists") if row.get("id")],
        "musicBrainzAlbumId": song.get("musicBrainzAlbumId") or "",
        "track": _safe_int(song.get("track")),
        "discNumber": _safe_int(song.get("discNumber")),
        "year": song.get("year") or "",
        "releaseDate": song.get("releaseDate") or "",
        "date": song.get("date") or "",
    }



def _reported_path_kind(path: str | None) -> str:
    if not path:
        return "unreported"
    kind, _ = map_index_path(path, "")
    return "absolute" if kind == "index_root_unmapped" else kind


def map_index_path(reported: str, configured_root: str) -> tuple[str, str | None]:
    """Translate an explicitly paired Navidrome subtree to a portable library path."""
    raw = reported.replace("\\", "/")
    if not raw:
        return "unreported", None
    path = PurePosixPath(raw)
    if "\x00" in raw or ".." in path.parts or PureWindowsPath(raw).drive or raw.startswith("//"):
        return "invalid_index_path", None
    if not path.is_absolute():
        return "relative_or_virtual", path.as_posix()
    root = PurePosixPath(configured_root or ".")
    if not root.is_absolute() or root == PurePosixPath("/") or ".." in root.parts or root not in path.parents:
        return "index_root_unmapped", None
    return "reported_absolute", path.relative_to(root).as_posix()

def _positive_int(value: Any) -> int | None:
    number = _safe_int(value)
    return number if number is not None and number > 0 else None


def _safe_int(value: Any) -> int | None:
    try:
        return int(value)
    except Exception:
        return None


def _select_match(songs: list[dict[str, Any]], title: str) -> dict[str, Any] | None:
    title_norm = (title or "").strip().casefold()
    if title_norm:
        for song in songs:
            if title_norm in (song.get("title") or "").casefold():
                return song
    if len(songs) == 1:
        return songs[0]
    return None


def _norm_text(value: Any) -> str:
    return " ".join(str(value or "").strip().casefold().split())


def _metadata_row_matches(row: dict[str, Any], expected: dict[str, Any]) -> bool:
    title = _norm_text(expected.get("title"))
    album = _norm_text(expected.get("album"))
    artist = _norm_text(expected.get("artist"))
    album_artist = _norm_text(expected.get("album_artist"))
    if title and _norm_text(row.get("title")) != title:
        return False
    if album and _norm_text(row.get("album")) != album:
        return False
    row_artist = _norm_text(row.get("artist"))
    if artist and artist not in row_artist:
        return False
    if album_artist and album_artist not in _norm_text(row.get("albumArtist") or row.get("artist")):
        return False
    return bool(title or album or artist or album_artist)


def _cover_candidates(song: dict[str, Any]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for key in ("coverArt", "coverArtId", "id", "albumId"):
        value = str(song.get(key) or "").strip()
        if value and value not in seen:
            seen.add(value)
            result.append(value)
    return result
