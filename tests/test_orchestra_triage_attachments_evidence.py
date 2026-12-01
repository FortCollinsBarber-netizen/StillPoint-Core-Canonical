"""Orchestra intake/delegation record, listable attachments, and hash-pinned evidence ingest.

Offline, MockProvider only. None of these paths may create action requests,
approvals or warrants: attachments and evidence are data, and an office handoff
is accountability, not external-action authority.
"""
from __future__ import annotations
import contextlib,hashlib,io,json,os,sqlite3,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from stillpoint.cli import main
from stillpoint.db import CompanyDB
from stillpoint.office_runtime import OfficeAssignmentConflict,OfficeRuntimeCoordinator
from stillpoint.providers.mock import MockProvider
from stillpoint.registry import AgentRegistry
from stillpoint.runtime import CompanyRuntime
from stillpoint.file_loader import EvidenceCustodyError

ROOT=Path(__file__).resolve().parents[1]
RESEARCH_GOAL="Research brief: evidence for the StillPoint calendar"
PACKET=b'{"objective":"e2e","lanes":6}\n'

def _sha(b): return hashlib.sha256(b).hexdigest()

class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)/"core";self.root.mkdir()
        self.outside=Path(self.tmp.name)/"outside";self.outside.mkdir()
        self.rt=CompanyRuntime(root=self.root,db=CompanyDB(self.root/"state"/"company.sqlite"),registry=AgentRegistry(ROOT/"config"/"agents.json"),provider=MockProvider(),default_model="mock",smart_routing=False,allowed_import_roots=[self.root])
        self.offices=OfficeRuntimeCoordinator(self.rt.db)
    def tearDown(self):
        try:self.rt.db.close()
        except Exception:pass
        self.tmp.cleanup()
    def _cli(self,*argv):
        out=io.StringIO()
        with patch.dict(os.environ,{"STILLPOINT_ROOT":str(self.root),"STILLPOINT_PROVIDER":"mock"}),contextlib.redirect_stdout(out):
            rc=main(["--provider","mock",*argv])
        return rc,(json.loads(out.getvalue()) if out.getvalue().strip() else None)
    def _no_authority_rows(self):
        c=self.rt.db._connection()
        self.assertEqual(c.execute("SELECT COUNT(*) FROM action_requests").fetchone()[0],0)

class OrchestraTriageTests(_Base):
    def test_triage_records_orchestra_origination_then_handoff_to_plan_primary(self):
        t=self.rt.enqueue(RESEARCH_GOAL)
        out=self.rt.orchestra_triage(t)
        self.assertEqual(out["primary"],"research");self.assertEqual(out["status"],"handed_off")
        ev=self.offices.list_handoffs(t)
        self.assertEqual([(e["from_role"],e["to_role"],e["event_type"]) for e in ev],[(None,"orchestra","assigned"),("orchestra","research","handoff")])
        # schema 24 freezes the event vocabulary; origination is the assigned event whose assigner is Orchestra itself
        self.assertEqual(json.loads(ev[0]["metadata_json"])["assigned_by"],"orchestra")
        self.assertEqual(json.loads(ev[1]["metadata_json"])["handoff_count"],1)
        a=self.offices.get_assignment(t);self.assertEqual((a["owner_role"],a["assigned_by"],a["state"]),("research","orchestra","active"))
        self.assertEqual(out["handoff_event_id"],ev[1]["event_id"])
        self._no_authority_rows()

    def test_triage_keeps_existing_stillpointd_intake_and_appends_only_the_handoff(self):
        t=self.rt.enqueue(RESEARCH_GOAL);self.offices.assign_new_unowned_to_orchestra()
        self.rt.orchestra_triage(t)
        ev=self.offices.list_handoffs(t)
        self.assertEqual([(e["from_role"],e["to_role"],e["event_type"]) for e in ev],[(None,"orchestra","assigned"),("orchestra","research","handoff")])
        self.assertEqual(json.loads(ev[0]["metadata_json"])["assigned_by"],"stillpointd")

    def test_triage_refuses_task_owned_by_another_office_without_writing(self):
        t=self.rt.enqueue(RESEARCH_GOAL);self.offices.assign_task(t,"author",assigned_by="test",reason="owned")
        before=self.offices.list_handoffs(t)
        with self.assertRaises(OfficeAssignmentConflict):self.rt.orchestra_triage(t)
        self.assertEqual(self.offices.list_handoffs(t),before);self.assertEqual(self.offices.get_assignment(t)["owner_role"],"author")

    def test_triage_retains_when_orchestra_is_primary(self):
        t=self.rt.enqueue("Plan the company week");out=self.rt.orchestra_triage(t)
        self.assertEqual((out["status"],out["primary"]),("retained","orchestra"))
        self.assertEqual([e["event_type"] for e in self.offices.list_handoffs(t)],["assigned"])

    def test_triage_does_not_execute_or_call_agents(self):
        t=self.rt.enqueue(RESEARCH_GOAL);self.rt.orchestra_triage(t)
        self.assertEqual(self.rt.db.list_artifacts(t),[])
        self.assertNotIn(self.rt.db.get_task(t)["status"],{"completed","blocked","failed"})
        self._no_authority_rows()

    def test_cli_triage_and_enqueue_orchestra_triage(self):
        rc,out=self._cli("enqueue",RESEARCH_GOAL,"--orchestra-triage");self.assertEqual(rc,0)
        self.assertEqual((out["status"],out["office"],out["primary"]),("new","research","research"))
        self.assertEqual([e["event_type"] for e in out["office_handoffs"]],["assigned","handoff"])
        rc,out2=self._cli("enqueue",RESEARCH_GOAL);t=out2["task_id"]
        self.assertIsNone(OfficeRuntimeCoordinator(CompanyDB(self.root/"state"/"company.sqlite")).get_assignment(t))  # opt-in only
        rc,tri=self._cli("triage",t);self.assertEqual(rc,0);self.assertEqual(tri["primary"],"research")
        rc,task=self._cli("task",t);self.assertEqual(task["office_assignment"]["owner_role"],"research")
        self.assertEqual([e["event_type"] for e in task["office_handoffs"]],["assigned","handoff"])

