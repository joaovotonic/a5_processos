"""Testes automatizados da integração Carga Automática MGV 7 -> TV da oficina."""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import agente_mgv7_autocarga as mgv_agent
from kanban import create_app
from kanban.database import init_db
from tests._db_snapshot import restore_db_snapshot, take_db_snapshot


class TestMgv7AutoCarga(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._db_snap = take_db_snapshot()
        init_db()
        os.environ["A5_PDF_INGEST_TOKEN"] = "test-mgv7-token-1234567890"
        cls.app = create_app()
        cls.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        restore_db_snapshot(getattr(cls, "_db_snap", None))

    def test_01_mgv_load_endpoint_auth_and_events(self):
        client = self.app.test_client()

        # Bloqueia anônimos
        r_unauth = client.post("/api/integration/mgv-load-event", json={"event": "result", "ok": True})
        self.assertEqual(r_unauth.status_code, 401)

        headers = {"X-A5-Ingest-Token": "test-mgv7-token-1234567890"}

        # Evento started (faixa azul discreta)
        r_start = client.post(
            "/api/integration/mgv-load-event",
            headers=headers,
            json={"event": "started", "model": "Prix 5 Plus (V8.6)", "ip": "192.168.1.205", "address": "05"},
        )
        self.assertEqual(r_start.status_code, 200)
        self.assertEqual(r_start.get_json()["event"], "started")

        # Evento result OK (pop-up gigante verde + locução neural)
        r_ok = client.post(
            "/api/integration/mgv-load-event",
            headers=headers,
            json={
                "event": "result",
                "ok": True,
                "model": "Prix 5 Plus (V8.6)",
                "ip": "192.168.1.205",
                "address": "05",
                "duration_s": 3.4,
                "firmware": "86DL",
                "display_message": "TESTE REALIZADO COM SUCESSO",
                "status_code": 3,
                "status_label": "Sucesso na comunicação",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        ann = r_ok.get_json()["announcement"]
        self.assertEqual(ann["type"], "mgv_load")
        self.assertTrue(ann["ok"])
        self.assertIn("IP 205", ann["tts_text"])
        self.assertIn("8 ponto 6", ann["tts_text"])

        # Evento result FALHA
        r_fail = client.post(
            "/api/integration/mgv-load-event",
            headers=headers,
            json={
                "event": "result",
                "ok": False,
                "model": "Prix 6",
                "ip": "192.168.1.207",
                "address": "07",
                "status_code": 4,
                "status_label": "Falha na comunicação",
            },
        )
        self.assertEqual(r_fail.status_code, 200)
        ann_fail = r_fail.get_json()["announcement"]
        self.assertFalse(ann_fail["ok"])
        self.assertTrue(ann_fail["is_urgent"])
        self.assertIn("Falha na carga", ann_fail["tts_text"])

    def test_02_ecb_labels_cover_mgv7_codes(self):
        self.assertEqual(mgv_agent.ECB_LABELS[3], "Sucesso na comunicação")
        self.assertEqual(mgv_agent.ECB_LABELS[4], "Falha na comunicação")
        self.assertEqual(mgv_agent.ECB_LABELS[15], "Necessário atualização de firmware")


if __name__ == "__main__":
    unittest.main()
