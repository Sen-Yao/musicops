from __future__ import annotations

from typing import Any
from urllib.parse import urlencode

from musicops.operation_types import OperationStatus, TERMINAL_OPERATION_STATUSES


PROTOCOL_VERSION = "1"
MAX_CONTRACTS = 12
MAX_WAIT_SECONDS = 20


def service_guide(build: dict[str, Any], schema_digest: str) -> dict[str, Any]:
    return {
        "ok": True,
        "service": "musicops",
        "protocol_version": PROTOCOL_VERSION,
        "git_commit": build["git_commit"],
        "schema_digest": schema_digest,
        "purpose": "Discover, verify, acquire, and manage tracks using independent server-side actions.",
        "discovery": {
            "start": "/protocol?topic=start",
            "catalog": "/actions?view=catalog",
            "compact": "/actions?names=navidrome.search,library.read&view=compact",
            "full": "/actions?names=library.read&view=full",
            "max_selected_actions": MAX_CONTRACTS,
            "rule": "Read only the actions required for the task. Use full for nested schemas, advanced cases and validation.",
        },
        "library_evidence": {
            "navidrome.search": "Ordinary keyword search; returns indexed candidates and audio properties without reading files.",
            "library.read": "Live evidence for one file by path or resource identity.",
            "library.search": "Specialist physical-file audit only: scope=locate or scope=complete. Not a second ordinary search.",
        },
        "resource_semantics": {
            "rule": "A selected resource reference carries its digest and available semantic attributes. Text, indexed evidence and verified file evidence remain distinct.",
            "lyrics": "library.read lyrics.choices exposes language and description when the source format provides them. Normalized staging reports preserved attributes and explicit conversion losses.",
            "cover": "Explicit cover sources are validated by source, digest, MIME, signature and image decode. Failures identify the validation stage, and a rejected explicit source is not silently replaced.",
            "staged_file_id": "Pass library.import.prepare.result.staged_file.temporary_file_id to library.import. The preview binds the target and manifest.",
            "download_ref": "Pass the Operation ID of a successful normalized_staged download.fetch to library.import.prepare. While its payload and temporary file remain available, the server revalidates source Operation, expiry, file kind, digest and manifest binding. Conflicting explicit fields are rejected.",
            "inspect_ref": "For accepted media, pass download.inspect.result.inspect_ref to download.fetch. The server rechecks the original message version and expiry without clicking. It derives search, candidate and selected tier. normalized_staged also needs the metadata binding.",
            "vmomo_recovery": "Read error.detail.retry_after_seconds. provider_settling gates new media clicks only. provider_rate_limited affects all Vmomo calls. A blocked_before_io refusal creates no Bot interaction. Reassess clicked failures before another attempt.",
            "vmomo_media": "Search proves only that Vmomo listed a candidate. An unattributed quality control proves neither candidate nor tier availability. Default inspection observes default media. HQ, SQ or Hi-Res inspection requires its displayed control and reports media only when attributable. ambiguous_media leaves this candidate or media unconfirmed, not the whole task; another identity-supported candidate or song may be considered. Actual encoding, sample rate and bit depth require a verified audio file.",
            "navidrome": "Navidrome search and visibility verification describe indexed state. They do not establish current file contents or audio properties. library.read provides live file evidence.",
        },
        "submit": {
            "method": "POST",
            "path": "/operations",
            "body_example": {
                "action": "library.read", "input": {"file_path": "Example Song.mp3", "include": ["audio"]},
                "request_id": "example-unique-intent-001",
            },
            "idempotency": "Choose a stable request_id per intent. Reuse it with identical input after ambiguous transport. HTTP 409 means the ID already represents different intent.",
            "validation": "HTTP 422 action_input_invalid lists input errors. It reports whether an Operation or business side effects were created. Read the contract to discover write inputs.",
        },
        "operations": {
            "lookup": "/operations/{operation_id}",
            "lookup_by_request_id": "/operations?request_id={request_id}",
            "active": [OperationStatus.QUEUED, OperationStatus.RUNNING],
            "terminal": sorted(TERMINAL_OPERATION_STATUSES),
            "result": "Read operation.status and operation.result or operation.error. HTTP success only confirms the observation.",
            "wait": {
                "path": "/operations/{operation_id}?wait_seconds=15",
                "max_seconds": MAX_WAIT_SECONDS,
                "timed_out": "HTTP 200 with wait.timed_out=true means observation ended while active. Continue observing the same operation_id.",
                "disconnect": "Connection closure leaves the Operation running under its existing lifecycle.",
            },
            "views": {
                "evidence": "?view=evidence omits echoed input and mutation plan while retaining public result, warnings, progress and error.",
                "status": "?view=status omits result, input and mutation plan. Use evidence or full for terminal business evidence.",
                "tracks": "?view=tracks selects track identity, indexed path, group and audio fields from navidrome.search; it keeps search scope and errors.",
                "full": "?full=true includes detailed result and public events, subject to payload retention.",
            },
            "cancel": {
                "method": "POST", "path": "/operations/{operation_id}/cancel",
                "rule": "Queued work can be cancelled. Running cancellation is cooperative and action-dependent. A request to cancel is not a terminal status or a reversal of writes.",
            },
            "retry": "Inspect error.detail, retryable and uncertainty. A retry of terminal business intent needs a new ID and current evidence. Identical request_id replays the same operation.",
        },
        "approval": {
            "rule": "Use live execution policy. In personal_auto, the caller needs explicit user intent before writing. In strict, review the returned approval before execution. Permanent deletion requires explicit user authorization.",
            "read": "/approvals/{approval_id}",
            "review": "Open the returned review_path or review_url and inspect paths, before/after evidence and relevant full lyrics or cover. Treat the review URL as sensitive.",
            "execute": {
                "method": "POST", "path": "/approvals/{approval_id}/execute",
                "required": ["request_id", "actor", "reason", "approved_at"],
                "approved_at": "Actual approval time in Unix epoch seconds.",
                "rule": "Approval is single-use; preserve the same body and request_id for transport recovery. Expired or changed evidence requires a fresh preview and approval.",
            },
        },
    }


