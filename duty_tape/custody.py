"""Distributable custody handover reconciliation for the duty recovery desk.

The implementation in this module chooses the first distribution model from the
task: each custody case gets an immutable, sealed, named handover book.  A
customer/outside archive receives a read-only copy of only the books and ticket
sources covered by its access grant.  Cross-case corrections are signed events:
they are recorded once, move the ticket to its sole current case, and cause each
affected case book to be separately voided and reissued.

The module deliberately reuses the recovery terminal's verified locker catalogs
and append-only hash ledger.  A ticket is checked against the locker mapping that
was actually mounted at its signing time, so a later room renumbering/merge does
not rewrite the physical location evidence.
"""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from .canonical import digest_json, sha256_bytes, sha256_text
from .query import parse_csv
from .receiver import RecoveryTerminal
from .sealer import ReceiptError, TestSealer

TICKET_SCHEMA = "duty-tape.custody-ticket/v1"
CORRECTION_SCHEMA = "duty-tape.custody-correction/v1"
GRANT_SCHEMA = "duty-tape.custody-access-grant/v1"
CLEARANCE_SCHEMA = "duty-tape.custody-supervisor-clearance/v1"
BOOK_SCHEMA = "duty-tape.custody-handover-book/v1"
VOID_SCHEMA = "duty-tape.custody-book-void/v1"
REQUEST_SCHEMA = "duty-tape.custody-reconciliation-request/v1"
STATEMENT_SCHEMA = "duty-tape.custody-reconciliation-statement/v1"
TRACE_SCHEMA = "duty-tape.custody-supervisor-trace/v1"
COPY_MANIFEST_SCHEMA = "duty-tape.custody-copy-manifest/v1"

GRANULARITY_RANK = {"aggregate": 0, "summary": 0, "ticket": 1, "evidence": 2}
GRANULARITY_ALIASES = {"summary": "aggregate", "line": "ticket", "lines": "ticket", "full": "evidence"}

MAX_REQUEST_CASES = 2


class CustodyError(RuntimeError):
    """Base class for custody reconciliation failures."""


class CustodyVerificationError(CustodyError):
    """A custody record or sealed book failed verification."""


class CustodyAuthorizationError(CustodyError):
    """A request asked for a case, date, or granularity not allowed."""


class CustodyConflictError(CustodyError):
    """A request/correction id was reused with incompatible content."""


def parse_time(value: str | datetime) -> datetime:
    """Parse an ISO-8601 timestamp, treating naive values as UTC."""
    if isinstance(value, datetime):
        dt = value
    else:
        if not isinstance(value, str) or not value.strip():
            raise CustodyError("a non-empty ISO-8601 timestamp is required")
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def parse_date(value: str) -> str:
    if not isinstance(value, str):
        raise CustodyError("date must be YYYY-MM-DD")
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError as exc:
        raise CustodyError(f"date must be YYYY-MM-DD: {value!r}") from exc
    return value


def normalize_granularity(value: str | None) -> str:
    if value is None:
        return "aggregate"
    normalized = GRANULARITY_ALIASES.get(value, value)
    if normalized not in GRANULARITY_RANK:
        raise CustodyError(f"unknown result granularity: {value!r}")
    return normalized


def _safe_name(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in ("-", "_", ".") else "_" for ch in str(value))


def _atomic_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, sort_keys=True, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def _append_jsonl(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(obj, ensure_ascii=False, sort_keys=True) + "\n")
        f.flush()
        os.fsync(f.fileno())


def _read_jsonl(path: Path) -> list[Any]:
    if not path.exists():
        return []
    out: list[Any] = []
    with path.open("r", encoding="utf-8") as f:
        for lineno, line in enumerate(f, 1):
            if not line.strip():
                continue
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise CustodyError(f"invalid custody JSONL on line {lineno} of {path}: {e}") from e
    return out


