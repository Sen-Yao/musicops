from __future__ import annotations

import asyncio
import hashlib
import json
import math
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol


from musicops.identity import compare_track_identities, compare_versions, identity_key, normalize_artist_identity, title_parts


ProgressCallback = Callable[[dict[str, Any]], None]
CancelCheck = Callable[[], bool]


class VmomoClient(Protocol):
    def availability(self) -> tuple[str, str]: ...
    def search(self, query: str, timeout: int = 90) -> dict[str, Any]: ...
    def turn_page(
        self, page: dict[str, Any], direction: str, timeout: int = 90,
        cancel_requested: CancelCheck | None = None,
    ) -> dict[str, Any]: ...
    def request_media(
        self,
        search_msg_id: int,
        index: int,
        vmomo_quality: str,
        keywords: list[str],
        timeout: int = 120,
        on_progress: ProgressCallback | None = None,
        cancel_requested: CancelCheck | None = None,
        *,
        expected_candidate: dict[str, Any] | None = None,
        expected_album: str = "",
    ) -> dict[str, Any]: ...
    def stage_download(
        self,
        media_msg_id: int,
        output_dir: Path,
        timeout: float = 300,
        retries: int = 2,
        deadline_monotonic: float | None = None,
        on_progress: ProgressCallback | None = None,
        cancel_requested: CancelCheck | None = None,
        *,
        expected_media_version: str | None = None,
        media_expires_at: float | None = None,
    ) -> dict[str, Any]: ...


def _emit_progress(callback: ProgressCallback | None, stage: str, **payload: Any) -> None:
    if callback is not None:
        callback({"stage": stage, **payload})


def _cancelled(callback: CancelCheck | None) -> bool:
    return bool(callback and callback())


def _safe_download_error(exc: Exception) -> dict[str, Any]:
    if isinstance(exc, TimeoutError):
        return {"error": "attempt_timeout", "error_type": exc.__class__.__name__}
    if isinstance(exc, OSError):
        return {
            "error": "os_error",
            "error_type": exc.__class__.__name__,
            "errno": getattr(exc, "errno", None),
        }
    return {"error": "provider_exception", "error_type": exc.__class__.__name__}


def _safe_provider_error(exc: Exception) -> dict[str, Any]:
    # Telegram FLOOD_WAIT and SLOWMODE_WAIT carry a server-specified delay.
    seconds = getattr(exc, "seconds", None)
    if getattr(exc, "code", None) == 420 and isinstance(seconds, int):
        return {"error": "provider_rate_limited", "error_type": type(exc).__name__, "wait_seconds": max(1, seconds)}
    if isinstance(exc, TimeoutError):
        return {"error": "provider_timeout", "error_type": exc.__class__.__name__}
    if isinstance(exc, OSError):
        return {
            "error": "provider_connection_failed",
            "error_type": exc.__class__.__name__,
            "errno": getattr(exc, "errno", None),
        }
    return {"error": "provider_exception", "error_type": exc.__class__.__name__}


def media_matches_keywords(description: dict[str, Any], keywords: list[str] | tuple[str, ...]) -> bool:
    terms = [word for word in keywords if word.strip()]
    if not terms:
        return True
    fields = (*description["declared"].values(), description["file_info"]["file_name"])
    text = identity_key(" ".join(str(value or "") for value in fields))
    return any(identity_key(word) in text for word in terms)


def safe_candidate_id(raw: Any, default_id: str) -> str:
    value = str(raw or default_id).strip() or default_id
    value = re.sub(r"[^A-Za-z0-9_.:-]+", "-", value)
    return value.strip("-")[:96] or default_id


def file_facts(path: Path) -> dict[str, Any]:
    facts: dict[str, Any] = {"path": str(path), "exists": path.exists()}
    if not path.exists():
        return facts
    facts["size"] = path.stat().st_size
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    facts["sha256"] = h.hexdigest()
    facts["mime_type"] = mimetypes.guess_type(str(path))[0]
    return facts


class UnconfiguredVmomoClient:
    def __init__(self, reason: str = "telegram_provider_not_configured") -> None:
        self.reason = reason

    def availability(self) -> tuple[str, str]:
        return "unavailable", self.reason

    def _raise(self) -> None:
        raise RuntimeError(self.reason)

    def search(self, query: str, timeout: int = 90) -> dict[str, Any]:
        self._raise()

    def turn_page(
        self, page: dict[str, Any], direction: str, timeout: int = 90,
        cancel_requested: CancelCheck | None = None,
    ) -> dict[str, Any]:
        self._raise()

    def request_media(
        self,
        search_msg_id: int,
        index: int,
        vmomo_quality: str,
        keywords: list[str],
        timeout: int = 120,
        on_progress: ProgressCallback | None = None,
        cancel_requested: CancelCheck | None = None,
        *,
        expected_candidate: dict[str, Any] | None = None,
        expected_album: str = "",
    ) -> dict[str, Any]:
        self._raise()

    def stage_download(
        self,
        media_msg_id: int,
        output_dir: Path,
        timeout: float = 300,
        retries: int = 2,
        deadline_monotonic: float | None = None,
        on_progress: ProgressCallback | None = None,
        cancel_requested: CancelCheck | None = None,
        *,
        expected_media_version: str | None = None,
        media_expires_at: float | None = None,
    ) -> dict[str, Any]:
        self._raise()


