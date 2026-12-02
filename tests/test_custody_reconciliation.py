from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from duty_tape.custody import (
    CLEARANCE_SCHEMA,
    STATEMENT_SCHEMA,
    CustodyAuthorizationError,
    CustodyConflictError,
    CustodyDesk,
    CustodyVerificationError,
    build_access_grant,
    build_correction,
    build_reconciliation_request,
    build_supervisor_clearance,
    build_ticket,
    offline_old_account,
    reconcile_book_file,
    verify_sealed_record,
)
from duty_tape.protocol import artifact_records, build_artifact, seal_artifact
from duty_tape.query import QueryEndpoint, QueryError
from duty_tape.receiver import RecoveryTerminal
from duty_tape.sealer import TestSealer


DAY1 = "2026-12-01"
DAY2 = "2026-12-02"
DAY1_0830 = "2026-12-01T08:30:00+00:00"
DAY1_1000 = "2026-12-01T10:00:00+00:00"
DAY1_1001 = "2026-12-01T10:01:00+00:00"

LOCKERS_DAY1_CSV = """locker_id,locker_number
L-A,甲柜-101
L-B,乙柜-102
"""

LOCKERS_AFTER_MOVE_CSV = """locker_id,locker_number
L-A,甲柜-新房-205
L-B,乙柜-拆并-B-309
L-C,丙柜-并库-410
"""


class CustodyTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tempdir = tempfile.TemporaryDirectory()
        self.temp = Path(self._tempdir.name)
        self.root = self.temp / "terminal"
        self.sealer = TestSealer()
        self.clock_value = "2026-12-01T07:00:00+00:00"
        self.terminal = RecoveryTerminal(
            self.root,
            sealer=self.sealer,
            clock=lambda: self.clock_value,
        )
        self.desk = CustodyDesk(self.terminal)
        self.old_lockers = self.mount_lockers(
            LOCKERS_DAY1_CSV,
            generation=1,
            batch="B-CUST-DAY1",
            issued_at="2026-12-01T07:00:00+00:00",
        )
        self.desk.register_case("RED", "寄存红卷")
        self.desk.register_case("GREEN", "寄存绿卷")
        self.register_mo_assignment(case_ids=("RED", "GREEN"), assignment_id="ROLE-MO-RED-GREEN")

    def tearDown(self) -> None:
        self._tempdir.cleanup()

    def reopen_desk(self) -> CustodyDesk:
        terminal = RecoveryTerminal(
            self.root,
            sealer=self.sealer,
            clock=lambda: self.clock_value,
        )
        return CustodyDesk(terminal)

    def mount_lockers(
        self,
        body: str,
        *,
        generation: int,
        batch: str,
        issued_at: str,
    ):
        lockers = build_artifact(
            batch=batch,
            kind="lockers",
            generation=generation,
            body=body,
            issued_at=issued_at,
        )
        seal_artifact(lockers, self.sealer)
        blob = "".join(
            json.dumps(record, sort_keys=True) + "\n"
            for record in artifact_records(lockers)
        ).encode("utf-8")
        result = self.terminal.feed_bytes(blob)
        self.assertFalse(result["rejected"], result["rejected"])
        return lockers

    def register_mo_assignment(
        self,
        *,
        case_ids: tuple[str, ...] | list[str],
        assignment_id: str = "ROLE-MO",
        locker_id: str = "L-A",
        valid_from: str = "2026-12-01T00:00:00+00:00",
        valid_to: str = "2026-12-31T23:59:59+00:00",
    ) -> dict:
        return self.desk.register_reviewer_assignment(
            {
                "assignment_id": assignment_id,
                "person_id": "M-MO",
                "name": "莫持",
                "role": "reviewer",
                "locker_id": locker_id,
                "locker_ids": [locker_id],
                "case_ids": list(case_ids),
                "valid_from": valid_from,
                "valid_to": valid_to,
            }
        )

    def mo_ticket(
        self,
        uid: str,
        document_no: str,
        sequence: int,
        case_id: str,
        *,
        business_date: str = DAY1,
        signed_at: str = DAY1_0830,
        item_count: int = 1,
        room_number: str | None = "甲柜-101",
        sealer: TestSealer | None = None,
    ) -> dict:
        return build_ticket(
            sealer=sealer or self.sealer,
            ticket_uid=uid,
            document_no=document_no,
            case_id=case_id,
            business_date=business_date,
            signed_at=signed_at,
            signer_person_id="M-MO",
            signer_name="莫持",
            locker_id="L-A",
            room_number=room_number,
            platform_sequence=sequence,
            item_count=item_count,
        )

    def register_red_grant(
        self,
        *,
        grant_id: str = "GRANT-RED-D1",
        external_id: str = "EXT-RED",
        max_granularity: str = "ticket",
        allowed_dates=None,
    ) -> dict:
        grant = build_access_grant(
            self.sealer,
            grant_id=grant_id,
            external_id=external_id,
            external_name="红卷外馆",
            case_ids=["RED"],
            max_granularity=max_granularity,
            allowed_dates=allowed_dates,
            issued_at="2026-12-01T07:30:00+00:00",
        )
        return self.desk.register_access_grant(grant)

    def register_green_grant(self, *, grant_id: str = "GRANT-GREEN-D1", external_id: str = "EXT-GREEN") -> dict:
        grant = build_access_grant(
            self.sealer,
            grant_id=grant_id,
            external_id=external_id,
            external_name="绿卷外馆",
            case_ids=["GREEN"],
            max_granularity="ticket",
            issued_at="2026-12-01T07:30:00+00:00",
        )
        return self.desk.register_access_grant(grant)

    def answer(
        self,
        request_id: str,
        *,
        grant_id: str = "GRANT-RED-D1",
        external_id: str = "EXT-RED",
        cases=("RED",),
        date: str = DAY1,
        granularity: str = "ticket",
        delivery_version: str = "HANDOVER-DAY1-v1",
        book_versions=None,
        desk: CustodyDesk | None = None,
    ) -> dict:
        request = build_reconciliation_request(
            request_id=request_id,
            grant_id=grant_id,
            external_id=external_id,
            case_ids=list(cases),
            date=date,
            granularity=granularity,
            delivery_version=delivery_version,
            book_versions=book_versions,
        )
        return (desk or self.desk).answer_request(request)

    def build_red_green_world(self, *, correct: bool = True) -> SimpleNamespace:
        red_tickets = [
            self.mo_ticket("T-RED-01", "RED-RECV-01", 1, "RED"),
            self.mo_ticket("T-RED-02", "RED-RECV-02", 2, "RED", item_count=1),
            self.mo_ticket("T-RED-03", "RED-RECV-03", 3, "RED"),
        ]
        green_tickets = [self.mo_ticket("T-GREEN-01", "GREEN-RECV-01", 4, "GREEN")]
        for ticket in red_tickets + green_tickets:
            admitted = self.desk.ingest_ticket(ticket, source_band="BAND-FIRST-SHIFT")
            self.assertEqual(admitted["status"], "admitted")

        red_v1 = self.desk.seal_case_book("RED", DAY1, reason="first-shift")
        green_v1 = self.desk.seal_case_book("GREEN", DAY1, reason="first-shift")
        self.register_red_grant()
        self.register_green_grant()

        initial_red = self.answer("REQ-RED-FIRST", delivery_version="HANDOVER-DAY1-v1")
        correction = None
        correction_result = None
        if correct:
            correction = build_correction(
                self.sealer,
                correction_id="CORR-RED-03-TO-GREEN",
                ticket_uid="T-RED-03",
                document_no="RED-RECV-03",
                from_case_id="RED",
                to_case_id="GREEN",
                reason="莫持记错案号；经真实签字更正，该票实归绿卷",
                signed_by="SUPERVISOR-ZHOU",
                issued_at=DAY1_1000,
            )
            correction_result = self.desk.apply_correction(correction, source_band="BAND-CORRECTION")
            self.assertEqual(correction_result["status"], "applied")

        return SimpleNamespace(
            red_tickets=red_tickets,
            green_tickets=green_tickets,
            red_v1=red_v1,
            green_v1=green_v1,
            initial_red=initial_red,
            correction=correction,
            correction_result=correction_result,
        )


