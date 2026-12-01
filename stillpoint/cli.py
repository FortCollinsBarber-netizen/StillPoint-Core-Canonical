from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from .budgets import BudgetLimits
from .db import CompanyDB
from .providers import make_provider
from .registry import AgentRegistry
from .runtime import CompanyRuntime
from .doctor import run_doctor
from .adapters.production import build_production_registry, reconcile_gmail_send
from .office_runtime import OfficeRuntimeCoordinator
from .calendar_core.governor import (
    RHYTHM_GOVERNOR,
    RhythmAuthority,
    RhythmRequest,
    assert_canonical_surface,
)
from .calendar_core.overlays import overlay_policy_payload
from .calendar_core.runtime_surface import calendar_day_payload, calendar_window_payload
from .calendar_core.week_view import calendar_week_payload
from .calendar_core.models import GeoPoint
from .clock_os import ClockConfig, canonical_civil_window, clock_snapshot
from .temporal.continuity_ingress import record_robertos_continuity_receipt
from .public_assistant import (
    PUBLIC_READ_CAPABILITIES, answer_request, read_answer_receipt, verify_answer_receipt,
)


def _root() -> Path:
    return Path(os.getenv("STILLPOINT_ROOT") or Path.cwd()).resolve()


def _runtime(root: Path, provider_name: str = "mock") -> CompanyRuntime:
    provider = make_provider(provider_name)
    default_model = os.getenv("STILLPOINT_MODEL") or getattr(provider, "default_model", None) or "default"
    config_path = root / "config" / "agents.json"
    if not config_path.is_file():
        config_path = Path(__file__).resolve().parent / "defaults" / "agents.json"
    return CompanyRuntime(
        root=root,
        db=CompanyDB(root / "state" / "company.sqlite"),
        registry=AgentRegistry(config_path),
        provider=provider,
        default_model=default_model,
        smart_routing=os.getenv("STILLPOINT_SMART_ROUTING", "0") == "1",
        allowed_import_roots=[root],
    )


def _json(value):
    print(json.dumps(value, indent=2, default=str, ensure_ascii=False))


def cmd_status(rt: CompanyRuntime) -> None:
    rows=rt.db.list_tasks(50)
    buckets={}
    for row in rows:buckets.setdefault(row["status"],[]).append(row)
    for title,statuses in [
        ("ACTIVE",["new","running"]),
        ("NEEDS CEO APPROVAL",["waiting_approval"]),
        ("READY FOR ACTION",["ready_for_action"]),
        ("EXTERNAL DISPATCH IN PROGRESS",["dispatching"]),
        ("UNCERTAIN — RECONCILIATION REQUIRED",["uncertain"]),
        ("RECONCILED / CLOSED",["reconciled_effect","reconciled_no_effect"]),
        ("BLOCKED / FAILED",["blocked","failed"]),
        ("RECENTLY COMPLETED",["completed"]),
        ("REJECTED",["rejected"]),
    ]:
        print(title)
        found=[]
        for status in statuses:found.extend(buckets.get(status,[]))
        if not found:print("  -")
        for row in found[:12]:print(f"  {row['id']}  {row['status']}  {row['goal'][:80]}")


def cmd_doctor(rt: CompanyRuntime, root: Path) -> int:
    checks=run_doctor(root=root,db=rt.db,registry=rt.registry)
    _json(checks)
    return 0 if checks["overall_ok"] else 1