def _outline(value: Any) -> Any:
    if isinstance(value, list):
        return [_outline(item) for item in value]
    if isinstance(value, dict):
        return {
            ("definition" if key == "$ref" else key):
            item.rsplit("/", 1)[-1] if key == "$ref" else _outline(item)
            for key, item in value.items() if key not in {"title", "discriminator"}
        }
    return value


def discovery_view(row: dict[str, Any], view: str) -> dict[str, Any]:
    if view == "full":
        return row
    guidance = row.get("guidance", {})
    schema = row["input_schema"]
    properties = schema.get("properties", {})
    name = row["name"]
    compact_path = "/actions?" + urlencode({"name": name, "view": "compact"})
    full_path = "/actions?" + urlencode({"name": name, "view": "full"})
    common = {
        "name": name,
        "summary": guidance.get("summary", ""),
        "risk": row["risk"],
        "availability": row["availability"],
        "requires_approval": row["requires_approval"],
        "confirmation_policy": row["confirmation_policy"],
        "execution_mode": row["execution_mode"],
    }
    if "availability_reason" in row:
        common["availability_reason"] = row["availability_reason"]
    if view == "catalog":
        return {
            **common,
            "required": schema.get("required", []),
            "result": next(iter(guidance.get("returns", [])), ""),
            "contract": compact_path,
        }
    example_input = guidance.get("example", {}).get("input", {})
    nested = {}
    for name, definition in schema.get("$defs", {}).items():
        essential = definition.get("required", [])
        if essential:
            nested[name] = essential
    preferred = {field: spec for field, spec in properties.items() if not spec.get("deprecated")}
    return {
        **common,
        "required": schema.get("required", []),
        # Compact presents the preferred surface. Full retains all legacy selectors.
        "input": {field: _outline(spec) for field, spec in preferred.items()},
        **({"legacy_inputs": "Supported for existing callers; see full_contract."} if len(preferred) != len(properties) else {}),
        "example_input_fields": list(example_input),
        **({"definition_required_fields": nested} if nested else {}),
        **({"nested_schema": "Follow full_contract for referenced nested definitions."} if "$defs" in schema else {}),
        **{key: row[key] for key in ("operation_profile", "data_handling") if key in row},
        "operation_max_attempts": row["operation_max_attempts"],
        "lease_recovery_safe": row["lease_recovery_safe"],
        "guidance": {key: value for key, value in guidance.items() if key != "summary" and value},
        "full_contract": full_path,
        "contract_digest": row["contract_digest"],
    }
