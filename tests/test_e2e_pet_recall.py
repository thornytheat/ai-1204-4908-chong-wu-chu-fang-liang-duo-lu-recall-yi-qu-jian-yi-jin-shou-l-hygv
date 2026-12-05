"""End-to-end tests covering full 7-module pipeline, CLI commands, and HTTP dispatch."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from pet_rx_recall.api import PetRxRuntime, dispatch
from pet_rx_recall.cli import main as cli_main

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestE2EPetRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.runtime = PetRxRuntime.bootstrap(db_path=":memory:")
        with (DATA_DIR / "pet_owner_queries.json").open("r", encoding="utf-8") as handle:
            self.sample_queries = json.load(handle)["queries"]

    def tearDown(self) -> None:
        self.runtime.close()

    def test_http_healthz_and_routes_inventory(self) -> None:
        code_h, body_h = dispatch("GET", "/healthz", runtime=self.runtime)
        self.assertEqual(code_h, 200)
        self.assertEqual(body_h["status"], "ok")
        self.assertEqual(body_h["permit_epoch"], "permit-reg-2026-12-v1")
        self.assertEqual(body_h["quarantine_epoch"], "QRN-202612-V1")

        code_r, body_r = dispatch("GET", "/routes", runtime=self.runtime)
        self.assertEqual(code_r, 200)
        paths = {item["path"] for item in body_r["routes"]}
        self.assertIn("/api/offers/assemble", paths)
        self.assertIn("/api/quarantine/publish", paths)
        self.assertIn("/api/audit/reconcile", paths)

    def test_http_end_to_end_assemble_publish_quarantine_and_reconcile(self) -> None:
        q_payload = dict(self.sample_queries[0])
        code1, res1 = dispatch("POST", "/api/offers/assemble", payload=q_payload, runtime=self.runtime)
        self.assertEqual(code1, 200)
        self.assertEqual(res1["cache_status"], "CACHE_MISS_COMPUTED")

        # Publish V2 quarantine via HTTP and confirm cache invalidation
        with (DATA_DIR / "quarantine_restrictions.json").open("r", encoding="utf-8") as handle:
            v2_block = json.load(handle)["updated_epoch"]
        code_p, pub_res = dispatch("POST", "/api/quarantine/publish", payload=v2_block, runtime=self.runtime)
        self.assertEqual(code_p, 200)
        self.assertEqual(pub_res["epoch_id"], "QRN-202612-V2")

        code2, res2 = dispatch("POST", "/api/offers/assemble", payload=q_payload, runtime=self.runtime)
        self.assertEqual(code2, 200)
        self.assertEqual(res2["cache_status"], "INVALIDATED_RECOMPUTED")

        with tempfile.TemporaryDirectory() as tmp:
            export_file = Path(tmp) / "e2e_audit.json"
            code_a, audit_res = dispatch(
                "POST",
                "/api/audit/reconcile",
                payload={"assembled_offers": res2, "export_path": str(export_file)},
                runtime=self.runtime,
            )
            self.assertEqual(code_a, 200)
            self.assertTrue(audit_res["audit_report"]["conserved"])
            self.assertTrue(export_file.is_file())

            run_id = audit_res["audit_report"]["run_id"]
            code_l, ledger_res = dispatch(
                "GET", f"/api/audit/ledger?run_id={run_id}", runtime=self.runtime
            )
            self.assertEqual(code_l, 200)
            self.assertEqual(ledger_res["run_id"], run_id)

    def test_http_individual_module_endpoints_and_404_handling(self) -> None:
        q_payload = dict(self.sample_queries[1])
        c1, b1 = dispatch("POST", "/api/recall/channels", payload=q_payload, runtime=self.runtime)
        self.assertEqual(c1, 200)
        self.assertEqual(b1["status_code"], "OK")

        c2, b2 = dispatch("POST", "/api/calibrator/fuse", payload=q_payload, runtime=self.runtime)
        self.assertEqual(c2, 200)
        self.assertFalse(b2["ood_rejected"])

        c3, b3 = dispatch(
            "POST",
            "/api/permits/adjudicate",
            payload={"sku_id": "RX-CAN-HEPATIC-01", "species": "canine"},
            runtime=self.runtime,
        )
        self.assertEqual(c3, 200)
        self.assertFalse(b3["allowed"])

        c4, b4 = dispatch("GET", "/api/quarantine/active", runtime=self.runtime)
        self.assertEqual(c4, 200)
        self.assertEqual(b4["epoch_id"], "QRN-202612-V1")

        c5, b5 = dispatch(
            "POST",
            "/api/warehouse/allocate",
            payload={"sku_id": "RX-CAN-RENAL-01", "requested_units": 10},
            runtime=self.runtime,
        )
        self.assertEqual(c5, 200)
        self.assertTrue(b5["conserved"])
        self.assertEqual(b5["allocated_total"], 10)

        c404, _ = dispatch("GET", "/api/unknown", runtime=self.runtime)
        self.assertEqual(c404, 404)

    def test_cli_demo_and_degraded_emit_valid_json(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc_demo = cli_main(["demo"])
        self.assertEqual(rc_demo, 0)
        demo_data = json.loads(buf_demo.getvalue())
        self.assertEqual(demo_data["mode"], "demo")
        self.assertEqual(demo_data["cache_propagation_check"]["after_update_cache_status"], "INVALIDATED_RECOMPUTED")

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc_deg = cli_main(["degraded"])
        self.assertEqual(rc_deg, 0)
        deg_data = json.loads(buf_deg.getvalue())
        self.assertTrue(deg_data["ood_exotic_rejection"]["ood_rejected"])
        self.assertTrue(deg_data["scale_invariance_500x"]["order_invariant"])
        self.assertTrue(deg_data["fractional_quota_conservation"]["conserved"])

    def test_cli_permit_recall_and_audit_subcommands(self) -> None:
        buf_perm = io.StringIO()
        with redirect_stdout(buf_perm):
            rc1 = cli_main(["permit", "--sku", "RX-CAN-RENAL-OLD", "--species", "canine"])
        self.assertEqual(rc1, 0)
        self.assertEqual(json.loads(buf_perm.getvalue())["decision_code"], "WINDOW_OVERLAP_CONFLICT")

        buf_rec = io.StringIO()
        with redirect_stdout(buf_rec):
            rc2 = cli_main(["recall", "--species", "canine", "--quantity", "6"])
        self.assertEqual(rc2, 0)
        self.assertEqual(json.loads(buf_rec.getvalue())["status_code"], "OK")

        with tempfile.TemporaryDirectory() as tmp:
            export_path = Path(tmp) / "cli_audit.json"
            buf_aud = io.StringIO()
            with redirect_stdout(buf_aud):
                rc3 = cli_main(["audit", "--query-id", "Q-CAN-RENAL-101", "--export-path", str(export_path)])
            self.assertEqual(rc3, 0)
            aud_data = json.loads(buf_aud.getvalue())
            self.assertTrue(aud_data["audit_report"]["conserved"])
            self.assertTrue(export_path.is_file())


if __name__ == "__main__":
    unittest.main()