@dataclass
class TelethonVmomoClient:
    session_path: Path
    api_id: str
    api_hash: str
    bot: str = "VmomoVBot"
    proxy: tuple[Any, ...] | None = None
    _lock: Any = field(default_factory=threading.Lock, init=False, repr=False, compare=False)
    _unsettled_until: float = field(default=0.0, init=False, repr=False, compare=False)
    _rate_limited_until: float = field(default=0.0, init=False, repr=False, compare=False)

    _POLL_SECONDS = 0.5
    _SETTLE_SECONDS = 4.0
    _LATE_RESPONSE_SECONDS = 30.0

    @classmethod
    def from_env(cls, data_dir: str | Path, session_name: str = "senyao_userbot") -> "TelethonVmomoClient":
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(session_name or "")):
            raise ValueError("invalid_session_name")
        safe_name = session_name
        api_id = os.environ.get("TELEGRAM_API_ID", "")
        api_hash = os.environ.get("TELEGRAM_API_HASH", "")
        if not api_id or not api_hash:
            raise RuntimeError("TELEGRAM_API_ID and TELEGRAM_API_HASH are required")
        configured_path = os.environ.get("MUSICOPS_TELEGRAM_SESSION_PATH")
        mounted_path = Path("/sessions") / f"{safe_name}.session"
        runtime_dir = Path(data_dir) / "telegram_sessions"
        runtime_path = runtime_dir / f"{safe_name}.session"
        runtime_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(runtime_dir, 0o700)
        if not runtime_path.is_file():
            source_path = Path(configured_path) if configured_path else mounted_path
            if not source_path.is_file():
                raise RuntimeError("telegram_session_file_missing")
            fd, temporary_name = tempfile.mkstemp(prefix=f".{safe_name}.", suffix=".session", dir=runtime_dir)
            try:
                with os.fdopen(fd, "wb") as destination, source_path.open("rb") as source:
                    shutil.copyfileobj(source, destination)
                    destination.flush()
                    os.fsync(destination.fileno())
                os.chmod(temporary_name, 0o600)
                os.replace(temporary_name, runtime_path)
            except Exception:
                Path(temporary_name).unlink(missing_ok=True)
                raise
        os.chmod(runtime_path, 0o600)
        session_path = runtime_path
        proxy = None
        proxy_host = os.environ.get("PROXY_HOST")
        proxy_port = os.environ.get("PROXY_PORT")
        if proxy_host and proxy_port:
            try:
                proxy = (
                    2,  # SOCKS5; Telethon accepts the PySocks-compatible numeric value.
                    proxy_host,
                    int(proxy_port),
                    True,
                    os.environ.get("PROXY_USER") or None,
                    os.environ.get("PROXY_PASS") or None,
                )
            except Exception as exc:
                raise RuntimeError(f"invalid proxy configuration: {exc}") from exc
        return cls(session_path=session_path, api_id=api_id, api_hash=api_hash, proxy=proxy)

    def availability(self) -> tuple[str, str]:
        try:
            with self.session_path.open("r+b"):
                pass
        except OSError:
            return "unavailable", "telegram_runtime_session_not_writable"
        if not os.access(self.session_path.parent, os.W_OK):
            return "unavailable", "telegram_runtime_directory_not_writable"
        return "available", ""

    def _run(self, operation, *, media_click: bool = False) -> dict[str, Any]:
        # The lock spans admission, the entire interaction and the new deadlines.
        # Rejected requests cannot generate replies or prolong either deadline.
        with self._lock:
            now = time.monotonic()
            blocked = None
            if now < self._rate_limited_until:
                blocked = "provider_rate_limited"
            elif media_click and now < self._unsettled_until:
                blocked = "provider_settling"
            if blocked:
                result = {
                    "success": False, "error": blocked,
                    "failure_stage": "provider_admission", "blocked_before_io": True,
                }
            else:
                result = asyncio.run(operation())
                if result.get("success"):
                    return result
                steps = result.get("interactions", {}).values()
                if media_click and any(step.get("click_attempted") for step in steps) and result.get("error") not in {
                    "quality_selection_unavailable", "stale_provider_control",
                }:
                    self._unsettled_until = time.monotonic() + self._LATE_RESPONSE_SECONDS

            now = time.monotonic()
            rate_wait = max(0, math.ceil(self._rate_limited_until - now))
            late_wait = max(0, math.ceil(self._unsettled_until - now)) if media_click else 0
            if rate_wait or late_wait:
                result.update(rate_limit_seconds=rate_wait, late_response_guard_seconds=late_wait,
                              retry_after_seconds=max(rate_wait, late_wait))
            return result

    def _provider_error(self, exc: Exception) -> dict[str, Any]:
        error = _safe_provider_error(exc)
        if error["error"] == "provider_rate_limited":
            self._rate_limited_until = max(self._rate_limited_until, time.monotonic() + error["wait_seconds"])
        return error

    async def _client(self, *, interaction: bool = False):
        from telethon import TelegramClient  # type: ignore

        # Telethon can retry a request or reconnect and resend it. The outcome
        # of a Bot callback with a lost ACK must be determined from observations.
        options = {"request_retries": 0, "raise_last_call_error": True, "auto_reconnect": False} if interaction else {}
        client = TelegramClient(
            str(self.session_path), int(self.api_id), self.api_hash,
            proxy=self.proxy, flood_sleep_threshold=0, **options,
        )
        await client.connect()
        if not await client.is_user_authorized():
            await client.disconnect()
            raise RuntimeError("telegram_session_not_authorized")
        return client

    @staticmethod
    def _fingerprint(value: Any) -> str:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _callback(button: Any) -> bytes:
        data = getattr(button, "data", None)
        native = getattr(button, "button", button)
        callback_type = getattr(native, "type", native)
        if isinstance(data, bytes) and not getattr(callback_type, "requires_password", False):
            return data
        return b""

    @classmethod
    def _buttons(cls, msg: Any):
        for row_index, row in enumerate(getattr(msg, "buttons", None) or []):
            for column, button in enumerate(row):
                yield (row_index, column), button

    @staticmethod
    def _reply_to(msg: Any) -> int | None:
        return getattr(msg, "reply_to_msg_id", None)

    @staticmethod
    def _is_incoming(msg: Any) -> bool:
        return bool(msg and not getattr(msg, "out", False))

    @staticmethod
    def _audio(msg: Any) -> Any:
        document = getattr(msg, "document", None)
        return next(
            (
                attr for attr in getattr(document, "attributes", [])
                if type(attr).__name__ == "DocumentAttributeAudio" and not getattr(attr, "voice", False)
            ),
            None,
        )

    def _is_audio_document(self, msg: Any) -> bool:
        document = getattr(msg, "document", None)
        if self._audio(msg) is not None:
            return True
        return bool(
            document and str(getattr(document, "mime_type", "")).startswith("audio/")
            and not any(getattr(attr, "voice", False) for attr in document.attributes)
        )

    @staticmethod
    def _media_expiry(msg: Any) -> float | None:
        # Self-destructing documents have no stable reuse interval.
        if getattr(getattr(msg, "media", None), "ttl_seconds", None):
            return 0.0
        period = getattr(msg, "ttl_period", None)
        if period:
            date = getattr(msg, "date", None)
            return date.timestamp() + period if hasattr(date, "timestamp") else 0.0
        return None

    def _version(self, msg: Any) -> str:
        document = getattr(msg, "document", None)
        audio = self._audio(msg)
        return self._fingerprint({
            "bot": self.bot.lstrip("@").casefold(),
            "sender": getattr(msg, "sender_id", None),
            "id": msg.id,
            "date": getattr(msg, "date", None),
            "edit_date": getattr(msg, "edit_date", None),
            "reply_to": self._reply_to(msg),
            "text": getattr(msg, "message", None),
            "entities": [
                entity.to_dict() for entity in getattr(msg, "entities", None) or []
            ],
            "buttons": [
                (position, type(getattr(button, "button", button)).__name__,
                 getattr(button, "text", ""), self._callback(button).hex(),
                 getattr(button, "url", None))
                for position, button in self._buttons(msg)
            ],
            "document": getattr(document, "id", None),
            "file": self._file_info(msg),
            "audio": (
                (audio.title, audio.performer, audio.duration)
                if audio is not None else None
            ),
        })

    def _candidate_controls(self, msg: Any) -> dict[int, tuple[tuple[int, int], Any]]:
        controls: dict[int, list[tuple[tuple[int, int], Any]]] = {}
        for position, button in self._buttons(msg):
            ordinal = re.match(r"^\s*(\d+)(?=\s|$|[.、)])", getattr(button, "text", ""))
            if ordinal and self._callback(button):
                controls.setdefault(int(ordinal[1]), []).append((position, button))
        return {index: matches[0] for index, matches in controls.items() if len(matches) == 1}

    def _parse_candidates(self, msg: Any) -> list[dict[str, Any]]:
        text = getattr(msg, "message", "") or ""
        controls = self._candidate_controls(msg)
        page_version = self._version(msg)
        rows: list[dict[str, Any]] = []
        for line in text.splitlines():
            normalized_line = re.sub(r"^\s*🔟", "10)", line)
            match = re.match(r"\s*(\d+)(?:\ufe0f?\u20e3|[\).、])\s*(.+)", normalized_line)
            if not match:
                continue
            index = int(match[1])
            body = match[2].strip()
            parts = re.split(r" - | — ", body, maxsplit=1)
            if len(parts) != 2 or index not in controls:
                continue
            position, button = controls[index]
            callback = self._callback(button)
            version = re.search(r"\s*(\([^()]+\)|（[^（）]+）|\[[^\[\]]+\])\s*$", parts[0])
            rows.append({
                "index": index,
                "display_text": body,
                "version_text": version[1] if version else None,
                "title": parts[0].strip(),
                "artist": parts[1].strip(),
                "song_id": hashlib.sha1(callback).hexdigest()[:16],
                "msg_id": msg.id,
                "page_version": page_version,
                "candidate_ref": self._fingerprint([page_version, index, position, callback.hex()]),
            })
        # A repeated ordinal in the text cannot reliably name one candidate.
        indices = [row["index"] for row in rows]
        unique = [row for row in rows if indices.count(row["index"]) == 1]
        for row in unique:
            row["same_name_indexes"] = [
                other["index"] for other in unique
                if other["index"] != row["index"] and self._same_name(row, other)
            ]
        return unique

    @staticmethod
    def _same_name(first: dict[str, Any], second: dict[str, Any]) -> bool:
        return (
            title_parts(first["title"])[0] == title_parts(second["title"])[0]
            and normalize_artist_identity(first["artist"]) == normalize_artist_identity(second["artist"])
        )

    def _file_info(self, msg: Any) -> dict[str, Any]:
        file_obj = getattr(msg, "file", None)
        return {
            "file_name": getattr(file_obj, "name", None),
            "size": getattr(file_obj, "size", None),
            "mime_type": getattr(file_obj, "mime_type", None),
        }

    @staticmethod
    def _quality_tier(label: str) -> str | None:
        upper = " ".join(label.strip().upper().split())
        for pattern, tier in ((r"HI[-\s]RES", "Hi-Res"), ("SQ", "SQ"), ("HQ", "HQ")):
            if re.search(rf"(^|[^A-Z0-9]){pattern}([^A-Z0-9]|$)", upper):
                return tier
        return None

    @classmethod
    def _quality_buttons(cls, msg: Any) -> list[dict[str, Any]]:
        controls = []
        for position, button in cls._buttons(msg):
            label = getattr(button, "text", "")
            tier = cls._quality_tier(label)
            if tier and cls._callback(button):
                controls.append({"tier": tier, "label": label, "position": position, "button": button})
        return controls

    @staticmethod
    def _provider_labels(candidate: dict[str, Any]) -> list[str]:
        marker = title_parts(candidate.get("title"))[1]
        return [marker.title()] if marker else []

    async def _recent(self, client: Any, source_id: int | None = None) -> dict[int, Any]:
        recent = {msg.id: msg async for msg in client.iter_messages(self.bot, limit=30)}
        if source_id is not None and source_id not in recent:
            source = await client.get_messages(self.bot, ids=source_id)
            if source:
                recent[source_id] = source
        return recent

    @staticmethod
    def _page_header(msg: Any) -> tuple[str, int] | None:
        match = re.search(
            r"^\s*🎗?\[\s*(.*?)\s*\]\s*Page\s*:\s*(\d+)\s*$",
            getattr(msg, "message", "") or "",
            flags=re.MULTILINE | re.IGNORECASE,
        )
        return (match[1], int(match[2])) if match else None

    def _page_controls(self, msg: Any) -> dict[str, tuple[int, int]]:
        labels = {"previous": "上一页", "next": "下一页"}
        controls = {}
        for direction, label in labels.items():
            matches = [
                position for position, button in self._buttons(msg)
                if getattr(button, "text", "").strip() == label and self._callback(button)
            ]
            if len(matches) == 1:
                controls[direction] = matches[0]
        return controls

    def _search_result(self, msg: Any, candidates: list[dict[str, Any]], query: str) -> dict[str, Any]:
        header = self._page_header(msg)
        number = header[1] if header else None
        controls = self._page_controls(msg) if number is not None else {}
        return {
            "success": True,
            "query": query,
            "candidates": candidates,
            "page": {
                "query": query, "msg_id": msg.id, "version": candidates[0]["page_version"], "number": number,
                "has_previous": "previous" in controls and number > 1,
                "has_next": "next" in controls,
            },
        }

    def search(self, query: str, timeout: int = 90) -> dict[str, Any]:
        async def _search():
            client = await self._client(interaction=True)
            try:
                sent = await client.send_message(self.bot, query, parse_mode=None)
                while True:
                    async for msg in client.iter_messages(self.bot, limit=20, min_id=sent.id):
                        if not self._is_incoming(msg):
                            continue
                        reply = self._reply_to(msg)
                        header = self._page_header(msg)
                        if reply != sent.id and (
                            reply is not None or not header
                            or identity_key(header[0]) != identity_key(query) or header[1] != 1
                        ):
                            continue
                        candidates = self._parse_candidates(msg)
                        if candidates:
                            return {"sent_msg_id": sent.id, **self._search_result(msg, candidates, query)}
                    await asyncio.sleep(self._POLL_SECONDS)
            finally:
                await client.disconnect()

        async def _bounded_search():
            try:
                return await asyncio.wait_for(_search(), timeout=timeout)
            except Exception as exc:
                error = self._provider_error(exc)
                return {"success": False, "query": query, "candidates": [], **error}

        return self._run(_bounded_search)

    def turn_page(
        self, page: dict[str, Any], direction: str, timeout: int = 90,
        cancel_requested: CancelCheck | None = None,
    ) -> dict[str, Any]:
        interaction: dict[str, Any] = {}
        result: dict[str, Any] = {"provider": "vmomo", "interactions": {"page": interaction}}

        def fail(error: str) -> dict[str, Any]:
            return {**result, "success": False, "error": error, "failure_stage": "pagination"}

        async def _turn(deadline):
            client = await self._client(interaction=True)
            try:
                if _cancelled(cancel_requested):
                    return fail("operation_cancelled")
                source = await client.get_messages(self.bot, ids=page["msg_id"])
                if not self._is_incoming(source) or self._version(source) != page["version"]:
                    return fail("stale_provider_page")
                header = self._page_header(source)
                position = self._page_controls(source).get(direction)
                if not header or position is None or (direction == "previous" and header[1] <= 1):
                    return fail("pagination_unavailable")
                page_query, number = header
                target = number + (1 if direction == "next" else -1)

                def expected(msg):
                    if msg.id != source.id and self._reply_to(msg) != source.id:
                        return False
                    return self._page_header(msg) == (page_query, target) and bool(self._parse_candidates(msg))

                pages = await self._click_and_observe(
                    client, source, position, deadline, expected, cancel_requested, interaction,
                )
                if _cancelled(cancel_requested):
                    return fail("operation_cancelled")
                if interaction.get("provider_error"):
                    return fail(interaction["provider_error"]["error"])
                if interaction.get("error"):
                    return fail("stale_provider_page")
                if not interaction.get("observation_complete") or not pages:
                    return fail("provider_timeout")
                if len(pages) != 1:
                    return fail("ambiguous_provider_page")
                current = pages[0]
                return {**result, **self._search_result(current, self._parse_candidates(current), page["query"])}
            finally:
                await client.disconnect()

        async def _bounded_turn():
            deadline = time.monotonic() + timeout
            try:
                return await asyncio.wait_for(_turn(deadline), timeout=timeout)
            except Exception as exc:
                diagnostic = self._provider_error(exc)
                return {**fail(diagnostic["error"]), "provider_error": diagnostic}

        return self._run(_bounded_turn)

    async def _click_and_observe(
        self, client, source, position, deadline, interested, cancel_requested, interaction,
    ) -> list[Any]:
        """Capture one click's new messages and edits, independently of its ACK."""
        source_version = self._version(source)
        baseline = await self._recent(client, source.id)
        current = await client.get_messages(self.bot, ids=source.id)
        if not self._is_incoming(current) or self._version(current) != source_version:
            interaction["error"] = "stale_provider_control"
            return []
        button = dict(self._buttons(current))[position]
        versions = {message_id: self._version(msg) for message_id, msg in baseline.items()}
        versions[source.id] = source_version
        watermark = max(versions)
        if _cancelled(cancel_requested) or time.monotonic() >= deadline:
            return []
        interaction.update({"source_msg_id": source.id, "callback_ack": "pending", "click_attempted": True})

        async def click():
            try:
                answer = await button.click()
                interaction["callback_ack"] = "received" if answer is not None else "timeout"
            except Exception as exc:
                interaction["callback_ack"] = "timeout" if isinstance(exc, TimeoutError) or (
                    type(exc).__name__ == "BotResponseTimeoutError"
                ) else "failed"
                interaction["callback_error_type"] = type(exc).__name__
                diagnostic = self._provider_error(exc)
                if diagnostic["error"] == "provider_rate_limited":
                    interaction["provider_error"] = diagnostic

        click_task = asyncio.create_task(click())
        observed: dict[int, Any] = {}
        last_change = None
        # Leave the caller time to classify partial evidence before its total
        # deadline. An individual history request cannot consume that buffer.
        now = time.monotonic()
        observation_deadline = deadline - min(0.25, max(0.0, (deadline - now) / 10))
        try:
            while time.monotonic() < observation_deadline and not _cancelled(cancel_requested):
                if interaction.get("provider_error"):
                    break
                try:
                    recent = await asyncio.wait_for(
                        self._recent(client, source.id), timeout=max(0, observation_deadline - time.monotonic()),
                    )
                except TimeoutError:
                    break
                if sum(message_id > watermark for message_id in recent) >= 30:
                    interaction["history_window_full"] = True
                for message_id, msg in sorted(recent.items()):
                    if not self._is_incoming(msg) or (message_id <= watermark and message_id not in versions):
                        continue
                    version = self._version(msg)
                    if versions.get(message_id) == version:
                        continue
                    versions[message_id] = version
                    # Other old messages edited by the bot are not attributable.
                    if message_id <= watermark and message_id != source.id:
                        continue
                    observed.pop(message_id, None)
                    if interested(msg):
                        observed[message_id] = msg
                        last_change = time.monotonic()
                if last_change is not None and time.monotonic() >= last_change + self._SETTLE_SECONDS:
                    interaction["observation_complete"] = not interaction.get("history_window_full", False)
                    break
                await asyncio.sleep(min(self._POLL_SECONDS, max(0, observation_deadline - time.monotonic())))
        finally:
            if not click_task.done():
                click_task.cancel()
                await asyncio.gather(click_task, return_exceptions=True)
                interaction["callback_ack"] = "unobserved"
        interaction["observed_message_count"] = len(observed)
        return list(observed.values())

    @staticmethod
    def _album_claim(msg: Any) -> str:
        match = re.search(r"^Album:[ \t]*([^\r\n]+)", getattr(msg, "message", "") or "", re.MULTILINE)
        return match[1].strip() if match else ""

    @staticmethod
    def _caption_duration(text: str) -> int | None:
        match = re.search(r"^Duration:[ \t]*(?:(\d+):)?(\d+):([0-5]\d)\b", text, re.MULTILINE)
        if not match:
            return None
        hours, minutes, seconds = (int(part or 0) for part in match.groups())
        return hours * 3600 + minutes * 60 + seconds or None

    def _media_description(self, msg: Any, audio: Any) -> dict[str, Any]:
        caption = getattr(msg, "message", "") or ""
        info = self._file_info(msg)
        telegram_duration = max(0, int(audio.duration or 0)) if audio is not None else None
        caption_duration = self._caption_duration(caption)
        duration = telegram_duration if telegram_duration else caption_duration
        source = "telegram_document" if telegram_duration else "bot_caption" if caption_duration else None
        size = info["size"]
        average_kbps = round(size * 8 / duration / 1000, 2) if size and duration else None
        return {
            "media_msg_id": msg.id,
            "file_info": {**info, "extension": Path(info["file_name"] or "").suffix or None},
            "declared": {
                "title": getattr(audio, "title", None), "artist": getattr(audio, "performer", None),
                "album": self._album_claim(msg),
            },
            "duration": {
                "seconds": duration, "source": source,
                "telegram_document_seconds": telegram_duration, "bot_caption_seconds": caption_duration,
            },
            "estimated_average_kbps": average_kbps,
            "estimate_basis": {
                "formula": "file_size_bytes * 8 / declared_duration_seconds / 1000",
                "file_size_bytes": size, "declared_duration_seconds": duration,
            } if average_kbps is not None else None,
            "visible_quality_labels": [control["label"] for control in self._quality_buttons(msg)],
            "verified_audio": None,
        }

    def _media_evidence(
        self, messages, source, candidate, expected_album, require_direct=False, keywords=(), need_album_or_direct=False,
        default_marker="",
    ) -> tuple[list[dict[str, Any]], Any | None, str]:
        evidence = []
        eligible = []
        competitors = []
        for msg in messages:
            if not self._is_audio_document(msg):
                continue
            description = self._media_description(msg, self._audio(msg))
            declared = description["declared"]
            identity = compare_track_identities({**candidate, "album": expected_album}, declared)
            identity_statuses = {"exact", "equivalent_display_variant", "truncated_provider_field"}
            fields = identity["fields"]
            identity_matches = all(fields[key]["status"] in identity_statuses for key in ("title", "artist"))
            identity_conflicts = any(fields[key]["status"] == "mismatch" for key in ("title", "artist"))
            album_status = fields["album"]["status"]
            album_match = None if album_status == "not_compared" else album_status != "mismatch"
            needs_direct = require_direct or (need_album_or_direct and not album_match)
            version = identity["content_version"]
            if default_marker and not version["expected"]:
                version = {**compare_versions(default_marker, version["actual"]), "source": "default_media"}
            album_required = bool(candidate.get("same_name_indexes") and expected_album)
            missing_disambiguation = album_required and album_match is None
            reply = self._reply_to(msg)
            direct = msg.id == source.id or reply == source.id
            association = "source_edit" if msg.id == source.id else "reply_to_source" if direct else (
                "unrelated_reply" if reply is not None else "new_unthreaded_message"
            )
            keyword_match = media_matches_keywords(description, keywords)
            evidence.append({
                **description,
                "association": association,
                "version": "edited_source" if msg.id == source.id else "new_message",
                "identity_matches": identity_matches,
                "album_matches": album_match,
                "album_evidence": fields["album"],
                "album_required": album_required,
                "content_version": version,
                "direct_association_required": needs_direct,
                "keywords_match": keyword_match if keywords else None,
            })
            if association == "unrelated_reply" or identity_conflicts:
                continue
            competitors.append(msg)
            if (identity_matches and keyword_match and album_match is not False and not missing_disambiguation
                    and version["status"] != "conflict" and (not needs_direct or direct)):
                eligible.append((msg, direct))
        direct_matches = [msg for msg, direct in eligible if direct]
        direct_competitors = [
            msg for msg in competitors if msg.id == source.id or self._reply_to(msg) == source.id
        ]
        if len(direct_matches) == len(direct_competitors) == 1:
            return evidence, direct_matches[0], ""
        if len(eligible) == len(competitors) == 1:
            return evidence, eligible[0][0], ""
        if len(competitors) == 1:
            row = next(item for item in evidence if item["media_msg_id"] == competitors[0].id)
            if row["content_version"]["status"] == "conflict":
                return evidence, None, "media_content_version_conflict"
            if row["album_required"] and row["album_matches"] is None:
                return evidence, None, "media_album_unconfirmed"
            if row["album_matches"] is False:
                return evidence, None, "media_album_mismatch"
        if competitors:
            return evidence, None, "ambiguous_media"
        return evidence, None, "media_identity_mismatch" if evidence else "media_timeout"

    def request_media(
        self,
        search_msg_id: int,
        index: int,
        vmomo_quality: str,
        keywords: list[str],
        timeout: int = 120,
        on_progress: ProgressCallback | None = None,
        cancel_requested: CancelCheck | None = None,
        *,
        expected_candidate: dict[str, Any] | None = None,
        expected_album: str = "",
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "provider": "vmomo", "requested_quality": vmomo_quality,
            "search_msg_id": search_msg_id, "candidate_index": index,
        }

        def fail(error: str, stage: str) -> dict[str, Any]:
            return {**result, "success": False, "error": error, "failure_stage": stage}

        async def _request(deadline):
            _emit_progress(on_progress, "provider_connect", provider="vmomo")
            client = await self._client(interaction=True)
            try:
                if _cancelled(cancel_requested):
                    return fail("operation_cancelled", "candidate_lookup")
                page = await client.get_messages(self.bot, ids=search_msg_id)
                if not self._is_incoming(page):
                    return fail("stale_candidate", "candidate_lookup")
                candidates = self._parse_candidates(page)
                candidate = next((row for row in candidates if row["index"] == index), None)
                if not candidate or not expected_candidate:
                    return fail("stale_candidate", "candidate_lookup")
                if any(candidate[key] != expected_candidate.get(key) for key in (
                    "candidate_ref", "page_version", "index", "msg_id",
                )):
                    return fail("stale_candidate", "candidate_lookup")

                result.update({
                    "candidate": candidate,
                    "candidate_identity": {
                        "search_msg_id": search_msg_id, "candidate_index": index, "snapshot": candidate,
                    },
                    "provider_labels": self._provider_labels(candidate),
                })
                _emit_progress(on_progress, "candidate_selected", candidate=candidate, requested_quality=vmomo_quality)
                position, _ = self._candidate_controls(page)[index]
                same_name = bool(candidate["same_name_indexes"])
                ordinary: dict[str, Any] = {}
                result["interactions"] = {"candidate": ordinary}
                messages = await self._click_and_observe(
                    client, page, position, deadline,
                    lambda msg: self._is_audio_document(msg) or bool(self._quality_buttons(msg)),
                    cancel_requested, ordinary,
                )
                evidence, default, error = self._media_evidence(
                    messages, page, candidate, expected_album,
                    require_direct=ordinary.get("callback_ack") == "failed",
                    need_album_or_direct=same_name,
                    keywords=keywords,
                )
                result["default_media_candidates"] = evidence
                if _cancelled(cancel_requested):
                    return fail("operation_cancelled", "media_wait")
                if ordinary.get("provider_error"):
                    return fail(ordinary["provider_error"]["error"], "candidate_click")
                if ordinary.get("error"):
                    return fail("stale_candidate", "candidate_lookup")

                # A standalone menu can only be used if tied directly to the click.
                menus = [msg for msg in messages if not self._is_audio_document(msg) and self._quality_buttons(msg)
                         and (msg.id == page.id or self._reply_to(msg) == page.id)]
                menu = default if default and self._quality_buttons(default) else (
                    menus[0] if len(menus) == 1 and (default or not evidence) else None
                )
                controls = self._quality_buttons(menu) if menu else []
                quality = {
                    "requested": vmomo_quality, "selected": None,
                    "available": list(dict.fromkeys(row["tier"] for row in controls)),
                    "quality_button_clicked": False,
                    "quality_menu_msg_id": menu.id if menu else None,
                    "observed_button_labels": [row["label"] for row in controls],
                }
                result["quality_selection"] = quality
                if not ordinary.get("observation_complete"):
                    return fail("provider_timeout" if not evidence else "ambiguous_media", "media_wait")
                if default is None and (vmomo_quality == "default" or error != "media_timeout" or menu is None):
                    return fail(error, "media_wait")

                selected = default
                if vmomo_quality != "default":
                    targets = [row for row in controls if row["tier"] == vmomo_quality]
                    if len(targets) != 1:
                        return fail("quality_selection_unavailable", "quality_selection")
                    target = targets[0]
                    explicit: dict[str, Any] = {}
                    result["interactions"]["quality"] = explicit
                    _emit_progress(on_progress, "quality_selection", requested_quality=vmomo_quality)
                    if default:
                        result["default_marker"] = title_parts(self._audio(default).title)[1]
                    source_document = getattr(getattr(menu, "document", None), "id", None)
                    quality_messages = await self._click_and_observe(
                        client, menu, target["position"], deadline,
                        lambda msg: self._is_audio_document(msg) and (
                            msg.id != menu.id or msg.document.id != source_document
                        ),
                        cancel_requested, explicit,
                    )
                    quality["quality_button_clicked"] = explicit.get("click_attempted", False)
                    if quality["quality_button_clicked"]:
                        quality["clicked_label"] = target["label"]
                    evidence, selected, error = self._media_evidence(
                        quality_messages, menu, candidate,
                        expected_album or (self._album_claim(default) if default else ""),
                        require_direct=explicit.get("callback_ack") == "failed" or not default,
                        default_marker=result.get("default_marker", ""),
                        need_album_or_direct=True,
                        keywords=keywords,
                    )
                    result["quality_media_candidates"] = evidence
                    if _cancelled(cancel_requested):
                        return fail("operation_cancelled", "media_wait")
                    if explicit.get("provider_error"):
                        return fail(explicit["provider_error"]["error"], "quality_selection")
                    if explicit.get("error"):
                        return fail(explicit["error"], "quality_selection")
                    if not explicit.get("observation_complete"):
                        return fail("provider_timeout" if not evidence else "ambiguous_media", "media_wait")
                    if selected is None:
                        return fail(error, "media_wait")

                quality["selected"] = vmomo_quality
                selected_description = next(row for row in evidence if row["media_msg_id"] == selected.id)
                result["selected_media"] = selected_description
                result["available_quality_labels"] = quality["observed_button_labels"]
                _emit_progress(on_progress, "media_received", media_msg_id=selected.id, selected_quality=vmomo_quality)
                return {
                    **result,
                    "success": True, "media_msg_id": selected.id, "media_version": self._version(selected),
                    "file_info": self._file_info(selected), "media_expires_at": self._media_expiry(selected),
                }
            finally:
                await client.disconnect()

        async def _bounded_request():
            if not expected_candidate or not expected_candidate.get("page_version"):
                return fail("candidate_binding_required", "candidate_lookup")
            deadline = time.monotonic() + timeout
            try:
                return await asyncio.wait_for(_request(deadline), timeout=timeout)
            except Exception as exc:
                provider_error = self._provider_error(exc)
                return {**fail(provider_error["error"], "provider_io"), "provider_error": provider_error}

        return self._run(_bounded_request, media_click=True)

    def stage_download(
        self,
        media_msg_id: int,
        output_dir: Path,
        timeout: float = 300,
        retries: int = 2,
        deadline_monotonic: float | None = None,
        on_progress: ProgressCallback | None = None,
        cancel_requested: CancelCheck | None = None,
        *,
        expected_media_version: str | None = None,
        media_expires_at: float | None = None,
    ) -> dict[str, Any]:
        async def _download():
            started_at = time.monotonic()
            deadline = deadline_monotonic or (started_at + max(0.0, float(timeout)))
            attempts_total = retries + 1
            errors: list[dict[str, Any]] = []
            _emit_progress(on_progress, "media_download_prepare", media_msg_id=media_msg_id, attempts_total=attempts_total)
            client = await self._client()
            try:
                if _cancelled(cancel_requested):
                    return {"success": False, "error": "operation_cancelled", "failure_stage": "media_download"}
                msg = await client.get_messages(self.bot, ids=media_msg_id)
                if not msg or not getattr(msg, "media", None):
                    return {
                        "success": False,
                        "error": "media_message_not_found",
                        "failure_stage": "media_download",
                        "media_msg_id": media_msg_id,
                    }
                if expected_media_version is not None and (
                    not self._is_incoming(msg) or not self._is_audio_document(msg)
                    or self._version(msg) != expected_media_version
                ):
                    return {"success": False, "error": "stale_media", "failure_stage": "media_download"}
                current_expiry = self._media_expiry(msg)
                expires_at = min((when for when in (media_expires_at, current_expiry) if when is not None), default=None)
                output_dir.mkdir(parents=True, exist_ok=True)
                info = self._file_info(msg)
                expected_size = int(info.get("size") or 0) or None
                name = (info.get("file_name") or f"vmomo_{media_msg_id}").strip()
                name = re.sub(r'[\\/:*?"<>|]+', "-", name) or f"vmomo_{media_msg_id}"
                path = output_dir / name
                part_path = path.with_name(f"{path.name}.part")
                for attempt in range(1, attempts_total + 1):
                    if _cancelled(cancel_requested):
                        return {
                            "success": False,
                            "error": "operation_cancelled",
                            "failure_stage": "media_download",
                            "media_msg_id": media_msg_id,
                            "attempts": attempt - 1,
                            "errors": errors,
                        }
                    if expires_at is not None and time.time() >= expires_at:
                        return {"success": False, "error": "resource_expired", "failure_stage": "media_download"}
                    remaining_total = deadline - time.monotonic()
                    if remaining_total <= 0:
                        break
                    if expected_size and part_path.exists() and part_path.stat().st_size > expected_size:
                        part_path.unlink()
                    offset = part_path.stat().st_size if part_path.exists() else 0
                    if expected_size and offset == expected_size:
                        part_path.replace(path)
                        facts = file_facts(path)
                        return {
                            "success": True,
                            "file_path": str(path),
                            "media_msg_id": media_msg_id,
                            "attempts": attempt - 1,
                            "errors": errors,
                            "file": facts,
                            "file_info": info,
                        }
                    attempts_left = attempts_total - attempt + 1
                    attempt_budget = remaining_total / attempts_left
                    attempt_deadline = time.monotonic() + attempt_budget
                    attempt_started = time.monotonic()
                    _emit_progress(
                        on_progress,
                        "media_download",
                        media_msg_id=media_msg_id,
                        attempt=attempt,
                        attempts_total=attempts_total,
                        resumed_from=offset,
                        expected_size=expected_size,
                    )
                    try:
                        last_progress_at = 0.0
                        with part_path.open("ab" if offset else "wb") as handle:
                            iterator = client.iter_download(msg.media, offset=offset, request_size=512 * 1024)
                            while True:
                                if _cancelled(cancel_requested):
                                    return {
                                        "success": False,
                                        "error": "operation_cancelled",
                                        "failure_stage": "media_download",
                                        "media_msg_id": media_msg_id,
                                        "attempts": attempt,
                                        "errors": errors,
                                    }
                                remaining_attempt = attempt_deadline - time.monotonic()
                                if remaining_attempt <= 0:
                                    raise TimeoutError()
                                chunk = await asyncio.wait_for(anext(iterator, None), timeout=remaining_attempt)
                                if expires_at is not None and time.time() >= expires_at:
                                    return {"success": False, "error": "resource_expired", "failure_stage": "media_download"}
                                if chunk is None:
                                    break
                                if not chunk:
                                    continue
                                handle.write(chunk)
                                downloaded = handle.tell()
                                now = time.monotonic()
                                if now - last_progress_at >= 5 or (expected_size and downloaded >= expected_size):
                                    _emit_progress(
                                        on_progress,
                                        "media_download",
                                        media_msg_id=media_msg_id,
                                        attempt=attempt,
                                        attempts_total=attempts_total,
                                        downloaded_bytes=downloaded,
                                        expected_size=expected_size,
                                        percent=round(downloaded * 100 / expected_size, 1) if expected_size else None,
                                    )
                                    last_progress_at = now
                        actual_size = part_path.stat().st_size if part_path.exists() else 0
                        if expected_size and actual_size != expected_size:
                            errors.append(
                                {
                                    "stage": "media_download",
                                    "attempt": attempt,
                                    "error": "size_mismatch",
                                    "error_type": "DownloadSizeMismatch",
                                    "duration_seconds": round(time.monotonic() - attempt_started, 3),
                                    "partial_size": actual_size,
                                    "expected_size": expected_size,
                                }
                            )
                            continue
                        part_path.replace(path)
                        facts = file_facts(path)
                        _emit_progress(
                            on_progress,
                            "media_download_complete",
                            media_msg_id=media_msg_id,
                            attempt=attempt,
                            attempts_total=attempts_total,
                            downloaded_bytes=facts.get("size"),
                            expected_size=expected_size,
                        )
                        return {
                            "success": True,
                            "file_path": str(path),
                            "media_msg_id": media_msg_id,
                            "attempts": attempt,
                            "errors": errors,
                            "duration_seconds": round(time.monotonic() - started_at, 3),
                            "file": facts,
                            "file_info": info,
                        }
                    except Exception as exc:
                        diagnostic = self._provider_error(exc)
                        if diagnostic["error"] == "provider_rate_limited":
                            return {"success": False, **diagnostic, "failure_stage": "media_download", "attempts": attempt}
                        partial_size = part_path.stat().st_size if part_path.exists() else 0
                        errors.append(
                            {
                                "stage": "media_download",
                                "attempt": attempt,
                                **_safe_download_error(exc),
                                "duration_seconds": round(time.monotonic() - attempt_started, 3),
                                "partial_size": partial_size,
                                "expected_size": expected_size,
                            }
                        )
                        _emit_progress(
                            on_progress,
                            "media_download_retry",
                            media_msg_id=media_msg_id,
                            attempt=attempt,
                            attempts_total=attempts_total,
                            error=errors[-1]["error"],
                            partial_size=partial_size,
                            expected_size=expected_size,
                        )
                deadline_exceeded = time.monotonic() >= deadline
                return {
                    "success": False,
                    "error": "download_deadline_exceeded" if deadline_exceeded else "download_failed",
                    "failure_stage": "media_download",
                    "media_msg_id": media_msg_id,
                    "attempts": len(errors),
                    "attempts_total": attempts_total,
                    "errors": errors,
                    "duration_seconds": round(time.monotonic() - started_at, 3),
                    "expected_size": expected_size,
                    "partial_size": part_path.stat().st_size if part_path.exists() else 0,
                    "file_info": info,
                }
            finally:
                await client.disconnect()

        async def _bounded_download():
            remaining = (
                deadline_monotonic - time.monotonic()
                if deadline_monotonic is not None
                else max(0.0, float(timeout))
            )
            if remaining <= 0:
                return {
                    "success": False,
                    "error": "download_deadline_exceeded",
                    "failure_stage": "media_download",
                    "media_msg_id": media_msg_id,
                    "attempts": 0,
                    "attempts_total": retries + 1,
                    "errors": [],
                }
            try:
                return await asyncio.wait_for(_download(), timeout=max(0.001, remaining))
            except Exception as exc:
                provider_error = self._provider_error(exc)
                if provider_error["error"] == "provider_rate_limited":
                    return {"success": False, **provider_error, "failure_stage": "media_download"}
                error = "download_deadline_exceeded" if provider_error["error"] == "provider_timeout" else "download_failed"
                return {
                    "success": False,
                    "error": error,
                    "failure_stage": "media_download",
                    "media_msg_id": media_msg_id,
                    "attempts_total": retries + 1,
                    "errors": [
                        {
                            "stage": "media_download",
                            **provider_error,
                        }
                    ],
                }

        return self._run(_bounded_download)
