#!/usr/bin/env python3
"""Runnable acceptance demo for the distributable custody reconciliation.

It exercises, using only the standard library and the public test sealer:

1. one ordinary, non-cross-case compliant handover case;
2. the exact first-shift red/green counts from the task;
3. one signed correction spanning RED and GREEN, with separate book reissues;
4. a date change that must not expose the previous day's count;
5. two authorized customers sharing a document number without merging receipts;
6. a link interruption followed by replay of the committed statement;
7. offline recomputation from old signed copies and signing-time locker resolution
   after a room renumbering.

Run:  python3 custody_demo.py
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

from duty_tape.custody import (
    CustodyDesk,
    build_access_grant,
    build_correction,
    build_reconciliation_request,
    build_supervisor_clearance,
    build_ticket,
    offline_old_account,
    reconcile_book_file,
)
from duty_tape.protocol import artifact_records, build_artifact, seal_artifact
from duty_tape.sealer import TestSealer

SEALER = TestSealer()
DAY1 = "2026-12-01"
DAY2 = "2026-12-02"
NOW_DAY1 = "2026-12-01T07:00:00+00:00"
SIGN_DAY1 = "2026-12-01T08:30:00+00:00"
CORRECT_AT = "2026-12-01T10:00:00+00:00"
LOCKERS_DAY1 = """locker_id,locker_number
L-A,甲柜-101
L-B,乙柜-102
"""
LOCKERS_AFTER_MOVE = """locker_id,locker_number
L-A,甲柜-新房-205
L-B,乙柜-拆并-B-309
"""


def print_header(title: str) -> None:
    print("\n" + "=" * 82)
    print(title)
    print("=" * 82)


def print_json(label: str, value: object) -> None:
    print(f"\n-- {label} --")
    print(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True))


def mount_lockers(terminal, body: str, *, generation: int, batch: str, issued_at: str):
    lockers = build_artifact(
        batch=batch,
        kind="lockers",
        generation=generation,
        body=body,
        issued_at=issued_at,
    )
    seal_artifact(lockers, SEALER)
    blob = "".join(
        json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        for record in artifact_records(lockers)
    ).encode("utf-8")
    result = terminal.feed_bytes(blob)
    if result["rejected"]:
        raise RuntimeError(result["rejected"])
    return lockers


def ticket(
    desk: CustodyDesk,
    *,
    uid: str,
    document_no: str,
    sequence: int,
    case_id: str,
    item_count: int = 1,
    signed_at: str = SIGN_DAY1,
    business_date: str = DAY1,
    room_number: str = "甲柜-101",
    signer_id: str = "M-MO",
    signer_name: str = "莫持",
) -> dict:
    envelope = build_ticket(
        SEALER,
        ticket_uid=uid,
        document_no=document_no,
        case_id=case_id,
        business_date=business_date,
        signed_at=signed_at,
        signer_person_id=signer_id,
        signer_name=signer_name,
        locker_id="L-A",
        room_number=room_number,
        platform_sequence=sequence,
        item_count=item_count,
    )
    desk.ingest_ticket(envelope, source_band="custody-demo-band")
    return envelope


def grant(desk: CustodyDesk, *, grant_id: str, external_id: str, name: str, cases: list[str], granularity="ticket"):
    envelope = build_access_grant(
        SEALER,
        grant_id=grant_id,
        external_id=external_id,
        external_name=name,
        case_ids=cases,
        max_granularity=granularity,
        issued_at="2026-12-01T07:30:00+00:00",
    )
    return desk.register_access_grant(envelope)


def request(
    desk: CustodyDesk,
    *,
    request_id: str,
    grant_id: str,
    external_id: str,
    cases: list[str],
    date: str = DAY1,
    granularity: str = "ticket",
    delivery_version: str,
    book_versions: dict[str, int] | None = None,
) -> dict:
    req = build_reconciliation_request(
        request_id=request_id,
        grant_id=grant_id,
        external_id=external_id,
        case_ids=cases,
        date=date,
        granularity=granularity,
        delivery_version=delivery_version,
        book_versions=book_versions,
    )
    return desk.answer_request(req)


class InterruptedChannel:
    def __init__(self, desk: CustodyDesk):
        self.desk = desk
        self.attempts = 0
        self.last_digest: str | None = None

    def submit(self, req: dict) -> dict:
        self.attempts += 1
        answer = self.desk.answer_request(req)
        self.last_digest = answer["statement_digest"]
        if self.attempts == 1:
            raise ConnectionError("simulated network interruption after server commit")
        return answer


def main() -> None:
    demo_root = Path(tempfile.mkdtemp(prefix="duty-custody-demo-"))
    state_root = demo_root / "terminal"
    clock_state = {"now": NOW_DAY1}
    desk = CustodyDesk.open(state_root, sealer=SEALER, clock=lambda: clock_state["now"])
    terminal = desk.terminal
    old_lockers = mount_lockers(
        terminal,
        LOCKERS_DAY1,
        generation=1,
        batch="B-CUSTODY-DAY1",
        issued_at=NOW_DAY1,
    )
    print(f"demo state: {demo_root}")
    print("public test sealer key is for the exercise only; production must use a real signer/HSM.")

    # ------------------------------------------------- 1. Ordinary compliant case
    print_header("1. 一宗不跨案的合规常例：普通寄存卷")
    desk.register_case("ORD", "普通寄存卷")
    desk.register_reviewer_assignment(
        {
            "assignment_id": "ROLE-LIN-ORD",
            "person_id": "M-LIN",
            "name": "林阅卷",
            "role": "reviewer",
            "locker_id": "L-A",
            "case_ids": ["ORD"],
            "valid_from": "2026-12-01T00:00:00+00:00",
            "valid_to": "2026-12-31T23:59:59+00:00",
        }
    )
    ticket(
        desk,
        uid="T-ORD-01",
        document_no="ORD-001",
        sequence=1,
        case_id="ORD",
        item_count=2,
        signer_id="M-LIN",
        signer_name="林阅卷",
    )
    ticket(
        desk,
        uid="T-ORD-02",
        document_no="ORD-002",
        sequence=2,
        case_id="ORD",
        item_count=1,
        signer_id="M-LIN",
        signer_name="林阅卷",
    )
    ord_book = desk.seal_case_book("ORD", DAY1)
    grant(desk, grant_id="G-ORD", external_id="EXT-ORD", name="普通卷客户馆", cases=["ORD"])
    ord_answer = request(
        desk,
        request_id="REQ-ORD-CHECK",
        grant_id="G-ORD",
        external_id="EXT-ORD",
        cases=["ORD"],
        delivery_version="ORD-RET-v1",
    )
    ord_case = ord_answer["result"]["cases"][0]
    assert ord_case["totals"] == {"ticket_count": 2, "item_count": 3}
    ord_copy = desk.export_request_copy("REQ-ORD-CHECK", demo_root / "copies")
    ord_offline = reconcile_book_file(Path(ord_copy["exports"][0]["book_path"]), SEALER)
    assert ord_offline["totals"] == {"ticket_count": 2, "item_count": 3}
    clearance = build_supervisor_clearance(
        SEALER,
        clearance_id="CLEAR-ORD",
        supervisor_id="SUP-01",
        request_id="REQ-ORD-CHECK",
        case_ids=["ORD"],
        date=DAY1,
        issued_at=CORRECT_AT,
    )
    desk.register_supervisor_clearance(clearance)
    ord_trace = desk.supervisor_trace(clearance, "REQ-ORD-CHECK")["trace"]
    assert ord_trace["total_item_count"] == 3
    print_json("ordinary case total -> signed ticket sources", ord_trace["cases"][0])
    print("ORD offline copy:", ord_copy["exports"][0]["book_path"])

    # --------------------------------------------- 2. Exact red/green first shift
    print_header("2. 第一班实际挂载：莫持柜甲签红卷三件、绿卷一件")
    desk.register_case("RED", "寄存红卷")
    desk.register_case("GREEN", "寄存绿卷")
    desk.register_reviewer_assignment(
        {
            "assignment_id": "ROLE-MO-RED-GREEN",
            "person_id": "M-MO",
            "name": "莫持",
            "role": "reviewer",
            "locker_id": "L-A",
            "case_ids": ["RED", "GREEN"],
            "valid_from": "2026-12-01T00:00:00+00:00",
            "valid_to": "2026-12-31T23:59:59+00:00",
        }
    )
    for uid, doc, seq in [
        ("T-RED-01", "RED-RECV-01", 1),
        ("T-RED-02", "RED-RECV-02", 2),
        ("T-RED-03", "RED-RECV-03", 3),
    ]:
        ticket(desk, uid=uid, document_no=doc, sequence=seq, case_id="RED")
    ticket(desk, uid="T-GREEN-01", document_no="GREEN-RECV-01", sequence=4, case_id="GREEN")
    red_v1 = desk.seal_case_book("RED", DAY1, reason="first-shift")
    green_v1 = desk.seal_case_book("GREEN", DAY1, reason="first-shift")
    grant(desk, grant_id="G-RED", external_id="EXT-RED", name="红卷外馆", cases=["RED"])
    grant(desk, grant_id="G-GREEN", external_id="EXT-GREEN", name="绿卷外馆", cases=["GREEN"])

    red_first = request(
        desk,
        request_id="REQ-RED-FIRST",
        grant_id="G-RED",
        external_id="EXT-RED",
        cases=["RED"],
        delivery_version="RED-DAY1-v1",
    )
    red_first_total = red_first["result"]["combined_totals"]
    assert red_first_total == {"ticket_count": 3, "item_count": 3}, red_first_total
    print("红馆首日准入看到:", red_first_total, "票数=", [t["ticket_uid"] for t in red_first["result"]["cases"][0]["tickets"]])

    # Date change must not fall back to the old day's tickets.
    day2 = request(
        desk,
        request_id="REQ-RED-DAY2",
        grant_id="G-RED",
        external_id="EXT-RED",
        cases=["RED"],
        date=DAY2,
        delivery_version="RED-DAY2-EMPTY",
    )
    assert day2["result"]["cases"][0]["totals"] == {"ticket_count": 0, "item_count": 0}
    assert "T-RED-03" not in json.dumps(day2["result"], ensure_ascii=False)
    print("改成第二日请求后:", day2["result"]["cases"][0]["account_mode"], day2["result"]["cases"][0]["totals"])

    # --------------------------------------------- 3. Signed cross-case correction
    print_header("3. 实际更正带：T-RED-03 经真实签字改归绿卷；红卷变为二")
    correction = build_correction(
        SEALER,
        correction_id="CORR-RED-03-TO-GREEN",
        ticket_uid="T-RED-03",
        document_no="RED-RECV-03",
        from_case_id="RED",
        to_case_id="GREEN",
        reason="莫持记错案号；真实签字更正后该票实归绿卷",
        signed_by="SUPERVISOR-ZHOU",
        issued_at=CORRECT_AT,
    )
    correction_result = desk.apply_correction(correction, source_band="BAND-CORRECTION")
    assert correction_result["status"] == "applied"
    assert len(correction_result["new_books"]) == 2
    assert len(correction_result["voids"]) == 2

    red_after = request(
        desk,
        request_id="REQ-RED-AFTER",
        grant_id="G-RED",
        external_id="EXT-RED",
        cases=["RED"],
        delivery_version="RED-DAY1-v2",
    )
    green_after = request(
        desk,
        request_id="REQ-GREEN-AFTER",
        grant_id="G-GREEN",
        external_id="EXT-GREEN",
        cases=["GREEN"],
        delivery_version="GREEN-DAY1-v2",
    )
    red_total_after = red_after["result"]["cases"][0]["totals"]
    green_total_after = green_after["result"]["cases"][0]["totals"]
    assert red_total_after == {"ticket_count": 2, "item_count": 2}, red_total_after
    assert green_total_after == {"ticket_count": 2, "item_count": 2}, green_total_after
    print("更正后红卷:", red_total_after, [t["ticket_uid"] for t in red_after["result"]["cases"][0]["tickets"]])
    print("更正后绿卷:", green_total_after, [t["ticket_uid"] for t in green_after["result"]["cases"][0]["tickets"]])
    assert desk.verify_current_allocation_once(DAY1)["valid"]

    # Old balances must be recomputable from the old signed copies.
    red_old_pinned = request(
        desk,
        request_id="REQ-RED-OLD-V1",
        grant_id="G-RED",
        external_id="EXT-RED",
        cases=["RED"],
        delivery_version="RED-OLD-COPY",
        book_versions={"RED": 1},
    )
    assert red_old_pinned["result"]["cases"][0]["totals"] == {"ticket_count": 3, "item_count": 3}
    old_red_copy = desk.export_book_copy(
        "RED", DAY1, demo_root / "offline", version=1, external_id="EXT-RED"
    )
    old_verdict = offline_old_account(
        Path(old_red_copy["book_path"]),
        pending_correction_ids=["CORR-RED-03-TO-GREEN"],
        sealer=SEALER,
    )
    assert old_verdict["old_totals"]["item_count"] == 3
    assert not old_verdict["can_sign_current_no_change"]
    print_json("断联时旧份只能证明旧发件时点数额", old_verdict)

    # Same correction is idempotent and does not create another book generation.
    repeat = desk.apply_correction(correction)
    assert repeat["status"] == "already_applied"
    assert len(desk.correction_envelopes()) == 1

    # ------------------------------- 4. Duplicate document number / two customers
    print_header("4. 同号单据属于两个已授权客户：旧票与新回执不得合并")
    desk.register_case("CUST-A", "甲授权客户案卷")
    desk.register_case("CUST-B", "乙授权客户案卷")
    desk.register_reviewer_assignment(
        {
            "assignment_id": "ROLE-MO-DUP",
            "person_id": "M-MO",
            "name": "莫持",
            "role": "reviewer",
            "locker_id": "L-A",
            "case_ids": ["CUST-A", "CUST-B"],
            "valid_from": "2026-12-01T00:00:00+00:00",
            "valid_to": "2026-12-31T23:59:59+00:00",
        }
    )
    ticket(desk, uid="T-DUP-A", document_no="DUP-DOC-001", sequence=1, case_id="CUST-A")
    ticket(desk, uid="T-DUP-B", document_no="DUP-DOC-001", sequence=1, case_id="CUST-B")
    desk.seal_case_book("CUST-A", DAY1)
    desk.seal_case_book("CUST-B", DAY1)
    grant(desk, grant_id="G-CUST-A", external_id="EXT-CUST-A", name="客户甲", cases=["CUST-A"])
    grant(desk, grant_id="G-CUST-B", external_id="EXT-CUST-B", name="客户乙", cases=["CUST-B"])
    dup_a = request(
        desk,
        request_id="REQ-DUP-A",
        grant_id="G-CUST-A",
        external_id="EXT-CUST-A",
        cases=["CUST-A"],
        delivery_version="A-RET-v1",
    )
    dup_b = request(
        desk,
        request_id="REQ-DUP-B",
        grant_id="G-CUST-B",
        external_id="EXT-CUST-B",
        cases=["CUST-B"],
        delivery_version="B-RET-v1",
    )
    assert [t["ticket_uid"] for t in dup_a["result"]["cases"][0]["tickets"]] == ["T-DUP-A"]
    assert [t["ticket_uid"] for t in dup_b["result"]["cases"][0]["tickets"]] == ["T-DUP-B"]
    assert dup_a["statement_digest"] != dup_b["statement_digest"]
    print("同号 DUP-DOC-001 的两个授权请求分别返回:", "T-DUP-A", "T-DUP-B")

    # ------------------------------- 5. Interruption and committed receipt replay
    print_header("5. 联络中断后重查已办回执：同一 request_id 返回同一签名回执")
    outage_req = build_reconciliation_request(
        request_id="REQ-OUTAGE-REPLAY",
        grant_id="G-RED",
        external_id="EXT-RED",
        case_ids=["RED"],
        date=DAY1,
        granularity="ticket",
        delivery_version="RED-DAY1-v2",
    )
    channel = InterruptedChannel(desk)
    try:
        channel.submit(outage_req)
    except ConnectionError as exc:
        print("第一次提交后链路中断:", exc)
    assert channel.last_digest is not None
    reopened = CustodyDesk.open(state_root, sealer=SEALER, clock=lambda: clock_state["now"])
    channel.desk = reopened
    retried = channel.submit(outage_req)
    assert channel.attempts == 2
    assert retried["replayed"] is True
    assert retried["statement_digest"] == channel.last_digest
    issued = [
        e for e in reopened.terminal.history({"custody_statement_issued"})
        if e.get("request_id") == "REQ-OUTAGE-REPLAY"
    ]
    assert len(issued) == 1
    assert reopened.terminal.verify_history()["valid"]
    print("重放回执 digest 不变:", retried["statement_digest"])
    print("该请求只产生一次 statement_issued 事件；哈希链有效。")

    # ------------------------------- 6. Room renumber uses signing-time catalog
    print_header("6. 房间搬迁拆并：以盖签当时在挂柜位资料核物")
    clock_state["now"] = "2026-12-02T08:00:00+00:00"
    new_lockers = mount_lockers(
        terminal,
        LOCKERS_AFTER_MOVE,
        generation=2,
        batch="B-CUSTODY-AFTER-MOVE",
        issued_at=clock_state["now"],
    )
    late_old_ticket = build_ticket(
        SEALER,
        ticket_uid="T-OLD-ROOM-LATE",
        document_no="OLD-ROOM-LATE-01",
        case_id="RED",
        business_date=DAY1,
        signed_at=SIGN_DAY1,
        signer_person_id="M-MO",
        signer_name="莫持",
        locker_id="L-A",
        room_number="甲柜-101",
        platform_sequence=9,
        item_count=1,
    )
    admission = desk.ingest_ticket(late_old_ticket)["admission"]
    assert admission["locker"]["room_number_at_signing"] == "甲柜-101"
    assert admission["locker"]["mounted_locker_digest"] == old_lockers["digest"]
    assert new_lockers["digest"] != old_lockers["digest"]
    print("旧票按盖签时柜表核物:", admission["locker"]["room_number_at_signing"], admission["locker"]["mounted_locker_digest"])
    print("当前挂载新柜号:", new_lockers["header"]["batch"], new_lockers["digest"])

    print_header("DEMO ASSERTIONS PASSED")
    print("Run regression suite: python3 -m unittest discover -s tests -v")
    print(f"State and exported copies remain under: {demo_root}")


if __name__ == "__main__":
    main()