class FirstShiftReconciliationTests(CustodyTestCase):
    def test_red_only_first_day_access_sees_exactly_three_actual_tickets(self):
        world = self.build_red_green_world(correct=False)

        answer = world.initial_red
        self.assertFalse(answer["replayed"])
        result = answer["result"]
        self.assertEqual(result["combined_totals"], {"ticket_count": 3, "item_count": 3})
        red = result["cases"][0]
        self.assertEqual(red["case_id"], "RED")
        self.assertEqual(red["totals"], {"ticket_count": 3, "item_count": 3})
        self.assertEqual([t["ticket_uid"] for t in red["tickets"]], ["T-RED-01", "T-RED-02", "T-RED-03"])
        self.assertEqual([t["platform_sequence"] for t in red["tickets"]], [1, 2, 3])
        self.assertEqual([t["item_count"] for t in red["tickets"]], [1, 1, 1])
        self.assertTrue(all(t["signer_person_id"] == "M-MO" for t in red["tickets"]))
        self.assertTrue(all(t["locker_id"] == "L-A" for t in red["tickets"]))
        self.assertTrue(all(t["room_number_at_signing"] == "甲柜-101" for t in red["tickets"]))
        self.assertTrue(
            all(t["mounted_locker_digest"] == self.old_lockers["digest"] for t in red["tickets"])
        )

        # The signed statement itself is independently verifiable.
        statement = verify_sealed_record(
            self.sealer, answer["statement"], expected_schema=STATEMENT_SCHEMA
        )
        self.assertEqual(statement["statement_id"], "STMT-REQ-RED-FIRST")

        # Supervisor can map the aggregate total to every withdrawal-side source.
        clearance = build_supervisor_clearance(
            self.sealer,
            clearance_id="CLEAR-RED-FIRST",
            supervisor_id="SUPERVISOR-ZHOU",
            request_id="REQ-RED-FIRST",
            case_ids=["RED"],
            date=DAY1,
            issued_at=DAY1_1000,
        )
        self.desk.register_supervisor_clearance(clearance)
        trace = self.desk.supervisor_trace(clearance, "REQ-RED-FIRST")["trace"]
        self.assertEqual(trace["total_ticket_count"], 3)
        self.assertEqual(trace["total_item_count"], 3)
        sources = trace["cases"][0]["sources"]
        self.assertEqual({s["ticket_uid"] for s in sources}, {"T-RED-01", "T-RED-02", "T-RED-03"})
        self.assertTrue(all(s["ticket_receipt_valid"] for s in sources))
        self.assertEqual(
            sum(s["item_count"] for s in sources), trace["cases"][0]["total"]["item_count"]
        )

        # A read-only customer copy can be reconciled offline from its sealed book.
        export = self.desk.export_request_copy("REQ-RED-FIRST", self.temp / "client-copies")
        book_path = Path(export["exports"][0]["book_path"])
        offline = reconcile_book_file(book_path, self.sealer)
        self.assertTrue(offline["valid"])
        self.assertEqual(offline["totals"], {"ticket_count": 3, "item_count": 3})
        mode = os.stat(book_path).st_mode
        self.assertEqual(stat.S_IMODE(mode) & 0o222, 0)

        # The old duty/locker query surface still works from the same mounted table.
        endpoint = QueryEndpoint(self.root, terminal=self.terminal)
        self.assertEqual(endpoint.locker_number("L-A")["locker_number"], "甲柜-101")