def seal_record(sealer: TestSealer, schema: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Seal a canonical custody record and bind its digest in the receipt."""
    record = {"schema": schema, **payload}
    record_digest = digest_json(record)
    receipt = sealer.seal(
        {
            "schema": "duty-tape.custody-receipt/v1",
            "record_schema": schema,
            "record_digest": record_digest,
        }
    )
    return {"record": record, "record_digest": record_digest, "receipt": receipt}


def verify_sealed_record(
    sealer: TestSealer,
    envelope: dict[str, Any],
    *,
    expected_schema: str | Sequence[str] | None = None,
) -> dict[str, Any]:
    """Verify a sealed custody envelope and return its unsigned record."""
    if not isinstance(envelope, dict):
        raise CustodyVerificationError("custody envelope must be an object")
    record = envelope.get("record")
    claimed_digest = envelope.get("record_digest")
    receipt = envelope.get("receipt")
    if not isinstance(record, dict) or not isinstance(claimed_digest, str):
        raise CustodyVerificationError("custody envelope is missing record or digest")
    actual_digest = digest_json(record)
    if claimed_digest != actual_digest:
        raise CustodyVerificationError("custody record digest mismatch")
    if not isinstance(receipt, dict):
        raise CustodyVerificationError("custody record has no seal receipt")
    try:
        payload = sealer.verify(receipt)
    except ReceiptError as e:
        raise CustodyVerificationError(f"custody seal is invalid: {e}") from e
    if payload.get("record_digest") != claimed_digest:
        raise CustodyVerificationError("custody receipt is bound to another record digest")
    if expected_schema is not None:
        allowed = (expected_schema,) if isinstance(expected_schema, str) else tuple(expected_schema)
        if record.get("schema") not in allowed:
            raise CustodyVerificationError(
                f"expected schema {allowed!r}, got {record.get('schema')!r}"
            )
    return record


def build_ticket(
    sealer: TestSealer,
    *,
    ticket_uid: str,
    document_no: str,
    case_id: str,
    business_date: str,
    signed_at: str,
    signer_person_id: str,
    locker_id: str,
    item_count: int = 1,
    platform_sequence: int | str | None = None,
    signer_name: str | None = None,
    signer_role: str = "reviewer",
    room_number: str | None = None,
    client_id: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a signed actual handover ticket."""
    if not ticket_uid or not document_no or not case_id or not signer_person_id or not locker_id:
        raise CustodyError("ticket identity, case, signer, and locker are required")
    if not isinstance(item_count, int) or item_count < 1:
        raise CustodyError("item_count must be a positive integer")
    parse_date(business_date)
    parse_time(signed_at)
    payload: dict[str, Any] = {
        "ticket_uid": ticket_uid,
        "document_no": document_no,
        "case_id": case_id,
        "business_date": business_date,
        "signed_at": signed_at,
        "signer_person_id": signer_person_id,
        "signer_name": signer_name,
        "signer_role": signer_role,
        "locker_id": locker_id,
        "room_number": room_number,
        "platform_sequence": platform_sequence,
        "item_count": item_count,
        "client_id": client_id,
    }
    if extra:
        payload.update(extra)
    return seal_record(sealer, TICKET_SCHEMA, payload)


def build_correction(
    sealer: TestSealer,
    *,
    correction_id: str,
    ticket_uid: str,
    document_no: str,
    from_case_id: str,
    to_case_id: str,
    reason: str,
    signed_by: str,
    issued_at: str,
    effective_date: str | None = None,
) -> dict[str, Any]:
    """Create a real signed case reassignment correction."""
    if from_case_id == to_case_id:
        raise CustodyError("a cross-case correction must name two different cases")
    if not reason or not signed_by:
        raise CustodyError("correction reason and signing supervisor are required")
    parse_time(issued_at)
    if effective_date is not None:
        parse_date(effective_date)
    return seal_record(
        sealer,
        CORRECTION_SCHEMA,
        {
            "correction_id": correction_id,
            "ticket_uid": ticket_uid,
            "document_no": document_no,
            "from_case_id": from_case_id,
            "to_case_id": to_case_id,
            "reason": reason,
            "signed_by": signed_by,
            "issued_at": issued_at,
            "effective_date": effective_date,
        },
    )


def build_access_grant(
    sealer: TestSealer,
    *,
    grant_id: str,
    external_id: str,
    external_name: str,
    case_ids: Sequence[str],
    max_granularity: str = "ticket",
    allowed_dates: Sequence[str] | None = None,
    valid_from: str | None = None,
    valid_to: str | None = None,
    issued_at: str | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Create a signed outside-archive access statement."""
    cases = list(dict.fromkeys(case_ids))
    if not cases or len(cases) > MAX_REQUEST_CASES:
        raise CustodyError(f"an access grant must name 1..{MAX_REQUEST_CASES} cases")
    max_granularity = normalize_granularity(max_granularity)
    dates = [parse_date(d) for d in allowed_dates] if allowed_dates is not None else None
    if valid_from is not None:
        parse_time(valid_from)
    if valid_to is not None:
        parse_time(valid_to)
    if issued_at is not None:
        parse_time(issued_at)
    return seal_record(
        sealer,
        GRANT_SCHEMA,
        {
            "grant_id": grant_id,
            "external_id": external_id,
            "external_name": external_name,
            "case_ids": cases,
            "max_granularity": max_granularity,
            "allowed_dates": dates,
            "valid_from": valid_from,
            "valid_to": valid_to,
            "issued_at": issued_at,
            "note": note,
        },
    )


def build_supervisor_clearance(
    sealer: TestSealer,
    *,
    clearance_id: str,
    supervisor_id: str,
    request_id: str,
    case_ids: Sequence[str],
    date: str,
    issued_at: str,
    scope: str = "source_trace",
) -> dict[str, Any]:
    """Create the supervisor's request-scoped instruction to select sources."""
    parse_date(date)
    parse_time(issued_at)
    cases = list(dict.fromkeys(case_ids))
    if not cases:
        raise CustodyError("clearance must name at least one case")
    return seal_record(
        sealer,
        CLEARANCE_SCHEMA,
        {
            "clearance_id": clearance_id,
            "supervisor_id": supervisor_id,
            "request_id": request_id,
            "case_ids": cases,
            "date": date,
            "scope": scope,
            "issued_at": issued_at,
        },
    )


def build_reconciliation_request(
    *,
    request_id: str,
    grant_id: str,
    external_id: str,
    case_ids: Sequence[str],
    date: str,
    granularity: str = "ticket",
    delivery_version: str,
    book_versions: dict[str, int] | None = None,
    submitted_at: str | None = None,
) -> dict[str, Any]:
    """Build the outside archive's reconciliation request.

    ``delivery_version`` identifies the retained handover-document version held
    by the requester.  ``book_versions`` optionally pins an old sealed book for
    recomputing an old balance from its original signed copy.
    """
    if not request_id or not grant_id or not external_id or not delivery_version:
        raise CustodyError("request id, grant, external id, and delivery version are required")
    cases = list(dict.fromkeys(case_ids))
    if not cases or len(cases) > MAX_REQUEST_CASES:
        raise CustodyError(f"a request may name 1..{MAX_REQUEST_CASES} cases")
    return {
        "schema": REQUEST_SCHEMA,
        "request_id": request_id,
        "grant_id": grant_id,
        "external_id": external_id,
        "case_ids": cases,
        "date": parse_date(date),
        "granularity": normalize_granularity(granularity),
        "delivery_version": delivery_version,
        "book_versions": dict(book_versions or {}),
        "submitted_at": submitted_at,
    }


def verify_book_envelope(envelope: dict[str, Any], sealer: TestSealer) -> dict[str, Any]:
    """Verify a sealed book, every embedded ticket, corrections, and totals."""
    book = verify_sealed_record(sealer, envelope, expected_schema=BOOK_SCHEMA)
    ticket_count = 0
    item_count = 0
    seen_uids: set[str] = set()
    for entry in book.get("tickets", []):
        if not isinstance(entry, dict):
            raise CustodyVerificationError("book ticket entry is not an object")
        ticket_env = entry.get("ticket_envelope")
        ticket = verify_sealed_record(sealer, ticket_env, expected_schema=TICKET_SCHEMA)
        uid = ticket.get("ticket_uid")
        if not isinstance(uid, str) or uid in seen_uids:
            raise CustodyVerificationError(f"book contains duplicate ticket uid {uid!r}")
        seen_uids.add(uid)
        if entry.get("ticket_digest") != ticket_env.get("record_digest"):
            raise CustodyVerificationError(f"book source digest mismatch for {uid}")
        if int(entry.get("item_count", -1)) != int(ticket.get("item_count", -2)):
            raise CustodyVerificationError(f"book item count mismatch for {uid}")
        if entry.get("allocated_case_id") != book.get("case_id"):
            raise CustodyVerificationError(f"ticket {uid} is not allocated to this book's case")
        ticket_count += 1
        item_count += int(ticket["item_count"])
    for correction_env in book.get("corrections", []):
        verify_sealed_record(sealer, correction_env, expected_schema=CORRECTION_SCHEMA)
    totals = book.get("totals") or {}
    if int(totals.get("ticket_count", -1)) != ticket_count:
        raise CustodyVerificationError("book ticket total does not recompute")
    if int(totals.get("item_count", -1)) != item_count:
        raise CustodyVerificationError("book item total does not recompute")
    return {
        "valid": True,
        "book": book,
        "totals": {"ticket_count": ticket_count, "item_count": item_count},
    }


def reconcile_book_file(path: str | os.PathLike[str], sealer: TestSealer | None = None) -> dict[str, Any]:
    """Verify an exported read-only book file without a terminal or network."""
    p = Path(path)
    envelope = _read_json(p, None)
    if envelope is None:
        raise CustodyError(f"book file does not exist or is empty: {p}")
    checked = verify_book_envelope(envelope, sealer or TestSealer())
    book = checked["book"]
    return {
        "path": str(p),
        "valid": True,
        "book_id": book["book_id"],
        "case_id": book["case_id"],
        "business_date": book["business_date"],
        "version": book["version"],
        "created_at": book["created_at"],
        "totals": checked["totals"],
        "ticket_uids": [e["ticket_uid"] for e in book["tickets"]],
    }


def offline_old_account(
    book_path: str | os.PathLike[str],
    *,
    pending_correction_ids: Sequence[str] = (),
    wait_for_correction: bool = False,
    sealer: TestSealer | None = None,
) -> dict[str, Any]:
    """Return only the amount provable from an old signed copy during outage.

    An old book always proves its own issuance-time balance.  It must never be
    presented as a current unchanged balance when a correction is known to be
    outstanding.  Callers may either return the explicitly historical account
    or choose to wait for the replacement book.
    """
    reconciled = reconcile_book_file(book_path, sealer=sealer)
    pending = list(pending_correction_ids)
    base = {
        "mode": "waiting_for_correction_book" if wait_for_correction else "old_signed_account_only",
        "currency": "as_of_book_issuance",
        "book_path": reconciled["path"],
        "book_id": reconciled["book_id"],
        "case_id": reconciled["case_id"],
        "business_date": reconciled["business_date"],
        "book_version": reconciled["version"],
        "issued_at": reconciled["created_at"],
        "old_totals": reconciled["totals"],
        "pending_correction_ids": pending,
        "can_prove_issuance_amount": True,
        "can_sign_current_no_change": False,
    }
    if pending and not wait_for_correction:
        base["warning"] = (
            "A correction is known but its replacement book has not been received; "
            "this is the old signed balance only, not the current balance."
        )
    if wait_for_correction:
        base["message"] = "Waiting for the separately reissued sealed book; no current change is signed."
    return base


class CustodyDesk:
    """Durable custody state attached to a :class:`RecoveryTerminal` root."""

    def __init__(
        self,
        terminal_or_root: RecoveryTerminal | str | os.PathLike[str],
        *,
        sealer: TestSealer | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        if isinstance(terminal_or_root, RecoveryTerminal):
            self.terminal = terminal_or_root
        else:
            terminal_kwargs: dict[str, Any] = {}
            if sealer is not None:
                terminal_kwargs["sealer"] = sealer
            if clock is not None:
                terminal_kwargs["clock"] = clock
            self.terminal = RecoveryTerminal(Path(terminal_or_root), **terminal_kwargs)
        self.root = Path(self.terminal.root) / "custody"
        self.sealer = self.terminal.sealer or TestSealer()
        self._clock = self.terminal.clock

        self.tickets_path = self.root / "tickets.jsonl"
        self.corrections_path = self.root / "corrections.jsonl"
        self.voids_path = self.root / "voids.jsonl"
        self.reviewers_path = self.root / "reviewers.json"
        self.cases_path = self.root / "cases.json"
        self.index_path = self.root / "books" / "index.json"
        self.grants_dir = self.root / "grants"
        self.clearances_dir = self.root / "clearances"
        self.requests_dir = self.root / "requests"
        self.statements_dir = self.root / "statements"
        self.traces_dir = self.root / "traces"

        for d in (
            self.root,
            self.root / "books",
            self.grants_dir,
            self.clearances_dir,
            self.requests_dir,
            self.statements_dir,
            self.traces_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
        if not self.index_path.exists():
            _atomic_json(
                self.index_path,
                {"schema": "duty-tape.custody-book-index/v1", "books": {}, "current": {}},
            )
        if not self.reviewers_path.exists():
            _atomic_json(self.reviewers_path, {"schema": "duty-tape.reviewer-roster/v1", "assignments": []})
        if not self.cases_path.exists():
            _atomic_json(self.cases_path, {"schema": "duty-tape.custody-cases/v1", "cases": {}})

    @classmethod
    def open(
        cls,
        root: str | os.PathLike[str],
        *,
        sealer: TestSealer | None = None,
        clock: Callable[[], str] | None = None,
    ) -> "CustodyDesk":
        return cls(root, sealer=sealer, clock=clock)

    def now(self) -> str:
        return self._clock()

    def _event(self, event_type: str, **fields: Any) -> dict[str, Any]:
        return self.terminal._event(f"custody_{event_type}", **fields)

    # ------------------------------------------------------------- registries

    def register_case(self, case_id: str, case_name: str) -> dict[str, Any]:
        data = _read_json(self.cases_path, {"cases": {}})
        data.setdefault("cases", {})[case_id] = {
            "case_id": case_id,
            "case_name": case_name,
            "registered_at": self.now(),
        }
        _atomic_json(self.cases_path, data)
        self._event("case_registered", case_id=case_id, case_name=case_name)
        return data["cases"][case_id]

    def case_name(self, case_id: str) -> str:
        data = _read_json(self.cases_path, {"cases": {}})
        return data.get("cases", {}).get(case_id, {}).get("case_name", case_id)

    def register_reviewer_assignment(self, assignment: dict[str, Any]) -> dict[str, Any]:
        required = ("assignment_id", "person_id", "role", "valid_from", "valid_to")
        missing = [k for k in required if not assignment.get(k)]
        if missing:
            raise CustodyError(f"reviewer assignment missing {missing}")
        parse_time(assignment["valid_from"])
        parse_time(assignment["valid_to"])
        if parse_time(assignment["valid_to"]) <= parse_time(assignment["valid_from"]):
            raise CustodyError("reviewer tenure interval must be positive")
        data = _read_json(self.reviewers_path, {"assignments": []})
        assignments = data.setdefault("assignments", [])
        for i, old in enumerate(assignments):
            if old.get("assignment_id") == assignment["assignment_id"]:
                assignments[i] = dict(assignment)
                break
        else:
            assignments.append(dict(assignment))
        _atomic_json(self.reviewers_path, data)
        self._event(
            "reviewer_registered",
            assignment_id=assignment["assignment_id"],
            person_id=assignment["person_id"],
            role=assignment["role"],
            locker_id=assignment.get("locker_id"),
            case_ids=assignment.get("case_ids", []),
        )
        return assignment

    def register_reviewers_csv(self, csv_text: str) -> list[dict[str, Any]]:
        rows = list(csv.DictReader(io.StringIO(csv_text)))
        registered: list[dict[str, Any]] = []
        for i, row in enumerate(rows, 1):
            if not any((v or "").strip() for v in row.values() if isinstance(v, str)):
                continue
            case_ids = [
                x.strip()
                for x in re_split(row.get("case_ids") or row.get("cases") or "")
                if x.strip()
            ]
            locker_ids = [
                x.strip()
                for x in re_split(row.get("locker_ids") or row.get("locker_id") or "")
                if x.strip()
            ]
            assignment = {
                "assignment_id": (row.get("assignment_id") or f"REV-{i:03d}").strip(),
                "person_id": (row.get("person_id") or "").strip(),
                "name": (row.get("name") or "").strip() or None,
                "role": (row.get("role") or "reviewer").strip(),
                "locker_id": locker_ids[0] if locker_ids else None,
                "locker_ids": locker_ids,
                "case_ids": case_ids,
                "valid_from": (row.get("valid_from") or "").strip(),
                "valid_to": (row.get("valid_to") or "").strip(),
            }
            registered.append(self.register_reviewer_assignment(assignment))
        return registered

    def _assignments(self) -> list[dict[str, Any]]:
        return _read_json(self.reviewers_path, {"assignments": []}).get("assignments", [])

    def register_access_grant(self, envelope: dict[str, Any]) -> dict[str, Any]:
        grant = verify_sealed_record(self.sealer, envelope, expected_schema=GRANT_SCHEMA)
        path = self.grants_dir / f"{_safe_name(grant['grant_id'])}.json"
        _atomic_json(path, envelope)
        self._event(
            "access_grant_registered",
            grant_id=grant["grant_id"],
            external_id=grant["external_id"],
            case_ids=grant["case_ids"],
            max_granularity=grant["max_granularity"],
        )
        return grant

    def get_grant(self, grant_id: str) -> dict[str, Any]:
        path = self.grants_dir / f"{_safe_name(grant_id)}.json"
        if not path.exists():
            raise CustodyAuthorizationError(f"unknown access grant {grant_id!r}")
        envelope = _read_json(path, None)
        return verify_sealed_record(self.sealer, envelope, expected_schema=GRANT_SCHEMA)

    def register_supervisor_clearance(self, envelope: dict[str, Any]) -> dict[str, Any]:
        clearance = verify_sealed_record(self.sealer, envelope, expected_schema=CLEARANCE_SCHEMA)
        path = self.clearances_dir / f"{_safe_name(clearance['clearance_id'])}.json"
        _atomic_json(path, envelope)
        self._event(
            "supervisor_clearance_registered",
            clearance_id=clearance["clearance_id"],
            supervisor_id=clearance["supervisor_id"],
            request_id=clearance["request_id"],
            case_ids=clearance["case_ids"],
            date=clearance["date"],
        )
        return clearance

    # ------------------------------------------------------------ locker proof

    def locker_view_at(self, when: str | datetime) -> dict[str, Any]:
        """Return the sealed locker generation appropriate at ``when``.

        Catalogs are immutable mounted snapshots.  Selection is based on the
        sealed locker artifact's issued data time (with catalog/generation as
        tie-breakers), so a ticket signed before a later relocation can still be
        checked against the old mapping even when the recovery tape is fed after
        the wall-clock date changed.
        """
        target = parse_time(when)
        candidates: list[tuple[datetime, int, int, Path, dict[str, Any], dict[str, Any]]] = []
        for catalog_dir in self.terminal.catalogs.glob("cat-*"):
            if not catalog_dir.is_dir() or not catalog_dir.name[4:].isdigit():
                continue
            manifest = _read_json(catalog_dir / "manifest.json", None)
            if not isinstance(manifest, dict):
                continue
            entry = manifest.get("artifacts", {}).get("lockers")
            if not isinstance(entry, dict):
                continue
            try:
                data_time = parse_time(entry.get("issued_at") or manifest.get("created_at", ""))
            except CustodyError:
                continue
            if data_time > target:
                continue
            candidates.append(
                (
                    data_time,
                    int(entry.get("generation", 0)),
                    int(manifest.get("version", 0)),
                    catalog_dir,
                    manifest,
                    entry,
                )
            )
        if not candidates:
            raise CustodyError(f"no sealed mounted locker catalog is known at {target.isoformat()}")
        data_time, _generation, _catalog_version, catalog_dir, manifest, entry = max(
            candidates, key=lambda x: (x[0], x[1], x[2])
        )

        locker_file = catalog_dir / entry.get("file", "lockers.csv")
        text = locker_file.read_text(encoding="utf-8")
        if sha256_text(text) != entry.get("body_sha256"):
            raise CustodyVerificationError(f"historical locker file hash mismatch in {catalog_dir.name}")
        artifact = self.terminal.get_artifact(entry["digest"])
        if artifact is None:
            raise CustodyVerificationError(f"historical locker artifact {entry['digest']} is absent")
        rows = parse_csv(text)
        mapping = {
            row.get("locker_id", ""): (row.get("locker_number") or row.get("number") or "")
            for row in rows
            if row.get("locker_id")
        }
        event_seq = None
        for event in self.terminal.history({"catalog_switched"}):
            if event.get("catalog") == catalog_dir.name:
                event_seq = event.get("seq")
                break
        return {
            "catalog": catalog_dir.name,
            "catalog_version": manifest.get("version"),
            "catalog_created_at": manifest.get("created_at"),
            "locker_issued_at": entry.get("issued_at"),
            "selection_basis": "sealed_locker_issued_at",
            "digest": entry["digest"],
            "artifact_id": entry.get("artifact_id"),
            "mapping": mapping,
            "event_seq": event_seq,
        }

    def _assignment_for_ticket(self, ticket: dict[str, Any]) -> dict[str, Any]:
        signed_at = parse_time(ticket["signed_at"])
        matches: list[dict[str, Any]] = []
        for assignment in self._assignments():
            if assignment.get("person_id") != ticket.get("signer_person_id"):
                continue
            if assignment.get("role") not in ("reviewer", "阅卷员"):
                continue
            try:
                valid_from = parse_time(assignment["valid_from"])
                valid_to = parse_time(assignment["valid_to"])
            except (CustodyError, KeyError):
                continue
            if not (valid_from <= signed_at <= valid_to):
                continue
            locker_ids = assignment.get("locker_ids") or (
                [assignment["locker_id"]] if assignment.get("locker_id") else []
            )
            if locker_ids and ticket.get("locker_id") not in locker_ids:
                continue
            case_ids = assignment.get("case_ids") or []
            if case_ids and ticket.get("case_id") not in case_ids:
                continue
            matches.append(assignment)
        if not matches:
            raise CustodyError(
                "no active reviewer role/tenure/locker/case assignment valid at signing "
                f"for {ticket.get('signer_person_id')} at {ticket.get('signed_at')}"
            )
        # Prefer the narrowest assignment (one locker/case scope) when overlapping
        # service assignments exist; this keeps the admission provenance explicit.
        return sorted(
            matches,
            key=lambda a: (
                len(a.get("locker_ids") or ([a["locker_id"]] if a.get("locker_id") else [])),
                len(a.get("case_ids") or []),
                a.get("assignment_id", ""),
            ),
        )[0]

    def resolve_ticket_locker(self, ticket: dict[str, Any]) -> dict[str, Any]:
        view = self.locker_view_at(ticket.get("signed_at") or ticket.get("business_date"))
        locker_id = ticket["locker_id"]
        if locker_id not in view["mapping"]:
            raise CustodyError(
                f"locker {locker_id!r} is absent from the locker catalog mounted at signing; "
                "current room numbers must not be substituted"
            )
        mounted_number = view["mapping"][locker_id]
        declared = ticket.get("room_number") or ticket.get("locker_number")
        if declared is not None and declared != mounted_number:
            raise CustodyError(
                f"ticket room label {declared!r} does not match the mounted-at-signing "
                f"number {mounted_number!r} for {locker_id!r}"
            )
        return {
            "locker_id": locker_id,
            "declared_room_number": declared,
            "room_number_at_signing": mounted_number,
            "room_label_match": True,
            "locker_catalog": view["catalog"],
            "locker_catalog_version": view["catalog_version"],
            "mounted_locker_digest": view["digest"],
            "mounted_locker_artifact_id": view["artifact_id"],
            "resolved_at": self.now(),
        }

    # ---------------------------------------------------------------- tickets

    def ticket_wrappers(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for wrapper in _read_jsonl(self.tickets_path):
            ticket_env = wrapper.get("ticket")
            record = (ticket_env or {}).get("record", {})
            uid = record.get("ticket_uid")
            if isinstance(uid, str):
                out[uid] = wrapper
        return out

    def ingest_ticket(self, envelope: dict[str, Any], *, source_band: str | None = None) -> dict[str, Any]:
        ticket = verify_sealed_record(self.sealer, envelope, expected_schema=TICKET_SCHEMA)
        parse_date(ticket["business_date"])
        parse_time(ticket["signed_at"])
        # Reconciliation date isolation uses business_date.  A signed timestamp
        # after midnight may therefore belong to the previous business date.

        uid = ticket["ticket_uid"]
        existing = self.ticket_wrappers().get(uid)
        if existing is not None:
            if existing["ticket"].get("record_digest") == envelope.get("record_digest"):
                return {"status": "already_ingested", "ticket_uid": uid, "admission": existing.get("admission")}
            raise CustodyConflictError(f"ticket_uid {uid!r} was reused with different signed content")

        assignment = self._assignment_for_ticket(ticket)
        locker_proof = self.resolve_ticket_locker(ticket)
        admission = {
            "ticket_uid": uid,
            "ticket_digest": envelope["record_digest"],
            "admitted_at": self.now(),
            "source_band": source_band,
            "approved_case_id": ticket["case_id"],
            "approval_state": "approved_initial_case",
            "assignment": {
                "assignment_id": assignment.get("assignment_id"),
                "person_id": assignment.get("person_id"),
                "name": assignment.get("name"),
                "role": assignment.get("role"),
                "valid_from": assignment.get("valid_from"),
                "valid_to": assignment.get("valid_to"),
                "locker_id": assignment.get("locker_id"),
                "case_ids": assignment.get("case_ids", []),
            },
            "locker": locker_proof,
        }
        wrapper = {"ticket": envelope, "admission": admission}
        _append_jsonl(self.tickets_path, wrapper)
        self._event(
            "ticket_admitted",
            ticket_uid=uid,
            document_no=ticket.get("document_no"),
            case_id=ticket["case_id"],
            business_date=ticket["business_date"],
            item_count=ticket["item_count"],
            signer_person_id=ticket["signer_person_id"],
            locker_id=ticket["locker_id"],
            mounted_locker_digest=locker_proof["mounted_locker_digest"],
            source_band=source_band,
        )
        return {"status": "admitted", "ticket_uid": uid, "admission": admission}

    def ingest_tickets(
        self,
        envelopes: Sequence[dict[str, Any]],
        *,
        source_band: str | None = None,
        strict: bool = True,
    ) -> dict[str, Any]:
        accepted: list[str] = []
        already: list[str] = []
        rejected: list[dict[str, Any]] = []
        for envelope in envelopes:
            try:
                result = self.ingest_ticket(envelope, source_band=source_band)
                uid = result["ticket_uid"]
                if result["status"] == "already_ingested":
                    already.append(uid)
                else:
                    accepted.append(uid)
            except (CustodyError, CustodyVerificationError, ReceiptError, KeyError, ValueError) as e:
                rejected.append({"error": str(e)})
                self._event("ticket_rejected", error=str(e), source_band=source_band)
                if strict:
                    raise
        return {"accepted": accepted, "already_ingested": already, "rejected": rejected}

    # ------------------------------------------------------------- corrections

    def correction_envelopes(self) -> list[dict[str, Any]]:
        return _read_jsonl(self.corrections_path)

    def correction_by_id(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for env in self.correction_envelopes():
            record = env.get("record", {})
            cid = record.get("correction_id")
            if isinstance(cid, str):
                out[cid] = env
        return out

    def verified_corrections(self) -> list[dict[str, Any]]:
        return [
            verify_sealed_record(self.sealer, env, expected_schema=CORRECTION_SCHEMA)
            for env in self.correction_envelopes()
        ]

    def current_allocation(
        self,
        ticket: dict[str, Any],
        *,
        corrections: Sequence[dict[str, Any]] | None = None,
    ) -> tuple[str, str | None, str]:
        """Return the sole current case, latest correction id, and status."""
        case_id = ticket["case_id"]
        correction_id: str | None = None
        for correction in self.verified_corrections() if corrections is None else corrections:
            if correction.get("ticket_uid") != ticket.get("ticket_uid"):
                continue
            # Stored corrections are applied in append order.  Each application
            # checked the then-current source case, so this chain is authoritative.
            case_id = correction["to_case_id"]
            correction_id = correction["correction_id"]
        status = "corrected" if correction_id else "original"
        return case_id, correction_id, status

    def apply_correction(self, envelope: dict[str, Any], *, source_band: str | None = None) -> dict[str, Any]:
        correction = verify_sealed_record(self.sealer, envelope, expected_schema=CORRECTION_SCHEMA)
        cid = correction["correction_id"]
        prior = self.correction_by_id().get(cid)
        if prior is not None:
            if prior.get("record_digest") != envelope.get("record_digest"):
                raise CustodyConflictError(f"correction id {cid!r} reused with different content")
            return {
                "status": "already_applied",
                "correction": correction,
                "correction_digest": envelope["record_digest"],
                "new_books": [],
                "voids": [],
            }

        wrappers = self.ticket_wrappers()
        wrapper = wrappers.get(correction["ticket_uid"])
        if wrapper is None:
            raise CustodyError(f"correction references unknown ticket {correction['ticket_uid']!r}")
        ticket = verify_sealed_record(self.sealer, wrapper["ticket"], expected_schema=TICKET_SCHEMA)
        if correction.get("document_no") != ticket.get("document_no"):
            raise CustodyError("correction document number does not match the original ticket")
        current_case, _, _ = self.current_allocation(ticket)
        if correction["from_case_id"] != current_case:
            raise CustodyError(
                f"correction source case {correction['from_case_id']!r} is not the ticket's "
                f"current case {current_case!r}; corrections must follow the real signed chain"
            )
        if correction["to_case_id"] == current_case:
            raise CustodyError("correction does not move the ticket to a different current case")

        # Commit the signed correction exactly once before deriving replacements.
        _append_jsonl(self.corrections_path, envelope)
        self._event(
            "correction_applied",
            correction_id=cid,
            ticket_uid=correction["ticket_uid"],
            document_no=correction["document_no"],
            from_case_id=correction["from_case_id"],
            to_case_id=correction["to_case_id"],
            signed_by=correction["signed_by"],
            source_band=source_band,
        )

        business_date = ticket["business_date"]
        affected_cases = [correction["from_case_id"], correction["to_case_id"]]
        new_books: list[dict[str, Any]] = []
        for case_id in affected_cases:
            new_books.append(
                self.seal_case_book(
                    case_id,
                    business_date,
                    reason="cross_case_correction_reissue",
                    correction_envelope=envelope,
                )
            )

        voids: list[dict[str, Any]] = []
        for book_result in new_books:
            parent_id = book_result["index_entry"].get("parent_book_id")
            if not parent_id:
                continue
            void_envelope = self._void_book(
                parent_id,
                correction_id=cid,
                correction_digest=envelope["record_digest"],
                superseded_by=book_result["book"]["record"]["book_id"],
                reason=correction.get("reason", "cross-case correction"),
            )
            voids.append(void_envelope)

        return {
            "status": "applied",
            "correction": correction,
            "correction_digest": envelope["record_digest"],
            "new_books": new_books,
            "voids": voids,
        }

    def apply_correction_file(self, path: str | os.PathLike[str]) -> list[dict[str, Any]]:
        results = []
        for envelope in _read_jsonl(Path(path)):
            results.append(self.apply_correction(envelope, source_band=str(path)))
        return results

    # ------------------------------------------------------------------ books

    def index(self) -> dict[str, Any]:
        return _read_json(self.index_path, {"books": {}, "current": {}})

    def _save_index(self, index: dict[str, Any]) -> None:
        _atomic_json(self.index_path, index)

    def book_path(self, case_id: str, date: str, version: int) -> Path:
        return (
            self.root
            / "books"
            / _safe_name(case_id)
            / _safe_name(date)
            / f"v{int(version):03d}"
            / "book.json"
        )

    def load_book(
        self,
        *,
        book_id: str | None = None,
        case_id: str | None = None,
        date: str | None = None,
        version: int | None = None,
    ) -> dict[str, Any]:
        index = self.index()
        path: Path | None = None
        if book_id is not None:
            entry = index.get("books", {}).get(book_id)
            if entry is None:
                raise CustodyError(f"unknown book id {book_id!r}")
            path = Path(entry["path"])
        elif case_id is not None and date is not None and version is not None:
            path = self.book_path(case_id, date, version)
        elif case_id is not None and date is not None:
            current_id = index.get("current", {}).get(f"{case_id}::{date}")
            if current_id is None:
                raise CustodyError(f"no sealed book for case {case_id!r} on {date!r}")
            entry = index["books"][current_id]
            path = Path(entry["path"])
        else:
            raise CustodyError("load_book requires book_id or case_id+date")
        if path is None or not path.exists():
            raise CustodyError(f"book file is missing: {path}")
        envelope = _read_json(path, None)
        if not isinstance(envelope, dict):
            raise CustodyVerificationError(f"book file is corrupt: {path}")
        return envelope

    def verify_book(self, envelope: dict[str, Any]) -> dict[str, Any]:
        return verify_book_envelope(envelope, self.sealer)

    def _book_entry_from_ticket(
        self,
        wrapper: dict[str, Any],
        *,
        corrections: Sequence[dict[str, Any]],
    ) -> dict[str, Any]:
        ticket_env = wrapper["ticket"]
        ticket = verify_sealed_record(self.sealer, ticket_env, expected_schema=TICKET_SCHEMA)
        current_case, correction_id, _ = self.current_allocation(ticket, corrections=corrections)
        admission = wrapper.get("admission", {})
        locker = admission.get("locker", {})
        recorded_case = ticket["case_id"]
        if correction_id and recorded_case != current_case:
            allocation_status = "corrected_in"
        elif correction_id:
            allocation_status = "corrected_chain"
        else:
            allocation_status = "original"
        return {
            "ticket_uid": ticket["ticket_uid"],
            "document_no": ticket["document_no"],
            "platform_sequence": ticket.get("platform_sequence"),
            "item_count": int(ticket["item_count"]),
            "business_date": ticket["business_date"],
            "signed_at": ticket["signed_at"],
            "signer_person_id": ticket["signer_person_id"],
            "signer_name": ticket.get("signer_name"),
            "signer_role": ticket.get("signer_role"),
            "locker_id": ticket["locker_id"],
            "room_number_at_signing": locker.get("room_number_at_signing", ticket.get("room_number")),
            "mounted_locker_digest": locker.get("mounted_locker_digest"),
            "mounted_locker_artifact_id": locker.get("mounted_locker_artifact_id"),
            "assignment_id": (admission.get("assignment") or {}).get("assignment_id"),
            "recorded_case_id": recorded_case,
            "allocated_case_id": current_case,
            "allocation_status": allocation_status,
            "correction_id": correction_id,
            "ticket_digest": ticket_env["record_digest"],
            "ticket_envelope": ticket_env,
            "admission": admission,
        }

    def seal_case_book(
        self,
        case_id: str,
        business_date: str,
        *,
        case_name: str | None = None,
        reason: str = "initial_seal",
        correction_envelope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        parse_date(business_date)
        name = case_name or self.case_name(case_id)
        corrections = self.verified_corrections()
        wrappers = [
            w
            for w in self.ticket_wrappers().values()
            if w["ticket"]["record"].get("business_date") == business_date
        ]
        entries = [
            self._book_entry_from_ticket(w, corrections=corrections)
            for w in wrappers
        ]
        entries = [entry for entry in entries if entry["allocated_case_id"] == case_id]
        entries.sort(
            key=lambda e: (
                e["platform_sequence"] if isinstance(e["platform_sequence"], int) else 10**9,
                e["signed_at"],
                e["ticket_uid"],
            )
        )

        ticket_date_by_uid = {
            w["ticket"]["record"]["ticket_uid"]: w["ticket"]["record"]["business_date"]
            for w in wrappers
        }
        relevant_corrections = [
            env
            for env in self.correction_envelopes()
            if ticket_date_by_uid.get(env["record"].get("ticket_uid")) == business_date
            and (
                env["record"].get("from_case_id") == case_id
                or env["record"].get("to_case_id") == case_id
            )
        ]

        index = self.index()
        key = f"{case_id}::{business_date}"
        current_id = index.get("current", {}).get(key)
        parent_entry = index.get("books", {}).get(current_id) if current_id else None
        version = int(parent_entry["version"]) + 1 if parent_entry else 1
        book_id = f"BOOK-{_safe_name(case_id)}-{business_date}-v{version:03d}"

        locker_sources: dict[str, dict[str, Any]] = {}
        for entry in entries:
            digest = entry.get("mounted_locker_digest")
            if digest:
                locker_sources[digest] = {
                    "digest": digest,
                    "artifact_id": entry.get("mounted_locker_artifact_id"),
                }

        revision_changes = [
            {
                "correction_id": c["record"]["correction_id"],
                "correction_digest": c.get("record_digest"),
                "ticket_uid": c["record"]["ticket_uid"],
                "document_no": c["record"]["document_no"],
                "from_case_id": c["record"]["from_case_id"],
                "to_case_id": c["record"]["to_case_id"],
                "reason": c["record"]["reason"],
                "signed_by": c["record"]["signed_by"],
                "issued_at": c["record"]["issued_at"],
            }
            for c in relevant_corrections
            if c["record"].get("from_case_id") == case_id
        ]

        book_payload = {
            "book_id": book_id,
            "case_id": case_id,
            "case_name": name,
            "business_date": business_date,
            "version": version,
            "parent_book_id": parent_entry["book_id"] if parent_entry else None,
            "status": "sealed",
            "created_at": self.now(),
            "issued_by": "cabinet-custody-desk",
            "reason": reason,
            "totals": {
                "ticket_count": len(entries),
                "item_count": sum(int(e["item_count"]) for e in entries),
            },
            "tickets": entries,
            "corrections": relevant_corrections,
            "revision_changes": revision_changes,
            "locker_sources": list(locker_sources.values()),
        }
        envelope = seal_record(self.sealer, BOOK_SCHEMA, book_payload)
        checked = verify_book_envelope(envelope, self.sealer)
        path = self.book_path(case_id, business_date, version)
        _atomic_json(path, envelope)

        index_entry = {
            "book_id": book_id,
            "case_id": case_id,
            "case_name": name,
            "business_date": business_date,
            "version": version,
            "path": str(path),
            "digest": envelope["record_digest"],
            "status": "sealed",
            "created_at": book_payload["created_at"],
            "parent_book_id": book_payload["parent_book_id"],
            "correction_ids": [c["record"]["correction_id"] for c in relevant_corrections],
        }
        index.setdefault("books", {})[book_id] = index_entry
        index.setdefault("current", {})[key] = book_id
        self._save_index(index)
        self._event(
            "book_sealed",
            book_id=book_id,
            case_id=case_id,
            business_date=business_date,
            version=version,
            digest=envelope["record_digest"],
            ticket_count=checked["totals"]["ticket_count"],
            item_count=checked["totals"]["item_count"],
            parent_book_id=book_payload["parent_book_id"],
            reason=reason,
        )
        return {"book": envelope, "path": str(path), "index_entry": index_entry, "totals": checked["totals"]}

    @staticmethod
    def _correction_ticket_date(env: dict[str, Any], wrappers: Sequence[dict[str, Any]]) -> str | None:
        uid = env.get("record", {}).get("ticket_uid")
        for w in wrappers:
            if w.get("ticket", {}).get("record", {}).get("ticket_uid") == uid:
                return w["ticket"]["record"].get("business_date")
        return None

    def _void_book(
        self,
        book_id: str,
        *,
        correction_id: str,
        correction_digest: str,
        superseded_by: str,
        reason: str,
    ) -> dict[str, Any]:
        index = self.index()
        entry = index["books"][book_id]
        old_envelope = self.load_book(book_id=book_id)
        old_book = verify_sealed_record(self.sealer, old_envelope, expected_schema=BOOK_SCHEMA)
        void_record = {
            "void_id": f"VOID-{_safe_name(book_id)}",
            "book_id": book_id,
            "book_digest": entry["digest"],
            "case_id": entry["case_id"],
            "business_date": entry["business_date"],
            "version": entry["version"],
            "correction_id": correction_id,
            "correction_digest": correction_digest,
            "superseded_by_book_id": superseded_by,
            "reason": reason,
            "voided_at": self.now(),
        }
        void_envelope = seal_record(self.sealer, VOID_SCHEMA, void_record)
        void_path = Path(entry["path"]).parent / "void.json"
        _atomic_json(void_path, void_envelope)
        _append_jsonl(self.voids_path, void_envelope)

        entry["status"] = "voided_superseded"
        entry["void_id"] = void_record["void_id"]
        entry["superseded_by"] = superseded_by
        entry["voided_at"] = void_record["voided_at"]
        self._save_index(index)
        self._event(
            "book_voided",
            book_id=book_id,
            case_id=entry["case_id"],
            business_date=entry["business_date"],
            version=entry["version"],
            correction_id=correction_id,
            superseded_by=superseded_by,
            void_path=str(void_path),
        )
        return void_envelope

    def verify_current_allocation_once(self, business_date: str | None = None) -> dict[str, Any]:
        """Assert every current ticket has exactly one current case book."""
        index = self.index()
        occurrences: dict[str, list[str]] = {}
        current_books = 0
        for key, book_id in index.get("current", {}).items():
            case_id, date = key.split("::", 1)
            if business_date is not None and date != business_date:
                continue
            envelope = self.load_book(book_id=book_id)
            checked = self.verify_book(envelope)
            current_books += 1
            for entry in checked["book"]["tickets"]:
                occurrences.setdefault(entry["ticket_uid"], []).append(case_id)
        duplicates = {uid: cases for uid, cases in occurrences.items() if len(cases) != 1}
        return {
            "valid": not duplicates,
            "business_date": business_date,
            "current_books": current_books,
            "ticket_occurrences": occurrences,
            "duplicate_or_missing": duplicates,
        }

    # ------------------------------------------------------------ requests

    def _authorize_request(self, request: dict[str, Any]) -> dict[str, Any]:
        if request.get("schema") != REQUEST_SCHEMA:
            raise CustodyError("request has wrong schema")
        rid = request.get("request_id")
        if not isinstance(rid, str) or not rid:
            raise CustodyError("request_id is required")
        parse_date(request.get("date", ""))
        granularity = normalize_granularity(request.get("granularity"))
        request["granularity"] = granularity
        grant = self.get_grant(request["grant_id"])
        if request.get("external_id") != grant["external_id"]:
            raise CustodyAuthorizationError("request external_id does not match its grant")
        requested_cases = request.get("case_ids")
        if not isinstance(requested_cases, list) or not requested_cases:
            raise CustodyAuthorizationError("request must name case_ids")
        if len(requested_cases) > MAX_REQUEST_CASES:
            raise CustodyAuthorizationError(f"at most {MAX_REQUEST_CASES} cases may be requested")
        for case_id in requested_cases:
            if case_id not in grant["case_ids"]:
                raise CustodyAuthorizationError(
                    f"external {grant['external_id']!r} is not granted case {case_id!r}"
                )
        if grant.get("allowed_dates") and request["date"] not in grant["allowed_dates"]:
            raise CustodyAuthorizationError(
                f"date {request['date']} is outside grant allowed dates {grant['allowed_dates']}"
            )
        if GRANULARITY_RANK[granularity] > GRANULARITY_RANK[grant["max_granularity"]]:
            raise CustodyAuthorizationError(
                f"requested granularity {granularity!r} exceeds grant maximum "
                f"{grant['max_granularity']!r}"
            )
        now = parse_time(self.now())
        if grant.get("valid_from") and now < parse_time(grant["valid_from"]):
            raise CustodyAuthorizationError("access grant is not yet valid")
        if grant.get("valid_to") and now > parse_time(grant["valid_to"]):
            raise CustodyAuthorizationError("access grant has expired")
        if not request.get("delivery_version"):
            raise CustodyError("delivery_version is required")
        return grant

    @staticmethod
    def _public_ticket_entry(entry: dict[str, Any]) -> dict[str, Any]:
        return {
            "ticket_uid": entry["ticket_uid"],
            "document_no": entry["document_no"],
            "platform_sequence": entry["platform_sequence"],
            "item_count": entry["item_count"],
            "business_date": entry["business_date"],
            "signed_at": entry["signed_at"],
            "signer_person_id": entry["signer_person_id"],
            "signer_name": entry.get("signer_name"),
            "signer_role": entry.get("signer_role"),
            "locker_id": entry["locker_id"],
            "room_number_at_signing": entry.get("room_number_at_signing"),
            "mounted_locker_digest": entry.get("mounted_locker_digest"),
            "mounted_locker_artifact_id": entry.get("mounted_locker_artifact_id"),
            "assignment_id": entry.get("assignment_id"),
            "recorded_case_id": entry.get("recorded_case_id"),
            "allocated_case_id": entry["allocated_case_id"],
            "allocation_status": entry.get("allocation_status"),
            "correction_id": entry.get("correction_id"),
            "ticket_digest": entry["ticket_digest"],
            "ticket_envelope": entry["ticket_envelope"],
        }

    def _answer_case(self, request: dict[str, Any], case_id: str) -> dict[str, Any]:
        date = request["date"]
        pinned_version = (request.get("book_versions") or {}).get(case_id)
        index = self.index()
        key = f"{case_id}::{date}"
        current_id = index.get("current", {}).get(key)

        if pinned_version is not None:
            envelope = self.load_book(case_id=case_id, date=date, version=int(pinned_version))
            mode = "historical_pinned_signed_copy"
        elif current_id is not None:
            envelope = self.load_book(book_id=current_id)
            mode = "current_sealed_book"
        else:
            empty_result: dict[str, Any] = {
                "case_id": case_id,
                "case_name": self.case_name(case_id),
                "business_date": date,
                "book_available": False,
                "book_id": None,
                "book_version": None,
                "account_mode": "no_sealed_book_for_date",
                "totals": {"ticket_count": 0, "item_count": 0},
            }
            if request["granularity"] != "aggregate":
                empty_result["tickets"] = []
            return empty_result

        checked = self.verify_book(envelope)
        book = checked["book"]
        index_entry = index.get("books", {}).get(book["book_id"], {})
        if pinned_version is None and book["book_id"] != current_id:
            mode = "index_mismatch"
        elif pinned_version is not None and current_id and book["book_id"] == current_id:
            mode = "pinned_current_book"

        correction_ids = [c["record"]["correction_id"] for c in book.get("corrections", [])]
        result: dict[str, Any] = {
            "case_id": case_id,
            "case_name": book.get("case_name") or self.case_name(case_id),
            "business_date": book["business_date"],
            "book_available": True,
            "book_id": book["book_id"],
            "book_version": book["version"],
            "book_digest": envelope["record_digest"],
            "book_index_status": index_entry.get("status", "unknown"),
            "account_mode": mode,
            "issued_at": book["created_at"],
            "parent_book_id": book.get("parent_book_id"),
            "totals": checked["totals"],
            "correction_count": len(correction_ids),
        }
        granularity = request["granularity"]
        if granularity != "aggregate":
            # Ticket-level and evidence responses may carry source identities and
            # correction chain details; aggregate grants receive totals only.
            result["correction_ids"] = correction_ids
            result["revision_changes"] = book.get("revision_changes", [])
            result["locker_sources"] = book.get("locker_sources", [])
            result["tickets"] = [self._public_ticket_entry(e) for e in book["tickets"]]
        if granularity == "evidence":
            result["book_envelope"] = envelope
        return result

    def answer_request(self, request: dict[str, Any]) -> dict[str, Any]:
        """Answer an outside archive request idempotently.

        A repeated ``request_id`` returns the same signed statement committed
        before an interrupted transport can be retried.  A different payload
        for the same request id is a conflict.
        """
        normalized = dict(request)
        rid = normalized.get("request_id")
        if not isinstance(rid, str) or not rid:
            raise CustodyError("request_id is required")
        request_path = self.requests_dir / f"{_safe_name(rid)}.json"
        statement_path = self.statements_dir / f"{_safe_name(rid)}.json"

        if statement_path.exists():
            stored_statement = _read_json(statement_path, None)
            statement = verify_sealed_record(self.sealer, stored_statement, expected_schema=STATEMENT_SCHEMA)
            stored_request = statement.get("request") or _read_json(request_path, None)
            if digest_json(stored_request) != digest_json(normalized):
                raise CustodyConflictError(f"request_id {rid!r} was retried with a different payload")
            self._event("statement_replayed", request_id=rid, statement_id=statement["statement_id"])
            return {
                "replayed": True,
                "request_id": rid,
                "request": stored_request,
                "statement": stored_statement,
                "statement_digest": stored_statement["record_digest"],
                "result": statement["result"],
            }

        grant = self._authorize_request(normalized)
        case_results = [self._answer_case(normalized, case_id) for case_id in normalized["case_ids"]]
        combined = {
            "ticket_count": sum(c.get("totals", {}).get("ticket_count", 0) for c in case_results),
            "item_count": sum(c.get("totals", {}).get("item_count", 0) for c in case_results),
        }
        response_uids: list[str] = []
        for case_result in case_results:
            for ticket in case_result.get("tickets") or []:
                response_uids.append(ticket["ticket_uid"])
        allocation_in_response = {
            "unique_ticket_uids": len(set(response_uids)),
            "ticket_occurrences": len(response_uids),
            "valid": len(set(response_uids)) == len(response_uids),
        }
        result = {
            "request_id": rid,
            "external_id": normalized["external_id"],
            "grant_id": grant["grant_id"],
            "date": normalized["date"],
            "granularity": normalized["granularity"],
            "delivery_version": normalized["delivery_version"],
            "case_ids": normalized["case_ids"],
            "cases": case_results,
            "combined_totals": combined,
            "allocation_in_response": allocation_in_response,
        }
        statement_payload = {
            "statement_id": f"STMT-{rid}",
            "request_id": rid,
            "issued_at": self.now(),
            "request_digest": digest_json(normalized),
            "request": normalized,
            "result": result,
        }
        statement_envelope = seal_record(self.sealer, STATEMENT_SCHEMA, statement_payload)
        # Verify before committing the external receipt.
        verify_sealed_record(self.sealer, statement_envelope, expected_schema=STATEMENT_SCHEMA)
        _atomic_json(request_path, normalized)
        _atomic_json(statement_path, statement_envelope)
        self._event(
            "statement_issued",
            request_id=rid,
            statement_id=statement_payload["statement_id"],
            external_id=normalized["external_id"],
            grant_id=grant["grant_id"],
            date=normalized["date"],
            case_ids=normalized["case_ids"],
            granularity=normalized["granularity"],
            delivery_version=normalized["delivery_version"],
            combined_totals=combined,
            statement_digest=statement_envelope["record_digest"],
        )
        return {
            "replayed": False,
            "request_id": rid,
            "request": normalized,
            "statement": statement_envelope,
            "statement_digest": statement_envelope["record_digest"],
            "result": result,
        }

    def resend_statement(self, request_id: str) -> dict[str, Any]:
        path = self.statements_dir / f"{_safe_name(request_id)}.json"
        if not path.exists():
            raise CustodyError(f"no committed statement for request {request_id!r}")
        envelope = _read_json(path, None)
        statement = verify_sealed_record(self.sealer, envelope, expected_schema=STATEMENT_SCHEMA)
        return {
            "replayed": True,
            "request_id": request_id,
            "statement": envelope,
            "statement_digest": envelope["record_digest"],
            "result": statement["result"],
        }

    # ------------------------------------------------------- supervisor trace

    def supervisor_trace(self, clearance_envelope: dict[str, Any], request_id: str) -> dict[str, Any]:
        clearance = verify_sealed_record(self.sealer, clearance_envelope, expected_schema=CLEARANCE_SCHEMA)
        if clearance["request_id"] != request_id:
            raise CustodyAuthorizationError("clearance is bound to a different request id")
        statement_path = self.statements_dir / f"{_safe_name(request_id)}.json"
        if not statement_path.exists():
            raise CustodyError(f"request {request_id!r} has no issued statement")
        statement_env = _read_json(statement_path, None)
        statement = verify_sealed_record(self.sealer, statement_env, expected_schema=STATEMENT_SCHEMA)
        request = statement["request"]
        if set(clearance["case_ids"]) != set(request["case_ids"]):
            raise CustodyAuthorizationError(
                "clearance case set does not exactly match the reconciled request"
            )
        if clearance["date"] != request["date"]:
            raise CustodyAuthorizationError("clearance date does not match request date")

        trace_cases: list[dict[str, Any]] = []
        for case_result in statement["result"]["cases"]:
            book_env = self.load_book(book_id=case_result["book_id"]) if case_result.get("book_id") else None
            if book_env is None:
                trace_cases.append(
                    {
                        "case_id": case_result["case_id"],
                        "date": request["date"],
                        "book_available": False,
                        "total": case_result["totals"],
                        "sources": [],
                    }
                )
                continue
            checked = self.verify_book(book_env)
            sources = []
            for entry in checked["book"]["tickets"]:
                ticket = verify_sealed_record(
                    self.sealer, entry["ticket_envelope"], expected_schema=TICKET_SCHEMA
                )
                sources.append(
                    {
                        "ticket_uid": ticket["ticket_uid"],
                        "document_no": ticket["document_no"],
                        "platform_sequence": ticket.get("platform_sequence"),
                        "item_count": int(ticket["item_count"]),
                        "business_date": ticket["business_date"],
                        "signed_at": ticket["signed_at"],
                        "signer_person_id": ticket["signer_person_id"],
                        "locker_id": ticket["locker_id"],
                        "room_number_at_signing": entry.get("room_number_at_signing"),
                        "mounted_locker_digest": entry.get("mounted_locker_digest"),
                        "assignment_id": entry.get("assignment_id"),
                        "allocated_case_id": entry["allocated_case_id"],
                        "allocation_status": entry.get("allocation_status"),
                        "correction_id": entry.get("correction_id"),
                        "ticket_digest": entry["ticket_digest"],
                        "ticket_receipt_valid": True,
                        "source_kind": "signed_actual_handover_ticket",
                    }
                )
            trace_cases.append(
                {
                    "case_id": checked["book"]["case_id"],
                    "case_name": checked["book"].get("case_name"),
                    "date": checked["book"]["business_date"],
                    "book_id": checked["book"]["book_id"],
                    "book_version": checked["book"]["version"],
                    "book_digest": book_env["record_digest"],
                    "book_receipt_valid": True,
                    "total": checked["totals"],
                    "sources": sources,
                    "corrections": [
                        {
                            "correction_id": c["record"]["correction_id"],
                            "ticket_uid": c["record"]["ticket_uid"],
                            "from_case_id": c["record"]["from_case_id"],
                            "to_case_id": c["record"]["to_case_id"],
                            "correction_digest": c.get("record_digest"),
                        }
                        for c in checked["book"].get("corrections", [])
                    ],
                }
            )

        trace = {
            "schema": TRACE_SCHEMA,
            "clearance_id": clearance["clearance_id"],
            "supervisor_id": clearance["supervisor_id"],
            "request_id": request_id,
            "statement_id": statement["statement_id"],
            "statement_digest": statement_env["record_digest"],
            "date": request["date"],
            "granularity": request["granularity"],
            "delivery_version": request["delivery_version"],
            "cases": trace_cases,
            "total_ticket_count": sum(c["total"]["ticket_count"] for c in trace_cases),
            "total_item_count": sum(c["total"]["item_count"] for c in trace_cases),
        }
        trace_envelope = seal_record(self.sealer, TRACE_SCHEMA, trace)
        trace_path = self.traces_dir / f"{_safe_name(request_id)}.json"
        _atomic_json(trace_path, trace_envelope)
        self._event(
            "supervisor_trace_issued",
            clearance_id=clearance["clearance_id"],
            supervisor_id=clearance["supervisor_id"],
            request_id=request_id,
            trace_digest=trace_envelope["record_digest"],
            total_item_count=trace["total_item_count"],
        )
        return {"trace": trace, "trace_envelope": trace_envelope, "path": str(trace_path)}

    # ------------------------------------------------------------- copies

    def export_book_copy(
        self,
        case_id: str,
        business_date: str,
        destination: str | os.PathLike[str],
        *,
        version: int | None = None,
        external_id: str = "external-archive",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if version is None:
            envelope = self.load_book(case_id=case_id, date=business_date)
        else:
            envelope = self.load_book(case_id=case_id, date=business_date, version=version)
        checked = self.verify_book(envelope)
        book = checked["book"]
        dest_root = Path(destination)
        out_dir = (
            dest_root
            / _safe_name(external_id)
            / _safe_name(case_id)
            / _safe_name(business_date)
            / f"v{book['version']:03d}"
        )
        out_dir.mkdir(parents=True, exist_ok=True)
        book_path = out_dir / "book.json"
        _atomic_json(book_path, envelope)
        try:
            book_path.chmod(0o444)
        except OSError:
            pass

        # An exported superseded book must carry its separate void receipt and
        # the signed correction chain, so the old copy retains correction status
        # without rewriting the immutable old book.
        files = ["book.json"]
        source_entry = self.index().get("books", {}).get(book["book_id"], {})
        source_dir = Path(source_entry["path"]).parent if source_entry.get("path") else None
        if source_dir is not None:
            void_source = source_dir / "void.json"
            if void_source.exists():
                void_envelope = _read_json(void_source, None)
                void_record = verify_sealed_record(self.sealer, void_envelope, expected_schema=VOID_SCHEMA)
                void_dest = out_dir / "void.json"
                _atomic_json(void_dest, void_envelope)
                try:
                    void_dest.chmod(0o444)
                except OSError:
                    pass
                files.append("void.json")

                correction_envelope = self.correction_by_id().get(void_record["correction_id"])
                if correction_envelope is not None:
                    correction_dir = out_dir / "corrections"
                    correction_dir.mkdir(parents=True, exist_ok=True)
                    correction_name = f"{_safe_name(void_record['correction_id'])}.json"
                    correction_dest = correction_dir / correction_name
                    _atomic_json(correction_dest, correction_envelope)
                    try:
                        correction_dest.chmod(0o444)
                    except OSError:
                        pass
                    files.append(f"corrections/{correction_name}")

        manifest = {
            "schema": COPY_MANIFEST_SCHEMA,
            "external_id": external_id,
            "request_id": request_id,
            "case_id": case_id,
            "business_date": business_date,
            "book_id": book["book_id"],
            "book_version": book["version"],
            "book_digest": envelope["record_digest"],
            "book_file_sha256": sha256_bytes(book_path.read_bytes()),
            "exported_at": self.now(),
            "read_only": True,
            "files": files,
            "totals": checked["totals"],
        }
        manifest_path = out_dir / "copy-manifest.json"
        _atomic_json(manifest_path, manifest)
        self._event(
            "client_copy_exported",
            external_id=external_id,
            case_id=case_id,
            business_date=business_date,
            book_id=book["book_id"],
            version=book["version"],
            destination=str(out_dir),
            request_id=request_id,
        )
        return {
            "directory": str(out_dir),
            "book_path": str(book_path),
            "manifest_path": str(manifest_path),
            "manifest": manifest,
            "files": files,
            "book_digest": envelope["record_digest"],
        }

    def export_request_copy(self, request_id: str, destination: str | os.PathLike[str]) -> dict[str, Any]:
        statement_path = self.statements_dir / f"{_safe_name(request_id)}.json"
        if not statement_path.exists():
            raise CustodyError(f"no statement for request {request_id!r}")
        statement_env = _read_json(statement_path, None)
        statement = verify_sealed_record(self.sealer, statement_env, expected_schema=STATEMENT_SCHEMA)
        request = statement["request"]
        external_id = request["external_id"]
        # A sealed book contains per-ticket sources.  Aggregate-only propagation
        # receives the sealed aggregate statement but not the full named book.
        distribute_books = request.get("granularity") != "aggregate"
        exports: list[dict[str, Any]] = []
        if distribute_books:
            for case_result in statement["result"]["cases"]:
                if not case_result.get("book_available"):
                    continue
                exports.append(
                    self.export_book_copy(
                        case_result["case_id"],
                        request["date"],
                        destination,
                        version=case_result["book_version"],
                        external_id=external_id,
                        request_id=request_id,
                    )
                )
        statement_dir = Path(destination) / _safe_name(external_id) / "statements"
        statement_dir.mkdir(parents=True, exist_ok=True)
        statement_path_out = statement_dir / f"{_safe_name(request_id)}.statement.json"
        _atomic_json(statement_path_out, statement_env)
        try:
            statement_path_out.chmod(0o444)
        except OSError:
            pass
        return {
            "request_id": request_id,
            "external_id": external_id,
            "granularity": request.get("granularity"),
            "book_copies_distributed": distribute_books,
            "exports": exports,
            "statement_path": str(statement_path_out),
        }

    # --------------------------------------------------------------- status

    def status(self) -> dict[str, Any]:
        index = self.index()
        return {
            "root": str(self.root),
            "tickets": len(self.ticket_wrappers()),
            "corrections": len(self.correction_envelopes()),
            "voids": len(_read_jsonl(self.voids_path)),
            "reviewer_assignments": len(self._assignments()),
            "cases": _read_json(self.cases_path, {"cases": {}}).get("cases", {}),
            "books": list(index.get("books", {}).values()),
            "current": index.get("current", {}),
            "statements": [p.name for p in self.statements_dir.glob("*.json")],
        }


def re_split(value: str) -> list[str]:
    """Split CSV list fields on commas, semicolons, pipes, or whitespace."""
    import re

    return re.split(r"[,;|\s]+", value or "")
