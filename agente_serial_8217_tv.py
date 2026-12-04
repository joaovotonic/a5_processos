#!/usr/bin/env python3
"""
Agente Serial RS-232 da TV — A5 Tecnologia (Balança Toledo Prix 8217 @ 2400 bps)
================================================================================
Substitui a abertura manual do Hercules no PC da TV:
  1. Detecta automaticamente o conversor USB-Serial CH340/CH341 espetado no PC da TV.
  2. Fica escutando localmente em http://127.0.0.1:8217 (apenas loopback local).
  3. Quando o técnico aperta a tecla C (ou Ctrl+E) na TV:
     - Abre a porta COM em 2400 bps, 8N1 (sem travar a porta quando ociosa)
     - Envia ENQ (0x05 — igual ao Ctrl+E do Hercules)
     - Lê e decodifica o pacote Toledo (P05/P05A/P05B/P03: STX ... ETX)
     - Envia o resultado autenticado para https://a5painel.cloud/api/integration/scale-serial-test
       para disparar o aviso gigante + locução neural Edge-TTS na TV!

Funciona com `pyserial` OU nativamente no Windows via Win32 ctypes (zero dependências obrigatórias).
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    import winreg  # type: ignore
except ImportError:
    winreg = None

try:
    import serial  # type: ignore
    from serial.tools import list_ports  # type: ignore
except ImportError:
    serial = None
    list_ports = None


def _load_ingest_token() -> str:
    env_tok = (
        os.environ.get("A5_PDF_INGEST_TOKEN")
        or os.environ.get("A5_INTEGRATION_TOKEN")
        or ""
    ).strip()
    if env_tok:
        return env_tok
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt"),
        r"C:\ProgramData\A5-Serial\token.txt",
        os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "A5Processos", "pdf-ingest-token.txt"),
    ]
    for path in candidates:
        try:
            if os.path.isfile(path):
                val = open(path, "r", encoding="utf-8").read().strip()
                if val:
                    return val
        except OSError:
            pass
    return ""


VPS_URL = os.environ.get("A5_VPS_URL", "https://a5painel.cloud").strip().rstrip("/")
INGEST_TOKEN = _load_ingest_token()
FORCED_PORT = os.environ.get("A5_SERIAL_PORT", "").strip().upper()
BAUDRATE = int(os.environ.get("A5_SERIAL_BAUDRATE", "2400") or "2400")
SCALE_MODEL = os.environ.get("A5_SCALE_MODEL", "8217").strip() or "8217"
LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = int(os.environ.get("A5_SERIAL_AGENT_PORT", "8217") or "8217")

ENQ = b"\x05"
STX = 0x02
ETX = 0x03

_SERIAL_LOCK = threading.Lock()
_LAST_PORT_INFO: dict[str, str] = {"port": "", "description": ""}


# =============================================================================
# 1. FORMATADOR DE FALA E PARSER TOLEDO 8217 (P05 / P05A / P05B / P03 / RAW)
# =============================================================================

def format_raw_ascii(raw: bytes) -> str:
    """Formata bytes recebidos no estilo legível do Hercules (ex.: [STX]01250[ETX])."""
    ctrl_names = {
        0x00: "[NUL]", 0x01: "[SOH]", 0x02: "[STX]", 0x03: "[ETX]",
        0x04: "[EOT]", 0x05: "[ENQ]", 0x06: "[ACK]", 0x07: "[BEL]",
        0x0A: "[LF]", 0x0D: "[CR]", 0x15: "[NAK]",
    }
    parts = []
    for b in raw:
        if b in ctrl_names:
            parts.append(ctrl_names[b])
        elif 0x20 <= b <= 0x7E:
            parts.append(chr(b))
        else:
            parts.append(f"[{b:02X}]")
    return "".join(parts)


def format_weight_br(weight_kg: float) -> str:
    return f"{weight_kg:.3f}".replace(".", ",") + " kg"


def format_speech_ptbr(weight_kg: float | None, status: str, ok: bool, model: str = "8217") -> str:
    st = (status or "").strip().lower()
    if not ok:
        if st == "no_port":
            return "Atenção! Conversor USB serial não detectado no computador da TV."
        if st == "framing_error":
            return f"Atenção! Sinal recebido com ruído na balança {model}. Confira a velocidade 2400."
        return f"Atenção! Sem comunicação com a balança {model} na porta serial."
    if st == "unstable":
        return f"Comunicação {model} OK! Peso instável no prato, aguarde estabilizar."
    if st == "overload":
        return f"Comunicação {model} OK! Sobrecarga na balança."
    if st == "negative":
        if weight_kg is not None:
            total_g = abs(int(round(weight_kg * 1000)))
            kg, g = divmod(total_g, 1000)
            if kg and g:
                val = f"menos {kg} {'quilo' if kg == 1 else 'quilos'} e {g} {'grama' if g == 1 else 'gramas'}"
            elif kg:
                val = f"menos {kg} {'quilo' if kg == 1 else 'quilos'}"
            else:
                val = f"menos {g} {'grama' if g == 1 else 'gramas'}"
            return f"Comunicação {model} OK! Peso negativo: {val}."
        return f"Comunicação {model} OK! Peso negativo na balança."
    if st == "raw" or weight_kg is None:
        return f"Comunicação {model} OK! Dados recebidos na porta serial."
    total_g = int(round(weight_kg * 1000))
    if total_g == 0:
        return f"Comunicação {model} OK! Balança zerada, zero quilos."
    neg = "menos " if total_g < 0 else ""
    kg, g = divmod(abs(total_g), 1000)
    if kg and g:
        val = f"{neg}{kg} {'quilo' if kg == 1 else 'quilos'} e {g} {'grama' if g == 1 else 'gramas'}"
    elif kg:
        val = f"{neg}{kg} {'quilo' if kg == 1 else 'quilos'}"
    else:
        val = f"{neg}{g} {'grama' if g == 1 else 'gramas'}"
    return f"Comunicação {model} OK! Peso: {val}."


def parse_toledo_frame(raw: bytes, model: str = "8217") -> dict:
    """
    Decodifica pacotes RS-232 da Toledo Prix 8217 (P05, P05A, P05B, P03, Prt1/Prt2).
    Retorna dict padronizado pronto para o endpoint da Esteira A5 e para a TV.
    """
    raw_hex = " ".join(f"{b:02X}" for b in raw[:40])
    raw_text = format_raw_ascii(raw[:40])

    if not raw:
        return {
            "ok": False,
            "status": "timeout",
            "weight_kg": None,
            "weight_formatted": "",
            "raw_text": "",
            "raw_hex": "",
            "message": "Nenhuma resposta ao comando ENQ (0x05). Verifique cabo RS-232, protocolo P05 e velocidade 2400.",
            "tts_text": format_speech_ptbr(None, "timeout", False, model),
        }

    # Extrair o último frame completo entre STX e ETX (ou após STX), se houver
    frame = raw
    if bytes([STX]) in raw:
        last_stx = raw.rfind(bytes([STX]))
        candidate = raw[last_stx + 1 :]
        if bytes([ETX]) in candidate:
            frame = candidate[: candidate.index(bytes([ETX]))]
        elif b"\r" in candidate:
            frame = candidate[: candidate.index(b"\r")]
        else:
            # Se o último STX ainda está incompleto, tenta o frame anterior completo
            prev_end = raw.rfind(bytes([ETX]), 0, last_stx)
            if prev_end != -1:
                prev_stx = raw.rfind(bytes([STX]), 0, prev_end)
                if prev_stx != -1:
                    frame = raw[prev_stx + 1 : prev_end]
            else:
                frame = candidate

    # Detectar ruído de baud rate / paridade errada (bytes fora de ASCII imprimível/controle esperado)
    non_framing = [b for b in frame if b not in (STX, ETX, 0x0D, 0x0A)]
    if non_framing:
        bad = [b for b in non_framing if b < 0x20 or b > 0x7E]
        if len(bad) / len(non_framing) > 0.35:
            return {
                "ok": False,
                "status": "framing_error",
                "weight_kg": None,
                "weight_formatted": "",
                "raw_text": raw_text,
                "raw_hex": raw_hex,
                "message": "Sinal recebido com ruído. Confira na 8217 se C10=2400 e paridade C09A=d (sem paridade).",
                "tts_text": format_speech_ptbr(None, "framing_error", False, model),
            }

    ascii_clean = "".join(chr(b) for b in frame if 0x20 <= b <= 0x7E).strip()
    upper = ascii_clean.upper()

    # 1) Códigos especiais Toledo P05/P05A: IIIII (instável), NNNNN (negativo), SSSSS (sobrecarga)
    if re.fullmatch(r"I{4,7}", upper):
        return {
            "ok": True,
            "status": "unstable",
            "weight_kg": None,
            "weight_formatted": "INSTÁVEL",
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "COMUNICANDO CERTINHO • PESO INSTÁVEL NO PRATO",
            "tts_text": format_speech_ptbr(None, "unstable", True, model),
        }
    if re.fullmatch(r"N{4,7}", upper):
        return {
            "ok": True,
            "status": "negative",
            "weight_kg": None,
            "weight_formatted": "NEGATIVO",
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "COMUNICANDO CERTINHO • PESO NEGATIVO (VERIFIQUE ZERO/PRATO)",
            "tts_text": format_speech_ptbr(None, "negative", True, model),
        }
    if re.fullmatch(r"S{4,7}", upper):
        return {
            "ok": True,
            "status": "overload",
            "weight_kg": None,
            "weight_formatted": "SOBRECARGA",
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "COMUNICANDO CERTINHO • SOBRECARGA NA BALANÇA",
            "tts_text": format_speech_ptbr(None, "overload", True, model),
        }

    # 2) Número com ponto ou vírgula decimal explícitos (ex.: 01.250, 1,250 kg, -0.500)
    m_dec = re.search(r"([+-])?\s*(\d{1,4})[.,](\d{2,3})", upper)
    if m_dec:
        sign = -1.0 if m_dec.group(1) == "-" else 1.0
        val = sign * float(f"{m_dec.group(2)}.{m_dec.group(3)}")
        st = "negative" if val < 0 else "stable"
        fmt = format_weight_br(val)
        return {
            "ok": True,
            "status": st,
            "weight_kg": round(val, 4),
            "weight_formatted": fmt,
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "COMUNICANDO CERTINHO • BALANÇA ZERADA" if val == 0 else "BALANÇA COMUNICANDO CERTINHO!",
            "tts_text": format_speech_ptbr(val, st, True, model),
        }

    # 3) Toledo P03 (3 bytes de status + 6 dígitos peso + 6 dígitos tara = 12 dígitos seguidos)
    m_p03 = re.search(r"(\d{6})(\d{6})$", upper)
    if m_p03:
        val = int(m_p03.group(1)) / 1000.0
        fmt = format_weight_br(val)
        return {
            "ok": True,
            "status": "stable",
            "weight_kg": round(val, 4),
            "weight_formatted": fmt,
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "COMUNICANDO CERTINHO • BALANÇA ZERADA" if val == 0 else "BALANÇA COMUNICANDO CERTINHO!",
            "tts_text": format_speech_ptbr(val, "stable", True, model),
        }

    # 4) Toledo P05 / P05A padrão (5 ou 6 dígitos inteiros representando gramas, ex.: 01250 -> 1,250 kg)
    m_int = re.fullmatch(r"([+-])?\s*(\d{5,6})", upper)
    if m_int:
        sign = -1.0 if m_int.group(1) == "-" else 1.0
        val = sign * (int(m_int.group(2)) / 1000.0)
        st = "negative" if val < 0 else "stable"
        fmt = format_weight_br(val)
        return {
            "ok": True,
            "status": st,
            "weight_kg": round(val, 4),
            "weight_formatted": fmt,
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "COMUNICANDO CERTINHO • BALANÇA ZERADA" if val == 0 else "BALANÇA COMUNICANDO CERTINHO!",
            "tts_text": format_speech_ptbr(val, st, True, model),
        }

    # 5) Fallback: qualquer resposta ASCII legível (outro protocolo de balança)
    if len(ascii_clean) >= 2:
        return {
            "ok": True,
            "status": "raw",
            "weight_kg": None,
            "weight_formatted": ascii_clean[:24],
            "raw_text": raw_text,
            "raw_hex": raw_hex,
            "message": "BALANÇA COMUNICANDO CERTINHO! (DADOS RECEBIDOS NA SERIAL)",
            "tts_text": format_speech_ptbr(None, "raw", True, model),
        }

    return {
        "ok": False,
        "status": "framing_error",
        "weight_kg": None,
        "weight_formatted": "",
        "raw_text": raw_text,
        "raw_hex": raw_hex,
        "message": "Resposta incompleta ou ruído na serial. Confira cabo RS-232 e velocidade 2400.",
        "tts_text": format_speech_ptbr(None, "framing_error", False, model),
    }


# =============================================================================
# 2. DETECÇÃO AUTOMÁTICA DO CONVERSOR CH340 + LEITURA SERIAL (pyserial OU Win32)
# =============================================================================

def _score_port(port_name: str, desc: str, hwid: str) -> int:
    text = f"{port_name} {desc} {hwid}".upper()
    if "BLUETOOTH" in text or "BTHENUM" in text:
        return -100
    if "1A86" in text or "CH340" in text or "CH341" in text:
        return 100
    if any(k in text for k in ("USB-SERIAL", "USB SERIAL", "FTDI", "CP210", "PL2303", "PROLIFIC", "USBSER", "USB\\VID")):
        return 70
    if port_name.upper().startswith("COM"):
        return 20
    return 0


def list_serial_candidates() -> list[dict[str, str]]:
    found: list[tuple[int, dict[str, str]]] = []
    seen: set[str] = set()

    if list_ports is not None:
        try:
            for p in list_ports.comports():
                dev = (p.device or "").upper()
                if not dev or dev in seen:
                    continue
                seen.add(dev)
                desc = str(p.description or "")
                hwid = str(p.hwid or "")
                score = _score_port(dev, desc, hwid)
                if score > 0:
                    found.append((score, {"port": dev, "description": desc or dev, "hwid": hwid}))
        except Exception:
            pass

    if not found and winreg is not None:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as key:
                idx = 0
                while True:
                    try:
                        name, val, _ = winreg.EnumValue(key, idx)
                        idx += 1
                    except OSError:
                        break
                    dev = str(val or "").upper()
                    if not dev or dev in seen:
                        continue
                    seen.add(dev)
                    score = _score_port(dev, str(name), str(name))
                    if score > 0:
                        found.append((score, {"port": dev, "description": str(name), "hwid": str(name)}))
        except Exception:
            pass

    found.sort(key=lambda item: (-item[0], item[1]["port"]))
    return [item[1] for item in found]


def detect_serial_port() -> dict[str, str]:
    if FORCED_PORT:
        return {"port": FORCED_PORT, "description": f"Porta fixa ({FORCED_PORT})"}
    cands = list_serial_candidates()
    if cands:
        _LAST_PORT_INFO["port"] = cands[0]["port"]
        _LAST_PORT_INFO["description"] = cands[0]["description"]
        return cands[0]
    _LAST_PORT_INFO["port"] = ""
    _LAST_PORT_INFO["description"] = ""
    return {"port": "", "description": ""}


# Fallback nativo Win32 ctypes (caso pyserial não esteja instalado)
class _DCB(ctypes.Structure):
    _fields_ = [
        ("DCBlength", wt.DWORD),
        ("BaudRate", wt.DWORD),
        ("fBits", wt.DWORD),
        ("wReserved", wt.WORD),
        ("XonLim", wt.WORD),
        ("XoffLim", wt.WORD),
        ("ByteSize", wt.BYTE),
        ("Parity", wt.BYTE),
        ("StopBits", wt.BYTE),
        ("XonChar", ctypes.c_char),
        ("XoffChar", ctypes.c_char),
        ("ErrorChar", ctypes.c_char),
        ("EofChar", ctypes.c_char),
        ("EvtChar", ctypes.c_char),
        ("wReserved1", wt.WORD),
    ]


class _COMMTIMEOUTS(ctypes.Structure):
    _fields_ = [
        ("ReadIntervalTimeout", wt.DWORD),
        ("ReadTotalTimeoutMultiplier", wt.DWORD),
        ("ReadTotalTimeoutConstant", wt.DWORD),
        ("WriteTotalTimeoutMultiplier", wt.DWORD),
        ("WriteTotalTimeoutConstant", wt.DWORD),
    ]


def _win32_query_enq(port: str, baudrate: int, read_window_s: float = 0.85) -> bytes:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    GENERIC_READ = 0x80000000
    GENERIC_WRITE = 0x40000000
    OPEN_EXISTING = 3
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
    PURGE_ALL = 0x000F

    kernel32.CreateFileW.restype = wt.HANDLE
    kernel32.CreateFileW.argtypes = [
        wt.LPCWSTR, wt.DWORD, wt.DWORD, wt.LPVOID, wt.DWORD, wt.DWORD, wt.HANDLE
    ]

    path = f"\\\\.\\{port}"
    handle = kernel32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_EXISTING, 0, None)
    if handle == INVALID_HANDLE_VALUE or not handle:
        err = ctypes.get_last_error()
        raise OSError(f"Falha ao abrir {port} (WinError {err})")

    try:
        kernel32.SetupComm(handle, 4096, 4096)
        dcb = _DCB()
        dcb.DCBlength = ctypes.sizeof(_DCB)
        if not kernel32.GetCommState(handle, ctypes.byref(dcb)):
            raise OSError(f"GetCommState falhou em {port}")
        dcb.BaudRate = int(baudrate)
        dcb.ByteSize = 8
        dcb.Parity = 0      # NOPARITY
        dcb.StopBits = 0    # ONESTOPBIT
        dcb.fBits = 0x0001  # fBinary = 1, sem controle de fluxo DTR/RTS/XON
        if not kernel32.SetCommState(handle, ctypes.byref(dcb)):
            raise OSError(f"SetCommState falhou em {port}")

        timeouts = _COMMTIMEOUTS(
            ReadIntervalTimeout=40,
            ReadTotalTimeoutMultiplier=10,
            ReadTotalTimeoutConstant=120,
            WriteTotalTimeoutMultiplier=10,
            WriteTotalTimeoutConstant=300,
        )
        kernel32.SetCommTimeouts(handle, ctypes.byref(timeouts))

        buf_all = bytearray()
        for attempt in range(2):
            kernel32.PurgeComm(handle, PURGE_ALL)
            written = wt.DWORD(0)
            kernel32.WriteFile(handle, ENQ, len(ENQ), ctypes.byref(written), None)
            deadline = time.monotonic() + read_window_s
            read_buf = ctypes.create_string_buffer(128)
            while time.monotonic() < deadline:
                nread = wt.DWORD(0)
                ok_r = kernel32.ReadFile(handle, read_buf, 128, ctypes.byref(nread), None)
                if ok_r and nread.value > 0:
                    buf_all.extend(read_buf.raw[: nread.value])
                    if bytes([ETX]) in buf_all or b"\r" in buf_all or b"\n" in buf_all:
                        break
                else:
                    time.sleep(0.03)
            if buf_all:
                break
            if attempt == 0:
                time.sleep(0.15)
        return bytes(buf_all)
    finally:
        kernel32.CloseHandle(handle)


def _pyserial_query_enq(port: str, baudrate: int, read_window_s: float = 0.85) -> bytes:
    ser = serial.Serial(
        port=port,
        baudrate=int(baudrate),
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0.12,
        write_timeout=0.5,
        xonxoff=False,
        rtscts=False,
        dsrdtr=False,
    )
    try:
        buf_all = bytearray()
        for attempt in range(2):
            ser.reset_input_buffer()
            ser.reset_output_buffer()
            ser.write(ENQ)
            ser.flush()
            deadline = time.monotonic() + read_window_s
            while time.monotonic() < deadline:
                chunk = ser.read(64)
                if chunk:
                    buf_all.extend(chunk)
                    if bytes([ETX]) in buf_all or b"\r" in buf_all or b"\n" in buf_all:
                        break
                else:
                    time.sleep(0.02)
            if buf_all:
                break
            if attempt == 0:
                time.sleep(0.15)
        return bytes(buf_all)
    finally:
        ser.close()


def read_scale_8217(push_to_vps: bool = True) -> dict:
    with _SERIAL_LOCK:
        test_id = uuid.uuid4().hex[:16]
        info = detect_serial_port()
        port = info.get("port", "")

        if not port:
            result = {
                "ok": False,
                "status": "no_port",
                "model": SCALE_MODEL,
                "port": "",
                "baudrate": BAUDRATE,
                "weight_kg": None,
                "weight_formatted": "",
                "raw_text": "",
                "raw_hex": "",
                "message": "Conversor USB-Serial (CH340) não encontrado. Verifique se está conectado na USB do PC da TV.",
                "tts_text": format_speech_ptbr(None, "no_port", False, SCALE_MODEL),
                "test_id": test_id,
                "announced_via_vps": False,
            }
        else:
            try:
                if serial is not None:
                    raw = _pyserial_query_enq(port, BAUDRATE)
                else:
                    raw = _win32_query_enq(port, BAUDRATE)
                parsed = parse_toledo_frame(raw, model=SCALE_MODEL)
            except Exception as exc:
                parsed = {
                    "ok": False,
                    "status": "port_error",
                    "weight_kg": None,
                    "weight_formatted": "",
                    "raw_text": "",
                    "raw_hex": "",
                    "message": f"Erro ao abrir {port}: {exc}",
                    "tts_text": format_speech_ptbr(None, "timeout", False, SCALE_MODEL),
                }

            result = {
                **parsed,
                "model": SCALE_MODEL,
                "port": port,
                "port_description": info.get("description", ""),
                "baudrate": BAUDRATE,
                "test_id": test_id,
                "announced_via_vps": False,
            }

        if push_to_vps and VPS_URL and INGEST_TOKEN:
            result["announced_via_vps"] = _post_result_to_vps(result)

        return result


def _post_result_to_vps(result: dict) -> bool:
    url = f"{VPS_URL}/api/integration/scale-serial-test"
    body = json.dumps(result).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-A5-Ingest-Token": INGEST_TOKEN,
            "User-Agent": "A5-Serial-8217-Agent/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        print(f"[AVISO] Falha ao enviar para VPS ({url}): {exc}", flush=True)
        return False


# =============================================================================
# 3. MICRO-SERVIDOR HTTP LOCAL (127.0.0.1:8217) PARA O NAVEGADOR DA TV
# =============================================================================

class ScaleAgentHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args) -> None:
        return  # silencioso em produção

    def _send_cors_headers(self) -> None:
        origin = (self.headers.get("Origin") or "").strip()
        allowed = (
            origin == "https://a5painel.cloud"
            or origin.startswith("http://127.0.0.1")
            or origin.startswith("http://localhost")
        )
        self.send_header("Access-Control-Allow-Origin", origin if allowed else "https://a5painel.cloud")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Cache-Control", "no-store")

    def _send_json(self, code: int, data: dict) -> None:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self._send_cors_headers()
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/status":
            info = detect_serial_port()
            self._send_json(200, {
                "ok": True,
                "agent": "a5-serial-8217",
                "model": SCALE_MODEL,
                "port": info.get("port", ""),
                "description": info.get("description", ""),
                "baudrate": BAUDRATE,
                "backend": "pyserial" if serial is not None else "win32-ctypes",
                "ports_found": list_serial_candidates(),
            })
            return
        if path == "/read":
            self._send_json(200, read_scale_8217(push_to_vps=True))
            return
        self._send_json(404, {"ok": False, "error": "Rota não encontrada"})

    def do_POST(self) -> None:
        path = self.path.split("?", 1)[0]
        if path == "/read":
            self._send_json(200, read_scale_8217(push_to_vps=True))
            return
        self._send_json(404, {"ok": False, "error": "Rota não encontrada"})


def main() -> int:
    if "--test" in sys.argv:
        push = "--no-vps" not in sys.argv
        res = read_scale_8217(push_to_vps=push)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    if "--ports" in sys.argv:
        print(json.dumps(list_serial_candidates(), ensure_ascii=False, indent=2))
        return 0

    info = detect_serial_port()
    print(
        f"[A5 Serial 8217] Escutando em http://{LISTEN_HOST}:{LISTEN_PORT} | "
        f"Porta: {info.get('port') or 'Aguardando CH340'} @ {BAUDRATE} 8N1 | "
        f"Backend: {'pyserial' if serial is not None else 'win32-ctypes'}",
        flush=True,
    )
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ScaleAgentHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