class CrossCaseCorrectionTests(CustodyTestCase):
    def test_signed_cross_case_correction_reissues_both_books_and_red_becomes_two(self):
        world = self.build_red_green_world(correct=True)

        red_after = self.answer(
            "REQ-RED-AFTER-CORRECTION",
            delivery_version="HANDOVER-DAY1-v2",
        )
        red_case = red_after["result"]["cases"][0]
        self.assertEqual(red_case["book_version"], 2)
        self.assertEqual(red_case["totals"], {"ticket_count": 2, "item_count": 2})
        self.assertEqual(
            [t["ticket_uid"] for t in red_case["tickets"]],
            ["T-RED-01", "T-RED-02"],
        )
        self.assertNotIn("T-RED-03", [t["ticket_uid"] for t in red_case["tickets"]])
        self.assertEqual(len(red_case["revision_changes"]), 1)
        self.assertEqual(red_case["revision_changes"][0]["to_case_id"], "GREEN")

        green_after = self.answer(
            "REQ-GREEN-AFTER-CORRECTION",
            grant_id="GRANT-GREEN-D1",
            external_id="EXT-GREEN",
            cases=("GREEN",),
            delivery_version="HANDOVER-DAY1-GREEN-v2",
        )
        green_case = green_after["result"]["cases"][0]
        self.assertEqual(green_case["book_version"], 2)
        self.assertEqual(green_case["totals"], {"ticket_count": 2, "item_count": 2})
        # Platform order preserves the original台上原序号: corrected seq 3 before
        # the native green ticket seq 4.
        self.assertEqual(
            [t["ticket_uid"] for t in green_case["tickets"]],
            ["T-RED-03", "T-GREEN-01"],
        )
        moved = green_case["tickets"][0]
        self.assertEqual(moved["allocation_status"], "corrected_in")
        self.assertEqual(moved["recorded_case_id"], "RED")
        self.assertEqual(moved["allocated_case_id"], "GREEN")
        self.assertEqual(moved["correction_id"], "CORR-RED-03-TO-GREEN")

        # Current allocation is unique: the same correction is not counted in
        # two current external case balances.
        allocation = self.desk.verify_current_allocation_once(DAY1)
        self.assertTrue(allocation["valid"], allocation["duplicate_or_missing"])
        self.assertEqual(
            {uid: cases for uid, cases in allocation["ticket_occurrences"].items()},
            {
                "T-RED-01": ["RED"],
                "T-RED-02": ["RED"],
                "T-RED-03": ["GREEN"],
                "T-GREEN-01": ["GREEN"],
            },
        )

        # Both old named books remain signed and recompute their old balances.
        old_red = self.desk.load_book(case_id="RED", date=DAY1, version=1)
        old_green = self.desk.load_book(case_id="GREEN", date=DAY1, version=1)
        self.assertEqual(self.desk.verify_book(old_red)["totals"], {"ticket_count": 3, "item_count": 3})
        self.assertEqual(self.desk.verify_book(old_green)["totals"], {"ticket_count": 1, "item_count": 1})
        self.assertEqual(old_red["record_digest"], world.red_v1["book"]["record_digest"])
        self.assertEqual(old_green["record_digest"], world.green_v1["book"]["record_digest"])

        index = self.desk.index()
        old_red_entry = index["books"]["BOOK-RED-2026-12-01-v001"]
        old_green_entry = index["books"]["BOOK-GREEN-2026-12-01-v001"]
        self.assertEqual(old_red_entry["status"], "voided_superseded")
        self.assertEqual(old_green_entry["status"], "voided_superseded")
        self.assertTrue((Path(old_red_entry["path"]).parent / "void.json").exists())
        self.assertTrue((Path(old_green_entry["path"]).parent / "void.json").exists())
        void_env = json.loads((Path(old_red_entry["path"]).parent / "void.json").read_text())
        verify_sealed_record(self.sealer, void_env, expected_schema="duty-tape.custody-book-void/v1")

        # Old red copy can still be requested explicitly and proves the old three.
        old_request = self.answer(
            "REQ-RED-OLD-V1-PIN",
            delivery_version="RED-OLD-COPY",
            book_versions={"RED": 1},
        )
        old_result_case = old_request["result"]["cases"][0]
        self.assertEqual(old_result_case["totals"], {"ticket_count": 3, "item_count": 3})
        self.assertEqual(old_result_case["account_mode"], "historical_pinned_signed_copy")
        self.assertEqual(old_result_case["book_index_status"], "voided_superseded")

        # The signed correction is append-only and idempotent; refeeding it does
        # not create v3 books or record the correction twice.
        again = self.desk.apply_correction(world.correction)
        self.assertEqual(again["status"], "already_applied")
        self.assertEqual(len(self.desk.correction_envelopes()), 1)
        applied_events = self.terminal.history({"custody_correction_applied"})
        self.assertEqual(len(applied_events), 1)
        self.assertEqual(
            self.desk.index()["current"]["RED::2026-12-01"],
            "BOOK-RED-2026-12-01-v002",
        )
        self.assertEqual(
            self.desk.index()["current"]["GREEN::2026-12-01"],
            "BOOK-GREEN-2026-12-01-v002",
        )

        # The two customers receive separate replacement read-only books.
        red_copy = self.desk.export_request_copy("REQ-RED-AFTER-CORRECTION", self.temp / "red-new")
        green_copy = self.desk.export_request_copy("REQ-GREEN-AFTER-CORRECTION", self.temp / "green-new")
        red_book = reconcile_book_file(Path(red_copy["exports"][0]["book_path"]), self.sealer)
        green_book = reconcile_book_file(Path(green_copy["exports"][0]["book_path"]), self.sealer)
        self.assertEqual(red_book["totals"]["ticket_count"], 2)
        self.assertEqual(green_book["totals"]["ticket_count"], 2)
        self.assertIn("T-RED-03", green_book["ticket_uids"])
        self.assertNotIn("T-RED-03", red_book["ticket_uids"])

    def test_one_external_grant_can_ask_two_authorized_cases_without_double_counting(self):
        self.build_red_green_world(correct=True)
        both_grant = build_access_grant(
            self.sealer,
            grant_id="GRANT-BOTH",
            external_id="EXT-BOTH",
            external_name="持红/绿两案准入的外馆",
            case_ids=["RED", "GREEN"],
            max_granularity="ticket",
            issued_at="2026-12-01T07:30:00+00:00",
        )
        self.desk.register_access_grant(both_grant)
        request = build_reconciliation_request(
            request_id="REQ-BOTH-CASES",
            grant_id="GRANT-BOTH",
            external_id="EXT-BOTH",
            case_ids=["RED", "GREEN"],
            date=DAY1,
            granularity="ticket",
            delivery_version="BOTH-DAY1-v2",
        )
        answer = self.desk.answer_request(request)
        result = answer["result"]
        self.assertEqual([c["case_id"] for c in result["cases"]], ["RED", "GREEN"])
        self.assertEqual(result["combined_totals"], {"ticket_count": 4, "item_count": 4})
        source_uids = [
            ticket["ticket_uid"]
            for case_result in result["cases"]
            for ticket in case_result["tickets"]
        ]
        self.assertEqual(
            set(source_uids),
            {"T-RED-01", "T-RED-02", "T-RED-03", "T-GREEN-01"},
        )
        self.assertEqual(len(source_uids), 4)
        self.assertTrue(result["allocation_in_response"]["valid"])

        clearance = build_supervisor_clearance(
            self.sealer,
            clearance_id="CLEAR-BOTH",
            supervisor_id="SUPERVISOR-ZHOU",
            request_id="REQ-BOTH-CASES",
            case_ids=["RED", "GREEN"],
            date=DAY1,
            issued_at=DAY1_1000,
        )
        self.desk.register_supervisor_clearance(clearance)
        trace = self.desk.supervisor_trace(clearance, "REQ-BOTH-CASES")["trace"]
        self.assertEqual(trace["total_ticket_count"], 4)
        self.assertEqual(trace["total_item_count"], 4)

        exported = self.desk.export_request_copy("REQ-BOTH-CASES", self.temp / "both-copies")
        self.assertEqual(len(exported["exports"]), 2)

    def test_correction_id_reuse_with_different_content_is_conflict(self):
        world = self.build_red_green_world(correct=False)
        first = build_correction(
            self.sealer,
            correction_id="CORR-DUP-ID",
            ticket_uid="T-RED-03",
            document_no="RED-RECV-03",
            from_case_id="RED",
            to_case_id="GREEN",
            reason="first",
            signed_by="SUP",
            issued_at=DAY1_1000,
        )
        self.desk.apply_correction(first)
        forged_same_id = build_correction(
            self.sealer,
            correction_id="CORR-DUP-ID",
            ticket_uid="T-RED-01",
            document_no="RED-RECV-01",
            from_case_id="RED",
            to_case_id="GREEN",
            reason="different payload same id",
            signed_by="SUP",
            issued_at=DAY1_1001,
        )
        with self.assertRaises(CustodyConflictError):
            self.desk.apply_correction(forged_same_id)


