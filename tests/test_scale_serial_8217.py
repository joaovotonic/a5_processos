"""Testes automatizados do parser Toledo 8217 (RS-232 @ 2400 bps) e rota de anúncio na TV."""
import os
import sys
import unittest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import agente_serial_8217_tv as agent
from kanban import create_app
from kanban.database import init_db
from kanban.realtime import format_scale_weight_speech
from tests._db_snapshot import restore_db_snapshot, take_db_snapshot


class TestScaleSerial8217(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._db_snap = take_db_snapshot()
        init_db()
        os.environ["A5_PDF_INGEST_TOKEN"] = "test-serial-token-1234567890"
        cls.app = create_app()
        cls.app.config["TESTING"] = True

    @classmethod
    def tearDownClass(cls):
        restore_db_snapshot(getattr(cls, "_db_snap", None))

    def test_01_parse_toledo_p05_weights_and_speech(self):
        r = agent.parse_toledo_frame(b"\x0201250\x03")
        self.assertTrue(r["ok"])
        self.assertEqual(r["status"], "stable")
        self.assertAlmostEqual(r["weight_kg"], 1.250, places=3)
        self.assertEqual(r["weight_formatted"], "1,250 kg")
        self.assertEqual(r["raw_text"], "[STX]01250[ETX]")
        self.assertIn("1 quilo e 250 gramas", r["tts_text"])

        r_zero = agent.parse_toledo_frame(b"\x0200000\x03")
        self.assertTrue(r_zero["ok"])
        self.assertEqual(r_zero["weight_kg"], 0.0)
        self.assertEqual(r_zero["weight_formatted"], "0,000 kg")
        self.assertIn("Balança zerada", r_zero["tts_text"])

        r_g = agent.parse_toledo_frame(b"\x0200450\x03")
        self.assertTrue(r_g["ok"])
        self.assertIn("450 gramas", r_g["tts_text"])

        r_6d = agent.parse_toledo_frame(b"\x02002000\x03")
        self.assertTrue(r_6d["ok"])
        self.assertAlmostEqual(r_6d["weight_kg"], 2.0, places=3)
        self.assertIn("2 quilos.", r_6d["tts_text"])

    def test_02_parse_toledo_decimal_p03_and_special_states(self):
        r_dec = agent.parse_toledo_frame(b"\x0201.355\x03")
        self.assertTrue(r_dec["ok"])
        self.assertAlmostEqual(r_dec["weight_kg"], 1.355, places=3)

        r_p03 = agent.parse_toledo_frame(b"\x02\x29\x30\x20003750000000\r")
        self.assertTrue(r_p03["ok"])
        self.assertAlmostEqual(r_p03["weight_kg"], 3.750, places=3)

        r_multi = agent.parse_toledo_frame(b"\x0200100\x03\x0201500\x03")
        self.assertTrue(r_multi["ok"])
        self.assertAlmostEqual(r_multi["weight_kg"], 1.500, places=3)

        r_inst = agent.parse_toledo_frame(b"\x02IIIII\x03")
        self.assertTrue(r_inst["ok"])
        self.assertEqual(r_inst["status"], "unstable")

        r_neg = agent.parse_toledo_frame(b"\x02NNNNN\x03")
        self.assertTrue(r_neg["ok"])
        self.assertEqual(r_neg["status"], "negative")

        r_over = agent.parse_toledo_frame(b"\x02SSSSS\x03")
        self.assertTrue(r_over["ok"])
        self.assertEqual(r_over["status"], "overload")

    def test_03_parse_timeout_and_framing_noise(self):
        r_empty = agent.parse_toledo_frame(b"")
        self.assertFalse(r_empty["ok"])
        self.assertEqual(r_empty["status"], "timeout")

        r_noise = agent.parse_toledo_frame(b"\xfe\xff\x80\xfc\x90\xab")
        self.assertFalse(r_noise["ok"])
        self.assertEqual(r_noise["status"], "framing_error")

    def test_04_ch340_port_priority(self):
        s_ch340 = agent._score_port("COM4", "USB-SERIAL CH340 (COM4)", "USB VID:PID=1A86:7523")
        s_com1 = agent._score_port("COM1", "Porta de comunicação (COM1)", "ACPI\\PNP0501")
        s_bt = agent._score_port("COM7", "Link Serial Padrão sobre Bluetooth (COM7)", "BTHENUM\\DEV")
        self.assertGreater(s_ch340, s_com1)
        self.assertLess(s_bt, 0)

    def test_05_endpoint_auth_and_tv_announcement(self):
        client = self.app.test_client()

        # Sem token deve retornar 401
        r_unauth = client.post("/api/integration/scale-serial-test", json={"ok": True, "weight_kg": 1.25})
        self.assertEqual(r_unauth.status_code, 401)

        # Com token válido deve retornar 200 com locução natural
        r_ok = client.post(
            "/api/integration/scale-serial-test",
            headers={"X-A5-Ingest-Token": "test-serial-token-1234567890"},
            json={
                "ok": True,
                "status": "stable",
                "weight_kg": 1.25,
                "port": "COM3",
                "baudrate": 2400,
                "raw_text": "[STX]01250[ETX]",
                "test_id": "abc123",
            },
        )
        self.assertEqual(r_ok.status_code, 200)
        body = r_ok.get_json()
        self.assertTrue(body["success"])
        ann = body["announcement"]
        self.assertEqual(ann["type"], "scale_test")
        self.assertEqual(ann["weight_formatted"], "1,250 kg")
        self.assertIn("1 quilo e 250 gramas", ann["tts_text"])

        # Verifica também formatador direto no realtime
        self.assertIn("500 gramas", format_scale_weight_speech(0.5, "stable", True))


if __name__ == "__main__":
    unittest.main()