class AttachmentListingTests(_Base):
    def test_task_readout_and_attachments_command_list_task_files(self):
        f=self.root/"state"/"inbox";f.mkdir(parents=True);p=f/"brief.md";p.write_text("# brief\n")
        rc,out=self._cli("enqueue","Research brief: attachment","--file",str(p));t=out["task_id"]
        rc,task=self._cli("task",t);self.assertEqual(rc,0)
        self.assertEqual(len(task["files"]),1);row=task["files"][0]
        self.assertEqual(row["sha256"],_sha(b"# brief\n"));self.assertEqual(row["original_name"],"brief.md")
        rc,files=self._cli("attachments",t);self.assertEqual(rc,0);self.assertEqual(files,task["files"])

class EvidenceIngestTests(_Base):
    def _packet(self,name="evidence_packet.json",data=PACKET):
        p=self.outside/name;p.write_bytes(data);return p
    def test_hash_pinned_evidence_from_explicit_path_lands_in_core_state_with_custody(self):
        p=self._packet()
        t=self.rt.enqueue("Research brief: evidence",evidence=[(str(p),_sha(PACKET))])
        files=self.rt.db.list_task_files(t);self.assertEqual(len(files),1)
        stored=Path(files[0]["path"]);self.assertEqual(files[0]["sha256"],_sha(PACKET))
        self.assertTrue(stored.resolve().is_relative_to((self.root/"state").resolve()))
        self.assertEqual(stored.read_bytes(),PACKET);self.assertEqual(files[0]["original_name"],"evidence_packet.json")
        self._no_authority_rows()
    def test_hash_mismatch_refused_before_task_creation(self):
        p=self._packet()
        with self.assertRaises(EvidenceCustodyError):self.rt.enqueue("x",evidence=[(str(p),"0"*64)])
        self.assertEqual(self.rt.db.list_tasks(100),[])
    def test_symlink_relative_and_executable_types_refused(self):
        p=self._packet();link=self.outside/"link.json";link.symlink_to(p)
        for src,sha in [(str(link),_sha(PACKET)),("evidence_packet.json",_sha(PACKET))]:
            with self.assertRaises(EvidenceCustodyError):self.rt.enqueue("x",evidence=[(src,sha)])
        for name in ("tool.py","run.sh","page.html"):
            q=self._packet(name,b"print(1)\n")
            with self.assertRaises(EvidenceCustodyError):self.rt.enqueue("x",evidence=[(str(q),_sha(b"print(1)\n"))])
        self.assertEqual(self.rt.db.list_tasks(100),[])
    def test_oversize_evidence_refused(self):
        big=b"{" + b" "*(16*1024*1024) + b"}"
        p=self._packet("big.json",big)
        with self.assertRaises(EvidenceCustodyError):self.rt.enqueue("x",evidence=[(str(p),_sha(big))])
    def test_unpinned_outside_file_still_refused_by_import_roots(self):
        p=self._packet()
        with self.assertRaises(PermissionError):self.rt.enqueue("x",files=[str(p)])
    def test_cli_evidence_flags(self):
        p=self._packet()
        rc,out=self._cli("enqueue","Research brief: evidence","--evidence",str(p),"--evidence-sha256",_sha(PACKET));self.assertEqual(rc,0)
        rc,files=self._cli("attachments",out["task_id"]);self.assertEqual(files[0]["sha256"],_sha(PACKET))
        rc,_=self._cli("enqueue","x","--evidence",str(p))
        self.assertNotEqual(rc,0)

if __name__=="__main__":unittest.main()