class DateIsolationTests(CustodyTestCase):
    def test_request_for_second_day_cannot_leak_first_day_count(self):
        world = self.build_red_green_world(correct=False)
        self.assertEqual(world.initial_red["result"]["combined_totals"]["item_count"], 3)

        day2 = self.answer(
            "REQ-RED-DAY2",
            date=DAY2,
            delivery_version="HANDOVER-DAY2-EMPTY",
        )
        case = day2["result"]["cases"][0]
        self.assertFalse(case["book_available"])
        self.assertEqual(case["account_mode"], "no_sealed_book_for_date")
        self.assertEqual(case["totals"], {"ticket_count": 0, "item_count": 0})
        self.assertEqual(case["tickets"], [])
        serialized = json.dumps(day2["result"], ensure_ascii=False)
        for uid in ("T-RED-01", "T-RED-02", "T-RED-03"):
            self.assertNotIn(uid, serialized)
        self.assertNotIn("RED-RECV-01", serialized)

        # Pinning a day-1 version while asking day 2 must not silently select an
        # old-day book through a current/version fallback.
        with self.assertRaises(Exception):
            self.answer(
                "REQ-RED-DAY2-PIN-WRONG",
                date=DAY2,
                delivery_version="wrong-date-pin",
                book_versions={"RED": 1},
            )


