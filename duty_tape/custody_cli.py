"""Command-line operations for distributable custody reconciliation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, List

from .custody import (
    CustodyError,
    CustodyDesk,
    build_access_grant,
    build_correction,
    build_reconciliation_request,
    build_supervisor_clearance,
    build_ticket,
    reconcile_book_file,
    verify_sealed_record,
)
from .sealer import TestSealer


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True))


def _sealer(args: argparse.Namespace) -> TestSealer:
    key_file = getattr(args, "seal_key_file", None)
    return TestSealer.from_key_file(key_file)


def _desk(args: argparse.Namespace) -> CustodyDesk:
    from .receiver import RecoveryTerminal

    terminal = RecoveryTerminal(args.root, sealer=_sealer(args))
    return CustodyDesk(terminal)


def _read_envelope_or_jsonl(path: str | Path) -> List[dict[str, Any]]:
    p = Path(path)
    text = p.read_text(encoding="utf-8").strip()
    if not text:
        return []
    if p.suffix.lower() == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    obj = json.loads(text)
    if isinstance(obj, list):
        return obj
    return [obj]


def _case_versions(values: List[str] | None) -> dict[str, int]:
    out: dict[str, int] = {}
    for value in values or []:
        if "=" not in value:
            raise argparse.ArgumentTypeError("--book-version expects CASE=VERSION")
        case_id, version = value.split("=", 1)
        if not version.isdigit():
            raise argparse.ArgumentTypeError("--book-version version must be an integer")
        out[case_id] = int(version)
    return out


def cmd_custody(args: argparse.Namespace) -> int:
    action = args.custody_action
    sealer = _sealer(args)

    if action == "register-case":
        desk = _desk(args)
        _print_json(desk.register_case(args.case_id, args.case_name))
        return 0

    if action == "register-reviewers":
        desk = _desk(args)
        text = Path(args.file).read_text(encoding="utf-8")
        _print_json({"registered": desk.register_reviewers_csv(text)})
        return 0

    if action == "new-ticket":
        ticket = build_ticket(
            sealer,
            ticket_uid=args.ticket_uid,
            document_no=args.document_no,
            case_id=args.case_id,
            business_date=args.date,
            signed_at=args.signed_at,
            signer_person_id=args.signer_id,
            signer_name=args.signer_name,
            signer_role=args.signer_role,
            locker_id=args.locker_id,
            room_number=args.room_number,
            platform_sequence=args.platform_sequence,
            item_count=args.item_count,
            client_id=args.client_id,
        )
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(ticket, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_json({"wrote": args.out, "ticket_digest": ticket["record_digest"]})
        return 0

    if action == "ingest-tickets":
        desk = _desk(args)
        envelopes = _read_envelope_or_jsonl(args.file)
        _print_json(desk.ingest_tickets(envelopes, source_band=args.source_band, strict=not args.partial))
        return 0

    if action == "seal-book":
        desk = _desk(args)
        result = desk.seal_case_book(
            args.case_id,
            args.date,
            case_name=args.case_name,
            reason=args.reason,
        )
        _print_json(
            {
                "book_id": result["index_entry"]["book_id"],
                "path": result["path"],
                "digest": result["book"]["record_digest"],
                "totals": result["totals"],
            }
        )
        return 0

    if action == "new-correction":
        correction = build_correction(
            sealer,
            correction_id=args.correction_id,
            ticket_uid=args.ticket_uid,
            document_no=args.document_no,
            from_case_id=args.from_case,
            to_case_id=args.to_case,
            reason=args.reason,
            signed_by=args.signed_by,
            issued_at=args.issued_at,
            effective_date=args.effective_date,
        )
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(correction, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_json({"wrote": args.out, "correction_digest": correction["record_digest"]})
        return 0

    if action == "apply-correction":
        desk = _desk(args)
        envelopes = _read_envelope_or_jsonl(args.file)
        results = [desk.apply_correction(env, source_band=args.source_band) for env in envelopes]
        _print_json(
            [
                {
                    "status": r["status"],
                    "correction_id": r["correction"]["correction_id"],
                    "new_books": [b["index_entry"]["book_id"] for b in r.get("new_books", [])],
                    "voids": [v["record"]["void_id"] for v in r.get("voids", [])],
                }
                for r in results
            ]
        )
        return 0

    if action == "new-grant":
        grant = build_access_grant(
            sealer,
            grant_id=args.grant_id,
            external_id=args.external_id,
            external_name=args.external_name,
            case_ids=args.case_id,
            max_granularity=args.max_granularity,
            allowed_dates=args.allowed_date or None,
            valid_from=args.valid_from,
            valid_to=args.valid_to,
            issued_at=args.issued_at,
            note=args.note,
        )
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(grant, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_json({"wrote": args.out, "grant_digest": grant["record_digest"]})
        return 0

    if action == "register-grant":
        desk = _desk(args)
        envelope = json.loads(Path(args.file).read_text(encoding="utf-8"))
        _print_json(desk.register_access_grant(envelope))
        return 0

    if action == "new-clearance":
        clearance = build_supervisor_clearance(
            sealer,
            clearance_id=args.clearance_id,
            supervisor_id=args.supervisor_id,
            request_id=args.request_id,
            case_ids=args.case_id,
            date=args.date,
            issued_at=args.issued_at,
            scope=args.scope,
        )
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(clearance, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        _print_json({"wrote": args.out, "clearance_digest": clearance["record_digest"]})
        return 0

    if action == "register-clearance":
        desk = _desk(args)
        envelope = json.loads(Path(args.file).read_text(encoding="utf-8"))
        _print_json(desk.register_supervisor_clearance(envelope))
        return 0

    if action == "answer-request":
        desk = _desk(args)
        request = build_reconciliation_request(
            request_id=args.request_id,
            grant_id=args.grant_id,
            external_id=args.external_id,
            case_ids=args.case_id,
            date=args.date,
            granularity=args.granularity,
            delivery_version=args.delivery_version,
            book_versions=_case_versions(args.book_version),
            submitted_at=args.submitted_at,
        )
        answer = desk.answer_request(request)
        if args.out:
            Path(args.out).write_text(
                json.dumps(answer["statement"], ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        _print_json(answer)
        return 0

    if action == "resend-statement":
        desk = _desk(args)
        _print_json(desk.resend_statement(args.request_id))
        return 0

    if action == "trace":
        desk = _desk(args)
        clearance = json.loads(Path(args.clearance_file).read_text(encoding="utf-8"))
        result = desk.supervisor_trace(clearance, args.request_id)
        _print_json(result)
        return 0

    if action == "export-request":
        desk = _desk(args)
        _print_json(desk.export_request_copy(args.request_id, args.to))
        return 0

    if action == "verify-book":
        _print_json(reconcile_book_file(args.file, sealer))
        return 0

    if action == "verify-record":
        envelope = json.loads(Path(args.file).read_text(encoding="utf-8"))
        schema = None if args.expected_schema == "auto" else args.expected_schema
        record = verify_sealed_record(sealer, envelope, expected_schema=schema)
        _print_json({"valid": True, "schema": record.get("schema"), "record": record})
        return 0

    if action == "status":
        _print_json(_desk(args).status())
        return 0

    raise CustodyError(f"unknown custody action {action!r}")  # pragma: no cover


def add_custody_parser(subparsers: argparse._SubParsersAction) -> None:
    p = subparsers.add_parser("custody", help="distributable custody handover reconciliation")
    p.set_defaults(func=cmd_custody)
    c = p.add_subparsers(dest="custody_action", required=True)

    sp = c.add_parser("register-case")
    sp.add_argument("--case-id", required=True)
    sp.add_argument("--case-name", required=True)

    sp = c.add_parser("register-reviewers")
    sp.add_argument("--file", required=True, help="CSV with assignment/role/tenure/locker/case columns")

    sp = c.add_parser("new-ticket")
    sp.add_argument("--ticket-uid", required=True)
    sp.add_argument("--document-no", required=True)
    sp.add_argument("--case-id", required=True)
    sp.add_argument("--date", required=True, help="business date YYYY-MM-DD")
    sp.add_argument("--signed-at", required=True)
    sp.add_argument("--signer-id", required=True)
    sp.add_argument("--signer-name")
    sp.add_argument("--signer-role", default="reviewer")
    sp.add_argument("--locker-id", required=True)
    sp.add_argument("--room-number")
    sp.add_argument("--platform-sequence", type=int)
    sp.add_argument("--item-count", type=int, default=1)
    sp.add_argument("--client-id")
    sp.add_argument("--out", required=True)

    sp = c.add_parser("ingest-tickets")
    sp.add_argument("--file", required=True, help="signed ticket JSON or JSONL envelopes")
    sp.add_argument("--source-band")
    sp.add_argument("--partial", action="store_true", help="collect rejections instead of stopping")

    sp = c.add_parser("seal-book")
    sp.add_argument("--case-id", required=True)
    sp.add_argument("--date", required=True)
    sp.add_argument("--case-name")
    sp.add_argument("--reason", default="operator_seal")

    sp = c.add_parser("new-correction")
    sp.add_argument("--correction-id", required=True)
    sp.add_argument("--ticket-uid", required=True)
    sp.add_argument("--document-no", required=True)
    sp.add_argument("--from-case", required=True)
    sp.add_argument("--to-case", required=True)
    sp.add_argument("--reason", required=True)
    sp.add_argument("--signed-by", required=True)
    sp.add_argument("--issued-at", required=True)
    sp.add_argument("--effective-date")
    sp.add_argument("--out", required=True)

    sp = c.add_parser("apply-correction")
    sp.add_argument("--file", required=True, help="signed correction JSON or JSONL band")
    sp.add_argument("--source-band")

    sp = c.add_parser("new-grant")
    sp.add_argument("--grant-id", required=True)
    sp.add_argument("--external-id", required=True)
    sp.add_argument("--external-name", required=True)
    sp.add_argument("--case-id", action="append", required=True, help="authorized case; repeat up to two")
    sp.add_argument("--max-granularity", choices=("aggregate", "ticket", "evidence"), default="ticket")
    sp.add_argument("--allowed-date", action="append")
    sp.add_argument("--valid-from")
    sp.add_argument("--valid-to")
    sp.add_argument("--issued-at")
    sp.add_argument("--note")
    sp.add_argument("--out", required=True)

    sp = c.add_parser("register-grant")
    sp.add_argument("--file", required=True)

    sp = c.add_parser("new-clearance")
    sp.add_argument("--clearance-id", required=True)
    sp.add_argument("--supervisor-id", required=True)
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--case-id", action="append", required=True)
    sp.add_argument("--date", required=True)
    sp.add_argument("--issued-at", required=True)
    sp.add_argument("--scope", default="source_trace")
    sp.add_argument("--out", required=True)

    sp = c.add_parser("register-clearance")
    sp.add_argument("--file", required=True)

    sp = c.add_parser("answer-request")
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--grant-id", required=True)
    sp.add_argument("--external-id", required=True)
    sp.add_argument("--case-id", action="append", required=True)
    sp.add_argument("--date", required=True)
    sp.add_argument("--granularity", choices=("aggregate", "ticket", "evidence"), default="ticket")
    sp.add_argument("--delivery-version", required=True)
    sp.add_argument("--book-version", action="append", help="pin CASE=VERSION for an old signed book")
    sp.add_argument("--submitted-at")
    sp.add_argument("--out", help="write the sealed statement envelope to this path")

    sp = c.add_parser("resend-statement")
    sp.add_argument("--request-id", required=True)

    sp = c.add_parser("trace")
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--clearance-file", required=True)

    sp = c.add_parser("export-request")
    sp.add_argument("--request-id", required=True)
    sp.add_argument("--to", required=True)

    sp = c.add_parser("verify-book")
    sp.add_argument("--file", required=True)

    sp = c.add_parser("verify-record")
    sp.add_argument("--file", required=True)
    sp.add_argument("--expected-schema", default="auto")

    c.add_parser("status")