def main(argv=None) -> int:
    parser=argparse.ArgumentParser(prog="stillpoint")
    parser.add_argument("--provider",default=os.getenv("STILLPOINT_PROVIDER","mock"))
    sub=parser.add_subparsers(dest="cmd",required=True)
    sub.add_parser("status")
    submit=sub.add_parser("submit");submit.add_argument("goal");submit.add_argument("--project");submit.add_argument("--file",action="append",default=[]);submit.add_argument("--max-model-calls",type=int);submit.add_argument("--max-tool-calls",type=int);submit.add_argument("--max-tokens",type=int)
    enqueue=sub.add_parser("enqueue");enqueue.add_argument("goal");enqueue.add_argument("--project");enqueue.add_argument("--file",action="append",default=[]);enqueue.add_argument("--max-model-calls",type=int);enqueue.add_argument("--max-tool-calls",type=int);enqueue.add_argument("--max-tokens",type=int);enqueue.add_argument("--evidence",action="append",default=[],help="absolute path of a data file to ingest under hash custody");enqueue.add_argument("--evidence-sha256",action="append",default=[],help="exact sha256 pin for each --evidence, in order");enqueue.add_argument("--orchestra-triage",action="store_true",help="record Orchestra as originator and hand off to the plan's primary office (no execution)")
    approve=sub.add_parser("approve");approve.add_argument("task_id");approve.add_argument("--note",default="")
    reject=sub.add_parser("reject");reject.add_argument("task_id");reject.add_argument("--note",default="")
    resume=sub.add_parser("resume");resume.add_argument("task_id");resume.add_argument("--note",default="")
    repair=sub.add_parser("repair");repair.add_argument("task_id");repair.add_argument("--note",required=True);repair.add_argument("--preserve-completed-steps",type=int,default=0)
    task=sub.add_parser("task");task.add_argument("task_id")
    attachments=sub.add_parser("attachments");attachments.add_argument("task_id")
    triage=sub.add_parser("triage");triage.add_argument("task_id")
    actions=sub.add_parser("actions");actions.add_argument("task_id",nargs="?")
    artifacts=sub.add_parser("artifacts");artifacts.add_argument("task_id")
    execute_action=sub.add_parser("execute-action");execute_action.add_argument("action_id")
    reconcile_gmail=sub.add_parser("reconcile-gmail-send");reconcile_gmail.add_argument("action_id")
    sub.add_parser("approvals")
    sub.add_parser("offices")
    sub.add_parser("capabilities")
    ask=sub.add_parser("ask",help="Answer a supported public calendar request without company state");ask.add_argument("request")
    verify_answer=sub.add_parser("verify-answer",help="Reproduce a public calendar answer receipt");verify_answer.add_argument("receipt",type=Path)
    calendar_day=sub.add_parser("calendar-day");calendar_day.add_argument("year",type=int);calendar_day.add_argument("--ordinal",type=int,required=True)
    calendar_window=sub.add_parser("calendar-window");calendar_window.add_argument("year",type=int);calendar_window.add_argument("--start-ordinal",type=int,required=True);calendar_window.add_argument("--days",type=int,default=7)
    calendar_week=sub.add_parser("calendar-week");calendar_week.add_argument("year",type=int);calendar_week.add_argument("--week",type=int,required=True)
    sub.add_parser("calendar-governor")
    clock_at=sub.add_parser("clock-at");clock_at.add_argument("--instant",required=True);clock_at.add_argument("--latitude",type=float,required=True);clock_at.add_argument("--longitude",type=float,required=True);clock_at.add_argument("--zone",required=True);clock_at.add_argument("--standard-offset-seconds",type=int,required=True);clock_at.add_argument("--location-id",default="LOCAL");clock_at.add_argument("--publication-path")
    clock_window=sub.add_parser("clock-window");clock_window.add_argument("year",type=int);clock_window.add_argument("--ordinal",type=int,required=True);clock_window.add_argument("--latitude",type=float,required=True);clock_window.add_argument("--longitude",type=float,required=True);clock_window.add_argument("--zone",required=True);clock_window.add_argument("--standard-offset-seconds",type=int,required=True);clock_window.add_argument("--location-id",default="LOCAL");clock_window.add_argument("--publication-path")
    continuity_receipt=sub.add_parser("record-continuity-receipt");continuity_receipt.add_argument("--receipt-json",required=True)
    sub.add_parser("doctor")
    args=parser.parse_args(argv)
    if args.cmd=="ask":
        result=answer_request(args.request,allowed_capabilities=PUBLIC_READ_CAPABILITIES)
        _json(result)
        return 0 if result["status"]=="completed" else 2
    if args.cmd=="verify-answer":
        try:
            result=verify_answer_receipt(read_answer_receipt(args.receipt))
        except (OSError,ValueError) as exc:
            result={"schema":"stillpoint.public-assistant-verification.v1","verified":False,"reason":str(exc)}
        _json(result)
        return 0 if result["verified"] else 2
    if args.cmd=="calendar-day":
        RHYTHM_GOVERNOR.require(
            RhythmRequest(RhythmAuthority.READ, "calendar-cli")
        )
        _json(calendar_day_payload(args.year,args.ordinal))
        return 0
    if args.cmd=="calendar-window":
        RHYTHM_GOVERNOR.require(
            RhythmRequest(RhythmAuthority.READ, "calendar-window-cli")
        )
        _json(calendar_window_payload(args.year, args.start_ordinal, args.days))
        return 0
    if args.cmd=="calendar-week":
        RHYTHM_GOVERNOR.require(
            RhythmRequest(RhythmAuthority.READ, "calendar-cli")
        )
        _json(calendar_week_payload(args.year,args.week))
        return 0
    if args.cmd=="calendar-governor":
        assert_canonical_surface()
        _json({
            "schema": "stillpoint.rhythm-governor.v1",
            "surface": "immutable",
            "ordinary_mutation_authority_exists": False,
            "authority_vocabulary": [
                "READ", "COORDINATE", "OBSERVE", "OVERLAY", "REJECT"
            ],
            "overlay_policy": overlay_policy_payload(),
        })
        return 0
    if args.cmd in {"clock-at","clock-window"}:
        config=ClockConfig(
            location=GeoPoint(args.latitude,args.longitude,args.location_id),
            local_zone=args.zone,
            common_standard_offset_seconds=args.standard_offset_seconds,
            publication_path=args.publication_path,
        )
        if args.cmd=="clock-at":
            instant=datetime.fromisoformat(args.instant.replace("Z","+00:00"))
            _json(clock_snapshot(instant,config=config))
        else:
            _json(canonical_civil_window(args.year,args.ordinal,config=config))
        return 0
    root=_root();rt=_runtime(root,args.provider)
    try:
        if args.cmd=="status":cmd_status(rt)
        elif args.cmd=="submit":
            budget=None
            if any(v is not None for v in (args.max_model_calls,args.max_tool_calls,args.max_tokens)):
                budget=BudgetLimits(max_model_calls=args.max_model_calls,max_tool_calls=args.max_tool_calls,max_total_tokens=args.max_tokens)
            out=rt.submit(args.goal,project=args.project,files=args.file or None,budget=budget);_json({"task_id":out.task_id,"status":out.status.value,"primary":out.plan.primary,"restricted_actions":out.plan.restricted_actions})
        elif args.cmd=="enqueue":
            budget=None
            if any(v is not None for v in (args.max_model_calls,args.max_tool_calls,args.max_tokens)):budget=BudgetLimits(max_model_calls=args.max_model_calls,max_tool_calls=args.max_tool_calls,max_total_tokens=args.max_tokens)
            if len(args.evidence)!=len(args.evidence_sha256):
                print("each --evidence requires a matching --evidence-sha256",file=sys.stderr);return 2
            task_id=rt.enqueue(args.goal,project=args.project,files=args.file or None,budget=budget,evidence=list(zip(args.evidence,args.evidence_sha256)) or None)
            out={"task_id":task_id,"status":"new","queued":True}
            if args.orchestra_triage:
                tri=rt.orchestra_triage(task_id);offices=OfficeRuntimeCoordinator(rt.db)
                out.update({"primary":tri["primary"],"office":tri["office"],"triage":tri["status"],"office_handoffs":offices.list_handoffs(task_id)})
            _json(out)
        elif args.cmd=="approve":_json(rt.approve(args.task_id,args.note))
        elif args.cmd=="reject":_json(rt.reject(args.task_id,args.note))
        elif args.cmd=="resume":
            out=rt.resume(args.task_id,args.note);_json({"task_id":out.task_id,"status":out.status.value,"primary":out.plan.primary})
        elif args.cmd=="repair":
            out=rt.repair(args.task_id,args.note,preserve_completed_steps=args.preserve_completed_steps);_json({"task_id":out.task_id,"status":out.status.value,"primary":out.plan.primary,"preserve_completed_steps":args.preserve_completed_steps})
        elif args.cmd=="task":
            task=rt.db.get_task(args.task_id)
            if not task:raise KeyError(args.task_id)
            task["runs"]=rt.db.list_runs(args.task_id);task["artifacts"]=rt.db.list_artifacts(args.task_id);task["actions"]=rt.db.list_action_requests(args.task_id);task["usage"]=rt.db.get_task_usage(args.task_id)
            task["files"]=rt.db.list_task_files(args.task_id)
            offices=OfficeRuntimeCoordinator(rt.db);task["office_assignment"]=offices.get_assignment(args.task_id);task["office_handoffs"]=offices.list_handoffs(args.task_id);_json(task)
        elif args.cmd=="attachments":
            if not rt.db.get_task(args.task_id):raise KeyError(args.task_id)
            _json(rt.db.list_task_files(args.task_id))
        elif args.cmd=="triage":_json(rt.orchestra_triage(args.task_id))
        elif args.cmd=="actions":
            rows=[]
            tasks=[rt.db.get_task(args.task_id)] if args.task_id else rt.db.list_tasks(100)
            for t in tasks:
                if t: rows.extend(rt.db.list_action_requests(t["id"]))
            _json(rows)
        elif args.cmd=="artifacts":_json(rt.db.list_artifacts(args.task_id))
        elif args.cmd=="execute-action":_json(rt.execute_action(args.action_id,build_production_registry(rt)))
        elif args.cmd=="reconcile-gmail-send":_json(reconcile_gmail_send(rt,args.action_id))
        elif args.cmd=="approvals":_json([t for t in rt.db.list_tasks(100) if t["status"]=="waiting_approval"])
        elif args.cmd=="offices":
            offices=OfficeRuntimeCoordinator(rt.db);_json({"offices":offices.get_office_states(),"active_assignment_counts":offices.assignment_counts(),"active_assignments":offices.list_assignments(state="active")})
        elif args.cmd=="capabilities":
            _json(rt.capability_broker.snapshot(include_events=True))
        elif args.cmd=="record-continuity-receipt":
            receipt=json.loads(args.receipt_json);_json(record_robertos_continuity_receipt(rt.db,receipt))
        elif args.cmd=="doctor":return cmd_doctor(rt,root)
        return 0
    finally:rt.db.close()


if __name__=="__main__":raise SystemExit(main())