class DuplicateDocumentNumberTests(CustodyTestCase):
    def test_same_document_number_in_two_authorized_customers_is_not_merged(self):
        self.desk.register_case("CUST-A", "甲客户寄存案")
        self.desk.register_case("CUST-B", "乙客户寄存案")
        self.register_mo_assignment(
            case_ids=("CUST-A", "CUST-B"),
            assignment_id="ROLE-MO-DUP-CUSTOMERS",
        )
        ticket_a = self.mo_ticket(
            "T-DUP-A", "DUP-DOC-001", 1, "CUST-A",
            room_number="甲柜-101",
        )
        ticket_b = self.mo_ticket(
            "T-DUP-B", "DUP-DOC-001", 1, "CUST-B",
            room_number="甲柜-101",
        )
        self.desk.ingest_ticket(ticket_a)
        self.desk.ingest_ticket(ticket_b)
        book_a = self.desk.seal_case_book("CUST-A", DAY1)
        book_b = self.desk.seal_case_book("CUST-B", DAY1)

        grant_a = build_access_grant(
            self.sealer,
            grant_id="GRANT-CUST-A",
            external_id="EXT-CUST-A",
            external_name="已授权客户甲",
            case_ids=["CUST-A"],
            max_granularity="ticket",
            issued_at="2026-12-01T07:30:00+00:00",
        )
        grant_b = build_access_grant(
            self.sealer,
            grant_id="GRANT-CUST-B",
            external_id="EXT-CUST-B",
            external_name="已授权客户乙",
            case_ids=["CUST-B"],
            max_granularity="ticket",
            issued_at="2026-12-01T07:30:00+00:00",
        )
        self.desk.register_access_grant(grant_a)
        self.desk.register_access_grant(grant_b)

        answer_a = self.answer(
            "REQ-DUP-CUST-A",
            grant_id="GRANT-CUST-A",
            external_id="EXT-CUST-A",
            cases=("CUST-A",),
            delivery_version="RETENTION-A-v1",
        )
        answer_b = self.answer(
            "REQ-DUP-CUST-B",
            grant_id="GRANT-CUST-B",
            external_id="EXT-CUST-B",
            cases=("CUST-B",),
            delivery_version="RETENTION-B-v1",
        )
        tickets_a = answer_a["result"]["cases"][0]["tickets"]
        tickets_b = answer_b["result"]["cases"][0]["tickets"]
        self.assertEqual([t["ticket_uid"] for t in tickets_a], ["T-DUP-A"])
        self.assertEqual([t["ticket_uid"] for t in tickets_b], ["T-DUP-B"])
        self.assertEqual(tickets_a[0]["document_no"], tickets_b[0]["document_no"], "DUP-DOC-001")
        self.assertNotEqual(answer_a["statement_digest"], answer_b["statement_digest"])
        self.assertNotIn("T-DUP-B", json.dumps(answer_a["result"]))
        self.assertNotIn("T-DUP-A", json.dumps(answer_b["result"]))

        copy_a = self.desk.export_request_copy("REQ-DUP-CUST-A", self.temp / "dup-copies")
        copy_b = self.desk.export_request_copy("REQ-DUP-CUST-B", self.temp / "dup-copies")
        offline_a = reconcile_book_file(Path(copy_a["exports"][0]["book_path"]), self.sealer)
        offline_b = reconcile_book_file(Path(copy_b["exports"][0]["book_path"]), self.sealer)
        self.assertEqual(offline_a["ticket_uids"], ["T-DUP-A"])
        self.assertEqual(offline_b["ticket_uids"], ["T-DUP-B"])
        self.assertNotEqual(book_a["book"]["record_digest"], book_b["book"]["record_digest"])

        # The original signed tickets and later statements remain distinct stored
        # receipts; a shared document number is only a scope-qualified display key.
        self.assertEqual(len(self.desk.ticket_wrappers()), 2)


