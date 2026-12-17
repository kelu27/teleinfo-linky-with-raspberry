#!/usr/bin/python3
# -*- coding: utf-8 -*-
# __author__ = "Luc Charpentier"
# __licence__ = "Apache License 2.0"
"""Lecture complète de la téléinformation Linky (Mode Standard, 9600 bauds 7E1)
et envoi haute-disponibilité vers InfluxDB avec buffer circulaire en RAM.
"""

from __future__ import annotations

from collections import deque
from configparser import ConfigParser
from dataclasses import dataclass
from datetime import datetime
import logging
import math
import os
import pathlib
import signal
import sys
import time
from typing import Callable, Dict, Iterable, List, Optional, Tuple
import urllib.error
import urllib.parse
import urllib.request

try:
    import serial
except ImportError:  # pragma: no cover - permet l'exécution des tests sans pyserial
    serial = None  # type: ignore[assignment]

# Liste complète des clés Mode Standard Monophasé (spécification Enedis-NOI-CPT_54E)
ALL_MEASURE_KEYS = [
    "ADSC", "VTIC", "DATE", "NGTF", "LTARF", "EAST",
    "EASF01", "EASF02", "EASF03", "EASF04", "EASF05",
    "EASF06", "EASF07", "EASF08", "EASF09", "EASF10",
    "EASD01", "EASD02", "EASD03", "EASD04", "EAIT",
    "IRMS1", "URMS1", "PREF", "PCOUP", "SINSTS", "SINSTI",
    "SMAXSN", "SMAXSN-1", "SMAXIN", "SMAXIN-1",
    "CCASN", "CCASN-1", "CCAIN", "CCAIN-1",
    "UMOY1", "STGE", "MSG1", "MSG2", "PRM", "RELAIS", "NTARF",
    "NJOURF", "NJOURF+1", "PJOURF+1", "PPOINTE",
    "DPM1", "FPM1", "DPM2", "FPM2", "DPM3", "FPM3",
]

# Clés à conserver en texte (STGE est converti d'hexadécimal en entier)
STRING_KEYS = frozenset([
    "ADSC", "VTIC", "NGTF", "LTARF", "MSG1", "MSG2", "NTARF",
    "PJOURF+1", "PPOINTE", "DATE", "PRM", "OEM",
])

SERIAL_FALLBACK_CANDIDATES = (
    "/dev/ttyACM0",
    "/dev/ttyACM1",
    "/dev/ttyUSB0",
    "/dev/ttyUSB1",
)

STX = 0x02
ETX = 0x03
EOT = 0x04
MAX_RX_BUFFER_BYTES = 65536
FLUSH_BATCH_FRAMES = 50

CURDIR = pathlib.Path(__file__).resolve().parent
TELEINFO_INI = CURDIR / "teleinfo.ini"
KEYS_FILE = CURDIR / "liste_champs_mode_standard.txt"
DICO_FILE = CURDIR / "liste_fabriquants_linky.txt"


@dataclass(frozen=True)
class TeleinfoConfig:
    serial_port: str
    influxdb_servers: Tuple[str, ...]
    influxdb_port: int
    influxdb_database: str
    log_mode: str = "INFO"
    device: str = "raspberry"
    energymeter: str = "linky"
    verify_checksum: bool = True
    max_buffer_frames: int = 3600


def load_config(ini_path: pathlib.Path = TELEINFO_INI) -> TeleinfoConfig:
    """Charge et valide la configuration depuis teleinfo.ini."""
    if not ini_path.exists():
        raise FileNotFoundError(f"Fichier de configuration introuvable: {ini_path}")

    parser = ConfigParser()
    parser.read(ini_path, encoding="utf-8")
    section = parser["teleinfo"]

    raw_servers = section.get("influxdb_servers", "").strip()
    if not raw_servers:
        raw_servers = section.get("influxdb_server", "localhost").strip()
    servers = tuple(s.strip() for s in raw_servers.split(",") if s.strip())
    if not servers:
        raise ValueError("Aucun serveur InfluxDB configuré dans teleinfo.ini")

    return TeleinfoConfig(
        serial_port=section.get("serial_port", "/dev/ttyACM0").strip(),
        influxdb_servers=servers,
        influxdb_port=int(section.get("influxdb_port", "8086").strip()),
        influxdb_database=section.get("influxdb_database", "teleinfo").strip(),
        log_mode=section.get("log_mode", "INFO").strip().upper(),
        device=section.get("device", "raspberry").strip(),
        energymeter=section.get("energymeter", "linky").strip(),
        verify_checksum=section.getboolean("verify_checksum", fallback=True),
        max_buffer_frames=max(60, section.getint("max_buffer_frames", fallback=3600)),
    )


