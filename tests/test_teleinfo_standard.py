#!/usr/bin/python3
# -*- coding: utf-8 -*-
"""Tests unitaires du collecteur Téléinfo Linky Mode Standard HA."""

from __future__ import annotations

import pathlib
import sys
import unittest
from typing import Dict, List, Tuple
import urllib.error

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

import teleinfo_standard as ts  # noqa: E402


def make_std_line(label: str, data: str, horodate: str | None = None) -> bytes:
    """Construit une ligne TIC Mode Standard valide avec son checksum officiel Enedis."""
    if horodate is None:
        body = f"{label}\t{data}\t".encode("ascii")
    else:
        body = f"{label}\t{horodate}\t{data}\t".encode("ascii")
    ck = (sum(body) & 0x3F) + 0x20
    return b"\n" + body + bytes([ck]) + b"\r"


class FakeInfluxTransport:
    """Simule plusieurs serveurs InfluxDB 1.8 pour tester le failover HA et le buffer RAM."""

    def __init__(self) -> None:
        self.server_state: Dict[str, int | Exception] = {}
        self.writes: List[Tuple[str, str]] = []

    def post(self, url: str, body: bytes, headers: Dict[str, str], timeout_sec: float) -> Tuple[int, str]:
        host = url.split("://", 1)[1].split(":", 1)[0]
        behavior = self.server_state.get(host, 204)
        if isinstance(behavior, Exception):
            raise behavior
        if "/query?" in url:
            if behavior >= 500:
                return int(behavior), "server error"
            return 200, '{"results":[{}]}'
        payload_str = body.decode("utf-8")
        if behavior == 204:
            self.writes.append((host, payload_str))
        return int(behavior), ("partial write: field type conflict" if behavior >= 400 else "")


class TeleinfoStandardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.manufacturers = ts.load_manufacturers(REPO_DIR / "liste_fabriquants_linky.txt")
        self.allowed = ts.load_allowed_labels(REPO_DIR / "liste_champs_mode_standard.txt")

    def test_official_enedis_standard_checksum(self) -> None:
        # Exemple officiel Enedis : VTIC\t02\tJ
        self.assertTrue(ts.verify_standard_checksum(b"VTIC\t02\tJ"))
        self.assertFalse(ts.verify_standard_checksum(b"VTIC\t02\tK"))

        # Vérifie le cas critique où le checksum ASCII vaut 0x20 (' ')
        found_space_ck = False
        for idx in range(128):
            raw = make_std_line("MSG1", f"TEST{idx:03d}").strip(b"\r\n")
            if raw[-1] == 0x20:
                found_space_ck = True
                self.assertTrue(ts.verify_standard_checksum(raw))
                break
        self.assertTrue(found_space_ck, "Devrait couvrir un cas de checksum égal à 0x20 (' ')")

    def test_parse_real_linky_frame_and_schema_types(self) -> None:
        frame_payload = b"".join([
            make_std_line("ADSC", "062000000001"),
            make_std_line("VTIC", "02"),
            make_std_line("DATE", "", horodate="H261217201530"),
            make_std_line("NGTF", "      BASE      "),
            make_std_line("LTARF", "      BASE      "),
            make_std_line("EAST", "025614555"),
            make_std_line("IRMS1", "000"),  # Injection solaire -> 0 A !
            make_std_line("URMS1", "236"),
            make_std_line("SINSTS", "00000"),
            make_std_line("STGE", "003AC001"),
            make_std_line("MSG1", "PAS DE MESSAGE  "),
            make_std_line("PRM", "19123456789012"),
            make_std_line("NTARF", "01"),
            make_std_line("PJOURF+1", "00008001 NONUTILE"),
        ])
        # Ajoute une ligne corrompue qui doit être écartée sans perdre la trame
        corrupted = b"\nSMAXSN\tH261217180000\t04250\t!\r"

        trame, errors = ts.parse_frame_bytes(
            frame_bytes=frame_payload + corrupted,
            allowed_labels=self.allowed,
            manufacturers=self.manufacturers,
            verify_checksum=True,
        )
        self.assertEqual(errors, 1)
        self.assertNotIn("SMAXSN", trame)

        # Vérification stricte des types InfluxDB (zéro régression 400 field type conflict)
        self.assertEqual(trame["ADSC"], "062000000001")
        self.assertEqual(trame["OEM"], "ITRON")
        self.assertEqual(trame["DATE"], "2026-12-17T20:15:30")
        self.assertIsInstance(trame["EAST"], int)
        self.assertEqual(trame["EAST"], 25614555)
        self.assertIsInstance(trame["STGE"], int)
        self.assertEqual(trame["STGE"], 0x003AC001)

        # COSPHI doit impérativement être un float (0.0 et jamais int 0 !)
        self.assertIn("COSPHI", trame)
        self.assertIsInstance(trame["COSPHI"], float)
        self.assertEqual(trame["COSPHI"], 0.0)

        lp = ts.format_influx_line_protocol(trame, "raspberry", "linky", 1797538530123)
        self.assertIn("EAST,host=raspberry,region=linky value=25614555i 1797538530123", lp)
        self.assertIn("STGE,host=raspberry,region=linky value=3850241i 1797538530123", lp)
        self.assertIn("COSPHI,host=raspberry,region=linky value=0.0 1797538530123", lp)
        self.assertIn('OEM,host=raspberry,region=linky value="ITRON" 1797538530123', lp)
        self.assertIn('PJOURF+1,host=raspberry,region=linky value="00008001 NONUTILE" 1797538530123', lp)

    def test_stream_framing_with_eot_and_chunked_reads(self) -> None:
        good1 = b"\x02" + make_std_line("ADSC", "062000000001") + make_std_line("EAST", "025614555") + b"\x03"
        aborted = b"\x02" + make_std_line("EAST", "999999999") + b"\x04"
        good2 = b"\x02" + make_std_line("EAST", "025614556") + b"\x03"
        stream = b"garbage" + good1 + aborted + good2

        rx = bytearray()
        extracted: List[bytes] = []
        for b in stream:
            rx.append(b)
            extracted.extend(ts.extract_complete_frames(rx))

        self.assertEqual(len(extracted), 2)
        t1, _ = ts.parse_frame_bytes(extracted[0], self.allowed, self.manufacturers)
        t2, _ = ts.parse_frame_bytes(extracted[1], self.allowed, self.manufacturers)
        self.assertEqual(t1["EAST"], 25614555)
        self.assertEqual(t2["EAST"], 25614556)

    def test_ha_failover_and_ram_ring_buffer_replay(self) -> None:
        fake_http = FakeInfluxTransport()
        writer = ts.InfluxHAWriter(
            servers=("192.168.2.70", "192.168.2.71"),
            port=8086,
            database="teleinfo",
            max_buffer_frames=100,
            http_post=fake_http.post,
        )

        # 1. Serveur primaire (.70) HS -> bascule transparente immédiate sur .71
        fake_http.server_state["192.168.2.70"] = urllib.error.URLError("node1 rebooting")
        fake_http.server_state["192.168.2.71"] = 204
        ok = writer.send_measures({"EAST": 100, "COSPHI": 0.0}, timestamp_ms=1000)
        self.assertTrue(ok)
        self.assertEqual(len(writer.buffer), 0)
        self.assertEqual(fake_http.writes[-1][0], "192.168.2.71")
        self.assertEqual(writer.active_idx, 1)

        # 2. Coupure switch complète (.70 et .71 injoignables) -> mise en buffer RAM
        fake_http.server_state["192.168.2.71"] = TimeoutError("switch down")
        for step in range(3):
            ok = writer.send_measures({"EAST": 101 + step}, timestamp_ms=2000 + step * 1000)
            self.assertFalse(ok)
        self.assertEqual(len(writer.buffer), 3)

        # 3. Retour du réseau sur .70 -> vidage intégral dans l'ordre chronologique
        fake_http.server_state["192.168.2.70"] = 204
        self.assertTrue(writer.flush())
        self.assertEqual(len(writer.buffer), 0)
        replayed_host, replayed_payload = fake_http.writes[-1]
        self.assertEqual(replayed_host, "192.168.2.70")
        self.assertIn("value=101i 2000", replayed_payload)
        self.assertIn("value=102i 3000", replayed_payload)
        self.assertIn("value=103i 4000", replayed_payload)

        # 4. Erreur schéma HTTP 400 (partial write) -> ne bloque pas le buffer en boucle
        fake_http.server_state["192.168.2.70"] = 400
        self.assertTrue(writer.send_measures({"MSG2": "TEST"}, timestamp_ms=5000))
        self.assertEqual(len(writer.buffer), 0)

    def test_config_loads_dual_influx_servers(self) -> None:
        cfg = ts.load_config(REPO_DIR / "teleinfo.ini")
        self.assertEqual(cfg.influxdb_servers, ("192.168.2.70", "192.168.2.71"))
        self.assertEqual(cfg.serial_port, "/dev/ttyACM0")
        self.assertEqual(cfg.influxdb_database, "teleinfo")
        self.assertTrue(cfg.verify_checksum)


if __name__ == "__main__":
    unittest.main()