class InterruptionAndOfflineTests(CustodyTestCase):
    def test_retry_after_link_interruption_returns_same_committed_receipt(self):
        self.build_red_green_world(correct=False)
        request = build_reconciliation_request(
            request_id="REQ-OUTAGE-RETRY",
            grant_id="GRANT-RED-D1",
            external_id="EXT-RED",
            case_ids=["RED"],
            date=DAY1,
            granularity="ticket",
            delivery_version="HANDOVER-DAY1-v1",
        )

        first = self.desk.answer_request(request)
        first_digest = first["statement_digest"]
        # The server has committed the statement, but the response is lost when
        # the联络中断. The client reconnects and re-queries the same request id.
        reopened_desk = self.reopen_desk()
        retry = reopened_desk.answer_request(request)
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["statement_digest"], first_digest)
        self.assertEqual(retry["statement"]["record"]["statement_id"], "STMT-REQ-OUTAGE-RETRY")

        resend = self.desk.resend_statement("REQ-OUTAGE-RETRY")
        self.assertEqual(resend["statement_digest"], first_digest)

        issued = [
            e
            for e in self.terminal.history({"custody_statement_issued"})
            if e.get("request_id") == "REQ-OUTAGE-RETRY"
        ]
        self.assertEqual(len(issued), 1)
        chain = self.terminal.verify_history()
        self.assertTrue(chain["valid"])

    def test_disconnected_old_copy_proves_old_amount_only_with_pending_correction(self):
        world = self.build_red_green_world(correct=True)
        export = self.desk.export_book_copy(
            "RED",
            DAY1,
            self.temp / "offline-red",
            version=1,
            external_id="EXT-RED",
            request_id="REQ-RED-FIRST",
        )
        old_book = Path(export["book_path"])
        old_dir = old_book.parent
        self.assertTrue((old_dir / "void.json").exists())
        self.assertTrue((old_dir / "corrections" / "CORR-RED-03-TO-GREEN.json").exists())
        copy_manifest = json.loads((old_dir / "copy-manifest.json").read_text(encoding="utf-8"))
        self.assertIn("void.json", copy_manifest["files"])
        self.assertIn("corrections/CORR-RED-03-TO-GREEN.json", copy_manifest["files"])
        reconciled = reconcile_book_file(old_book, self.sealer)
        self.assertEqual(reconciled["totals"], {"ticket_count": 3, "item_count": 3})

        old_account = offline_old_account(
            old_book,
            pending_correction_ids=["CORR-RED-03-TO-GREEN"],
            sealer=self.sealer,
        )
        self.assertEqual(old_account["old_totals"], {"ticket_count": 3, "item_count": 3})
        self.assertTrue(old_account["can_prove_issuance_amount"])
        self.assertFalse(old_account["can_sign_current_no_change"])
        self.assertEqual(old_account["mode"], "old_signed_account_only")
        self.assertIn("not the current balance", old_account["warning"])

        waiting = offline_old_account(
            old_book,
            pending_correction_ids=["CORR-RED-03-TO-GREEN"],
            wait_for_correction=True,
            sealer=self.sealer,
        )
        self.assertEqual(waiting["mode"], "waiting_for_correction_book")
        self.assertFalse(waiting["can_sign_current_no_change"])

        # After the replacement is actually received, the new sealed copy proves
        # the corrected current amount; this is not derivable from the old file.
        new_export = self.desk.export_book_copy(
            "RED",
            DAY1,
            self.temp / "offline-red-new",
            version=2,
            external_id="EXT-RED",
        )
        new_reconciled = reconcile_book_file(Path(new_export["book_path"]), self.sealer)
        self.assertEqual(new_reconciled["totals"], {"ticket_count": 2, "item_count": 2})


class RoomRenumberTests(CustodyTestCase):
    def test_historical_ticket_uses_locker_catalog_mounted_at_signing(self):
        # Relocation/merge happens after the first shift. The current terminal now
        # mounts the new locker table and QueryEndpoint returns the new number.
        self.clock_value = "2026-12-02T08:00:00+00:00"
        new_lockers = self.mount_lockers(
            LOCKERS_AFTER_MOVE_CSV,
            generation=2,
            batch="B-CUST-AFTER-MOVE",
            issued_at="2026-12-02T08:00:00+00:00",
        )
        status = self.terminal.status()
        self.assertEqual(status["active"]["lockers"]["digest"], new_lockers["digest"])
        endpoint = QueryEndpoint(self.root, terminal=self.terminal)
        self.assertEqual(endpoint.locker_number("L-A")["locker_number"], "甲柜-新房-205")

        # A day-one ticket is admitted late after the move. Its written old room
        # label must be checked against the catalog mounted at its signing time,
        # not against today's renumbered mapping.
        old_ticket = self.mo_ticket(
            "T-OLD-ROOM",
            "OLD-ROOM-01",
            9,
            "RED",
            signed_at=DAY1_0830,
            room_number="甲柜-101",
        )
        admitted = self.desk.ingest_ticket(old_ticket)
        locker_proof = admitted["admission"]["locker"]
        self.assertEqual(locker_proof["room_number_at_signing"], "甲柜-101")
        self.assertEqual(locker_proof["mounted_locker_digest"], self.old_lockers["digest"])
        self.assertNotEqual(locker_proof["mounted_locker_digest"], new_lockers["digest"])

        # A new day-two ticket uses the currently mounted-after-move mapping.
        new_ticket = self.mo_ticket(
            "T-NEW-ROOM",
            "NEW-ROOM-01",
            10,
            "RED",
            business_date=DAY2,
            signed_at="2026-12-02T09:00:00+00:00",
            room_number="甲柜-新房-205",
        )
        admitted_new = self.desk.ingest_ticket(new_ticket)
        self.assertEqual(
            admitted_new["admission"]["locker"]["mounted_locker_digest"],
            new_lockers["digest"],
        )

        # Looking up the old room label through the current locker-id query is
        # not a valid object lookup; the historical resolver is what preserves
        # the signing-time object proof.
        with self.assertRaises(QueryError):
            endpoint.locker_number("甲柜-101")
        current_numbers = [row.get("locker_number") for row in endpoint._table("lockers")["rows"]]
        self.assertNotIn("甲柜-101", current_numbers)