def load_manufacturers(dico_path: pathlib.Path = DICO_FILE) -> Dict[int, str]:
    """Charge la table des codes fabricants Enedis (liste_fabriquants_linky.txt)."""
    manufacturers: Dict[int, str] = {}
    if not dico_path.exists():
        return manufacturers
    try:
        with open(dico_path, encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                parts = line.split("\t")
                if len(parts) >= 2:
                    try:
                        manufacturers[int(parts[0])] = parts[1].strip()
                    except ValueError:
                        continue
    except OSError as exc:
        logging.warning("Impossible de lire %s: %s", dico_path, exc)
    return manufacturers


def load_allowed_labels(keys_path: pathlib.Path = KEYS_FILE) -> frozenset:
    """Construit l'ensemble des étiquettes TIC autorisées."""
    labels = set(ALL_MEASURE_KEYS)
    if keys_path.exists():
        try:
            with open(keys_path, encoding="utf-8") as handle:
                for raw_line in handle:
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    # Supporte un fichier 1-clé-par-ligne sans polluer avec les descriptions TSV
                    if "\t" not in stripped and " " not in stripped:
                        labels.add(stripped)
        except OSError as exc:
            logging.warning("Fichier de filtrage non lu (%s): %s", keys_path, exc)
    return frozenset(labels)


def verify_standard_checksum(raw_group: bytes) -> bool:
    """Vérifie le checksum TIC Mode Standard (Enedis-NOI-CPT_54E).

    En Mode Standard, la somme S1 porte sur tous les octets depuis le début de
    l'étiquette jusqu'au dernier séparateur <HT> (0x09) INCLUS précédant le checksum :
        Checksum = (S1 & 0x3F) + 0x20
    """
    last_tab = raw_group.rfind(b"\t")
    if last_tab <= 0 or (len(raw_group) - last_tab - 1) != 1:
        return False
    checked_zone = raw_group[: last_tab + 1]
    expected = (sum(checked_zone) & 0x3F) + 0x20
    return raw_group[last_tab + 1] == expected


def parse_date_field(date_value: Optional[str]) -> str:
    """Convertit l'horodate Enedis (format SAAMMJJhhmmss, 13 car.) en ISO 8601."""
    if date_value and len(date_value) == 13:
        try:
            dt = datetime.strptime(date_value[1:], "%y%m%d%H%M%S")
            return dt.isoformat()
        except ValueError as exc:
            logging.warning("Erreur parsing horodate %s: %s", date_value, exc)
    return date_value or ""


def extract_manufacturer(adsc: str, manufacturers: Dict[int, str]) -> str:
    """Extrait le fabricant depuis les 2 premiers chiffres de l'ADSC (ex: 06 -> ITRON)."""
    numero = str(adsc).strip()
    for start, end in ((0, 2), (2, 4)):
        if len(numero) >= end and numero[start:end].isdigit():
            code = int(numero[start:end])
            if code in manufacturers:
                return manufacturers[code]
    return "Unknown"


def compute_cosphi(trame: Dict[str, object]) -> Optional[float]:
    """Calcule le facteur de puissance approximé en garantissant un type float strict."""
    if "IRMS1" not in trame or "URMS1" not in trame or "SINSTS" not in trame:
        return None
    try:
        irms1 = float(trame["IRMS1"])  # type: ignore[arg-type]
        urms1 = float(trame["URMS1"])  # type: ignore[arg-type]
        sinsts = float(trame["SINSTS"])  # type: ignore[arg-type]
        if irms1 > 0.0 and urms1 > 0.0:
            ratio = sinsts / (irms1 * urms1)
            if math.isfinite(ratio):
                return float(ratio)
        return 0.0
    except (TypeError, ValueError, ZeroDivisionError):
        return 0.0


def parse_frame_bytes(
    frame_bytes: bytes,
    allowed_labels: Iterable[str],
    manufacturers: Dict[int, str],
    verify_checksum: bool = True,
) -> Tuple[Dict[str, object], int]:
    """Analyse une trame complète comprise entre <STX> et <ETX>.

    Retourne (trame_dict, checksum_errors_count).
    """
    allowed = set(allowed_labels)
    trame: Dict[str, object] = {}
    checksum_errors = 0

    for raw_segment in frame_bytes.split(b"\n"):
        # Ne jamais strip(' ') car le checksum ASCII peut être 0x20 (' ')
        raw_group = raw_segment.rstrip(b"\r")
        if not raw_group:
            continue

        if verify_checksum and not verify_standard_checksum(raw_group):
            checksum_errors += 1
            logging.debug("Checksum invalide ignoré: %r", raw_group)
            continue

        try:
            line_str = raw_group.decode("ascii", errors="replace")
        except Exception:
            continue

        parts = line_str.split("\t")
        horodate: Optional[str] = None
        if len(parts) == 3:
            key, raw_val = parts[0], parts[1]
        elif len(parts) == 4:
            key, horodate, raw_val = parts[0], parts[1], parts[2]
        else:
            continue

        if key == "DATE":
            raw_val = parse_date_field(horodate)

        if key not in allowed:
            continue

        if key == "STGE":
            try:
                parsed_val: object = int(raw_val, 16)
            except ValueError:
                parsed_val = 0
        elif key in STRING_KEYS:
            parsed_val = raw_val
        else:
            try:
                parsed_val = int(raw_val)
            except ValueError:
                parsed_val = 0

        trame[key] = parsed_val

    if "ADSC" in trame:
        trame["OEM"] = extract_manufacturer(str(trame["ADSC"]), manufacturers)

    cosphi = compute_cosphi(trame)
    if cosphi is not None:
        trame["COSPHI"] = cosphi

    return trame, checksum_errors


def extract_complete_frames(rx_buf: bytearray) -> List[bytes]:
    """Extrait toutes les trames complètes <STX>...<ETX> présentes dans rx_buf."""
    frames: List[bytes] = []

    while True:
        # <EOT> (0x04) interrompt la trame en cours selon Enedis
        stx_idx = rx_buf.find(STX)
        if stx_idx == -1:
            rx_buf.clear()
            break

        if stx_idx > 0:
            del rx_buf[:stx_idx]

        etx_idx = rx_buf.find(ETX, 1)
        eot_idx = rx_buf.find(EOT, 1)
        if eot_idx != -1 and (etx_idx == -1 or eot_idx < etx_idx):
            logging.warning("Interruption de trame <EOT> reçue du compteur, resynchronisation.")
            del rx_buf[: eot_idx + 1]
            continue

        if etx_idx == -1:
            if len(rx_buf) > MAX_RX_BUFFER_BYTES:
                logging.warning("Buffer série saturé sans <ETX>, purge de sécurité.")
                rx_buf.clear()
            break

        # Si un nouveau <STX> est apparu avant <ETX>, on garde la trame la plus récente
        nested_stx = rx_buf.rfind(STX, 1, etx_idx)
        start_payload = (nested_stx + 1) if nested_stx != -1 else 1
        frames.append(bytes(rx_buf[start_payload:etx_idx]))
        del rx_buf[: etx_idx + 1]

    return frames


def _escape_measurement(name: str) -> str:
    return name.replace("\\", "\\\\").replace(",", "\\,").replace(" ", "\\ ")


def _escape_tag(val: str) -> str:
    return (
        val.replace("\\", "\\\\")
        .replace(",", "\\,")
        .replace("=", "\\=")
        .replace(" ", "\\ ")
    )


def format_influx_line_protocol(
    measures: Dict[str, object],
    host_tag: str,
    region_tag: str,
    timestamp_ms: int,
) -> str:
    """Encode un dictionnaire de mesures en Line Protocol InfluxDB 1.8 (précision ms)."""
    tags_part = f"host={_escape_tag(host_tag)},region={_escape_tag(region_tag)}"
    lines: List[str] = []

    for measure, value in measures.items():
        if measure == "timestamp" or value is None:
            continue
        m_esc = _escape_measurement(str(measure))

        if isinstance(value, bool):
            field_str = "true" if value else "false"
        elif isinstance(value, int):
            field_str = f"{value}i"
        elif isinstance(value, float):
            safe_float = value if math.isfinite(value) else 0.0
            field_str = repr(float(safe_float))
        else:
            s_esc = (
                str(value)
                .replace("\\", "\\\\")
                .replace('"', '\\"')
                .replace("\n", "\\n")
                .replace("\r", "\\r")
            )
            field_str = f'"{s_esc}"'

        lines.append(f"{m_esc},{tags_part} value={field_str} {timestamp_ms}")

    return "\n".join(lines)


HttpPoster = Callable[[str, bytes, Dict[str, str], float], Tuple[int, str]]


def _default_http_post(
    url: str,
    body: bytes,
    headers: Dict[str, str],
    timeout_sec: float,
) -> Tuple[int, str]:
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = getattr(resp, "status", resp.getcode())
            text = resp.read().decode("utf-8", errors="replace")
            return int(status), text
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = str(exc)
        return int(exc.code), err_body


class InfluxHAWriter:
    """Client InfluxDB 1.8 haute-disponibilité avec failover multi-serveurs et buffer RAM."""

    def __init__(
        self,
        servers: Tuple[str, ...],
        port: int,
        database: str,
        host_tag: str = "raspberry",
        region_tag: str = "linky",
        max_buffer_frames: int = 3600,
        timeout_sec: float = 3.0,
        http_post: Optional[HttpPoster] = None,
    ) -> None:
        self.servers = servers
        self.port = port
        self.database = database
        self.host_tag = host_tag
        self.region_tag = region_tag
        self.timeout_sec = timeout_sec
        self.buffer: deque[str] = deque(maxlen=max_buffer_frames)
        self.active_idx = 0
        self._db_ensured: set[str] = set()
        self._http_post: HttpPoster = http_post or _default_http_post
        self._last_outage_log = 0.0

    def enqueue_measures(
        self,
        measures: Dict[str, object],
        timestamp_ms: Optional[int] = None,
    ) -> None:
        if not measures:
            return
        ts_ms = timestamp_ms if timestamp_ms is not None else int(time.time() * 1000)
        payload = format_influx_line_protocol(
            measures=measures,
            host_tag=self.host_tag,
            region_tag=self.region_tag,
            timestamp_ms=ts_ms,
        )
        if payload:
            if len(self.buffer) == self.buffer.maxlen:
                logging.warning("Buffer RAM InfluxDB plein (%d trames), écrasement de la plus ancienne.", self.buffer.maxlen)
            self.buffer.append(payload)

    def send_measures(
        self,
        measures: Dict[str, object],
        timestamp_ms: Optional[int] = None,
    ) -> bool:
        self.enqueue_measures(measures, timestamp_ms=timestamp_ms)
        return self.flush()

    def _ensure_database(self, server: str) -> None:
        if server in self._db_ensured:
            return
        query = urllib.parse.urlencode({"q": f'CREATE DATABASE "{self.database}"'})
        url = f"http://{server}:{self.port}/query?{query}"
        status, _ = self._http_post(url, b"", {}, self.timeout_sec)
        if status < 500:
            self._db_ensured.add(server)

    def _post_batch(self, batch_payload: str) -> bool:
        total_servers = len(self.servers)
        query = urllib.parse.urlencode({"db": self.database, "precision": "ms"})
        headers = {"Content-Type": "text/plain; charset=utf-8"}
        payload_bytes = batch_payload.encode("utf-8")

        for offset in range(total_servers):
            idx = (self.active_idx + offset) % total_servers
            server = self.servers[idx]
            write_url = f"http://{server}:{self.port}/write?{query}"
            try:
                self._ensure_database(server)
                status, resp_text = self._http_post(
                    write_url,
                    payload_bytes,
                    headers,
                    self.timeout_sec,
                )
                if status == 204 or (200 <= status < 300):
                    if idx != self.active_idx:
                        logging.info("Bascule HA InfluxDB active sur %s:%d", server, self.port)
                        self.active_idx = idx
                    return True

                # Erreur de schéma 4xx (ex: partial write) : ne pas boucler indéfiniment
                if 400 <= status < 500 and status != 429:
                    logging.warning(
                        "Rejet partiel/schéma InfluxDB (%s:%d, HTTP %d): %s",
                        server,
                        self.port,
                        status,
                        resp_text.strip()[:240],
                    )
                    self.active_idx = idx
                    return True

                logging.warning(
                    "Erreur serveur InfluxDB %s:%d (HTTP %d), essai du suivant...",
                    server,
                    self.port,
                    status,
                )
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                logging.debug("InfluxDB %s:%d injoignable: %s", server, self.port, exc)

        now = time.monotonic()
        if now - self._last_outage_log >= 30.0:
            logging.error(
                "Aucun endpoint InfluxDB joignable (%s) — %d trame(s) conservée(s) en RAM.",
                ",".join(self.servers),
                len(self.buffer),
            )
            self._last_outage_log = now
        return False

    def flush(self) -> bool:
        """Vide le buffer RAM vers InfluxDB par lots chronologiques."""
        while self.buffer:
            batch_count = min(len(self.buffer), FLUSH_BATCH_FRAMES)
            batch_items = [self.buffer[i] for i in range(batch_count)]
            combined = "\n".join(batch_items)
            if not self._post_batch(combined):
                return False
            for _ in range(batch_count):
                self.buffer.popleft()
            if self.buffer:
                logging.info("Rattrapage buffer RAM en cours (%d trames restantes)...", len(self.buffer))
        return True


def resolve_serial_port(preferred_port: str) -> Optional[str]:
    """Retourne le port série disponible (priorité au port configuré, sinon auto-détection)."""
    if os.path.exists(preferred_port):
        return preferred_port
    for candidate in SERIAL_FALLBACK_CANDIDATES:
        if os.path.exists(candidate):
            logging.warning(
                "Port configuré %s absent, bascule automatique sur %s",
                preferred_port,
                candidate,
            )
            return candidate
    return None


def run() -> int:
    if serial is None:
        raise RuntimeError("Le module pyserial est requis (apt install python3-serial).")
    config = load_config(TELEINFO_INI)
    log_level = getattr(logging, config.log_mode, logging.INFO)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(levelname)s - %(message)s",
    )

    logging.info(
        "Démarrage Téléinfo Standard (port=%s, influxdb=%s:%d/%s, buffer=%d trames)",
        config.serial_port,
        ",".join(config.influxdb_servers),
        config.influxdb_port,
        config.influxdb_database,
        config.max_buffer_frames,
    )

    allowed_labels = load_allowed_labels(KEYS_FILE)
    manufacturers = load_manufacturers(DICO_FILE)
    writer = InfluxHAWriter(
        servers=config.influxdb_servers,
        port=config.influxdb_port,
        database=config.influxdb_database,
        host_tag=config.device,
        region_tag=config.energymeter,
        max_buffer_frames=config.max_buffer_frames,
    )

    stop_requested = False

    def _handle_stop(signum: int, _frame: object) -> None:
        nonlocal stop_requested
        logging.info("Signal %d reçu, vidage du buffer RAM et arrêt propre...", signum)
        stop_requested = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    missing_port_logged = False
    while not stop_requested:
        port = resolve_serial_port(config.serial_port)
        if port is None:
            if not missing_port_logged:
                logging.warning(
                    "Dongle USB Téléinfo (%s) non détecté. Attente du branchement...",
                    config.serial_port,
                )
                missing_port_logged = True
            writer.flush()
            time.sleep(5.0)
            continue

        missing_port_logged = False
        rx_buf = bytearray()
        try:
            with serial.Serial(
                port=port,
                baudrate=9600,
                parity=serial.PARITY_EVEN,
                stopbits=serial.STOPBITS_ONE,
                bytesize=serial.SEVENBITS,
                timeout=1.0,
            ) as ser:
                logging.info("Écoute série active sur %s (9600 7E1)", port)
                while not stop_requested:
                    chunk = ser.read(ser.in_waiting or 1)
                    if not chunk:
                        writer.flush()
                        continue

                    rx_buf.extend(chunk)
                    for frame_bytes in extract_complete_frames(rx_buf):
                        trame, ck_errors = parse_frame_bytes(
                            frame_bytes=frame_bytes,
                            allowed_labels=allowed_labels,
                            manufacturers=manufacturers,
                            verify_checksum=config.verify_checksum,
                        )
                        if ck_errors:
                            logging.debug("%d ligne(s) écartée(s) (checksum TIC invalide)", ck_errors)
                        if trame:
                            writer.send_measures(trame)
                            logging.debug("Trame envoyée (%d champs): EAST=%s SINSTS=%s", len(trame), trame.get("EAST"), trame.get("SINSTS"))
        except (serial.SerialException, OSError) as exc:
            if stop_requested:
                break
            logging.error("Perte du port série %s (%s). Reconnexion dans 5 secondes...", port, exc)
            time.sleep(5.0)

    writer.flush()
    logging.info("Arrêt Téléinfo terminé proprement.")
    return 0


if __name__ == "__main__":
    sys.exit(run())