class AuthorizationAndTamperingTests(CustodyTestCase):
    def test_aggregate_grant_cannot_request_ticket_level_details(self):
        self.build_red_green_world(correct=False)
        aggregate_grant = build_access_grant(
            self.sealer,
            grant_id="GRANT-RED-AGG",
            external_id="EXT-RED-AGG",
            external_name="红卷总额馆",
            case_ids=["RED"],
            max_granularity="aggregate",
            issued_at="2026-12-01T07:30:00+00:00",
        )
        self.desk.register_access_grant(aggregate_grant)
        request = build_reconciliation_request(
            request_id="REQ-AGG-TOO-DETAILED",
            grant_id="GRANT-RED-AGG",
            external_id="EXT-RED-AGG",
            case_ids=["RED"],
            date=DAY1,
            granularity="ticket",
            delivery_version="v1",
        )
        with self.assertRaises(CustodyAuthorizationError):
            self.desk.answer_request(request)

        aggregate_request = build_reconciliation_request(
            request_id="REQ-AGG-OK",
            grant_id="GRANT-RED-AGG",
            external_id="EXT-RED-AGG",
            case_ids=["RED"],
            date=DAY1,
            granularity="aggregate",
            delivery_version="v1",
        )
        answer = self.desk.answer_request(aggregate_request)
        aggregate_case = answer["result"]["cases"][0]
        self.assertEqual(aggregate_case["totals"], {"ticket_count": 3, "item_count": 3})
        self.assertEqual(aggregate_case["correction_count"], 0)
        for hidden_key in ("tickets", "revision_changes", "locker_sources", "correction_ids"):
            self.assertNotIn(hidden_key, aggregate_case)

        aggregate_copy = self.desk.export_request_copy("REQ-AGG-OK", self.temp / "aggregate-copy")
        self.assertFalse(aggregate_copy["book_copies_distributed"])
        self.assertEqual(aggregate_copy["exports"], [])
        copied_statement = Path(aggregate_copy["statement_path"])
        self.assertTrue(copied_statement.exists())
        self.assertNotIn("T-RED-01", copied_statement.read_text(encoding="utf-8"))

    def test_cannot_query_case_outside_grant(self):
        self.build_red_green_world(correct=False)
        request = build_reconciliation_request(
            request_id="REQ-CROSS-SCOPE",
            grant_id="GRANT-RED-D1",
            external_id="EXT-RED",
            case_ids=["GREEN"],
            date=DAY1,
            granularity="ticket",
            delivery_version="v1",
        )
        with self.assertRaises(CustodyAuthorizationError):
            self.desk.answer_request(request)

    def test_forged_ticket_and_tampered_book_are_rejected(self):
        forged_sealer = TestSealer(b"another-custody-key")
        forged = self.mo_ticket(
            "T-FORGED",
            "FORGED-01",
            100,
            "RED",
            sealer=forged_sealer,
        )
        with self.assertRaises(CustodyVerificationError):
            self.desk.ingest_ticket(forged)

        world = self.build_red_green_world(correct=False)
        book_path = Path(world.red_v1["path"])
        raw = json.loads(book_path.read_text(encoding="utf-8"))
        raw["record"]["totals"]["item_count"] = 999
        book_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(CustodyVerificationError):
            reconcile_book_file(book_path, self.sealer)

    def test_request_id_payload_conflict_is_detected(self):
        self.build_red_green_world(correct=False)
        request = build_reconciliation_request(
            request_id="REQ-CONFLICT",
            grant_id="GRANT-RED-D1",
            external_id="EXT-RED",
            case_ids=["RED"],
            date=DAY1,
            granularity="aggregate",
            delivery_version="v1",
        )
        self.desk.answer_request(request)
        different = dict(request)
        different["delivery_version"] = "different-version"
        with self.assertRaises(CustodyConflictError):
            self.desk.answer_request(different)


class CustodyCliSmokeTest(unittest.TestCase):
    def test_custody_cli_issue_ingest_request_trace_and_export(self):
        workspace = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            root = td_path / "state"
            tape = td_path / "lockers.jsonl"
            reviewers = td_path / "reviewers.csv"
            ticket_file = td_path / "ticket.json"
            grant_file = td_path / "grant.json"
            clearance_file = td_path / "clearance.json"
            statement_file = td_path / "statement.json"
            copy_dir = td_path / "copies"
            base = [sys.executable, "-m", "duty_tape", "--root", str(root)]

            def run(*args: str) -> dict:
                proc = subprocess.run(
                    base + list(args),
                    cwd=workspace,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                return json.loads(proc.stdout)

            lockers_csv = workspace / "examples" / "new" / "lockers.csv"
            run(
                "issue",
                "--batch",
                "B-CLI-CUSTODY",
                "--lockers",
                f"{lockers_csv}:2",
                "--out",
                str(tape),
                "--now",
                "2026-12-01T07:00:00+00:00",
            )
            fed = run("feed", "--tape", str(tape))
            self.assertEqual(len(fed["verified"]), 1)

            reviewers.write_text(
                "assignment_id,person_id,name,role,locker_id,case_ids,valid_from,valid_to\n"
                "ROLE-CLI-MO,p2,Chen An,reviewer,L2,RED,"
                "2026-12-01T00:00:00+00:00,2026-12-31T23:59:59+00:00\n",
                encoding="utf-8",
            )
            run("custody", "register-reviewers", "--file", str(reviewers))
            run("custody", "register-case", "--case-id", "RED", "--case-name", "红卷")

            run(
                "custody",
                "new-ticket",
                "--ticket-uid",
                "T-CLI-001",
                "--document-no",
                "CLI-DOC-001",
                "--case-id",
                "RED",
                "--date",
                DAY1,
                "--signed-at",
                DAY1_0830,
                "--signer-id",
                "p2",
                "--signer-name",
                "Chen An",
                "--locker-id",
                "L2",
                "--room-number",
                "B-207",
                "--platform-sequence",
                "1",
                "--item-count",
                "2",
                "--out",
                str(ticket_file),
            )
            ingested = run("custody", "ingest-tickets", "--file", str(ticket_file))
            self.assertEqual(ingested["accepted"], ["T-CLI-001"])

            sealed = run("custody", "seal-book", "--case-id", "RED", "--date", DAY1)
            self.assertEqual(sealed["totals"], {"ticket_count": 1, "item_count": 2})

            run(
                "custody",
                "new-grant",
                "--grant-id",
                "GRANT-CLI",
                "--external-id",
                "EXT-CLI",
                "--external-name",
                "CLI 外馆",
                "--case-id",
                "RED",
                "--max-granularity",
                "ticket",
                "--issued-at",
                "2026-12-01T07:30:00+00:00",
                "--out",
                str(grant_file),
            )
            run("custody", "register-grant", "--file", str(grant_file))

            answer = run(
                "custody",
                "answer-request",
                "--request-id",
                "REQ-CLI-001",
                "--grant-id",
                "GRANT-CLI",
                "--external-id",
                "EXT-CLI",
                "--case-id",
                "RED",
                "--date",
                DAY1,
                "--granularity",
                "ticket",
                "--delivery-version",
                "CLI-RET-v1",
                "--out",
                str(statement_file),
            )
            self.assertEqual(answer["result"]["combined_totals"], {"ticket_count": 1, "item_count": 2})
            self.assertTrue(statement_file.exists())

            run(
                "custody",
                "new-clearance",
                "--clearance-id",
                "CLEAR-CLI-001",
                "--supervisor-id",
                "SUP-CLI",
                "--request-id",
                "REQ-CLI-001",
                "--case-id",
                "RED",
                "--date",
                DAY1,
                "--issued-at",
                DAY1_1000,
                "--out",
                str(clearance_file),
            )
            trace = run(
                "custody",
                "trace",
                "--request-id",
                "REQ-CLI-001",
                "--clearance-file",
                str(clearance_file),
            )
            self.assertEqual(trace["trace"]["total_item_count"], 2)
            self.assertEqual(len(trace["trace"]["cases"][0]["sources"]), 1)

            exported = run(
                "custody",
                "export-request",
                "--request-id",
                "REQ-CLI-001",
                "--to",
                str(copy_dir),
            )
            book_path = Path(exported["exports"][0]["book_path"])
            verified = run("custody", "verify-book", "--file", str(book_path))
            self.assertTrue(verified["valid"])
            self.assertEqual(verified["totals"], {"ticket_count": 1, "item_count": 2})

            replay = run("custody", "resend-statement", "--request-id", "REQ-CLI-001")
            self.assertTrue(replay["replayed"])

            correction_file = td_path / "correction.json"
            run(
                "custody",
                "new-correction",
                "--correction-id",
                "CORR-CLI-001",
                "--ticket-uid",
                "T-CLI-001",
                "--document-no",
                "CLI-DOC-001",
                "--from-case",
                "RED",
                "--to-case",
                "GREEN",
                "--reason",
                "CLI 验证跨案更正",
                "--signed-by",
                "SUP-CLI",
                "--issued-at",
                DAY1_1000,
                "--out",
                str(correction_file),
            )
            verified_correction = run(
                "custody",
                "verify-record",
                "--file",
                str(correction_file),
                "--expected-schema",
                "duty-tape.custody-correction/v1",
            )
            self.assertTrue(verified_correction["valid"])
            applied = run("custody", "apply-correction", "--file", str(correction_file))
            self.assertEqual(applied[0]["status"], "applied")
            self.assertIn("BOOK-RED-2026-12-01-v002", applied[0]["new_books"])
            self.assertIn("BOOK-GREEN-2026-12-01-v001", applied[0]["new_books"])
            self.assertEqual(len(applied[0]["voids"]), 1)

            red_after = run(
                "custody",
                "answer-request",
                "--request-id",
                "REQ-CLI-RED-AFTER",
                "--grant-id",
                "GRANT-CLI",
                "--external-id",
                "EXT-CLI",
                "--case-id",
                "RED",
                "--date",
                DAY1,
                "--granularity",
                "aggregate",
                "--delivery-version",
                "CLI-v2",
            )
            self.assertEqual(red_after["result"]["combined_totals"], {"ticket_count": 0, "item_count": 0})
            red_aggregate_case = red_after["result"]["cases"][0]
            self.assertEqual(red_aggregate_case["correction_count"], 1)
            self.assertNotIn("tickets", red_aggregate_case)
            self.assertNotIn("revision_changes", red_aggregate_case)
            self.assertNotIn("T-CLI-001", json.dumps(red_after["result"], ensure_ascii=False))

            status = run("custody", "status")
            self.assertEqual(status["tickets"], 1)
            self.assertEqual(status["corrections"], 1)


if __name__ == "__main__":
    unittest.main()
