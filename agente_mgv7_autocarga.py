#!/usr/bin/env python3
"""
Agente de Carga Automática MGV 7 -> TV da Oficina (A5 Tecnologia)
=================================================================
Roda silenciosamente no PC que hospeda o MGV 7 (SQL_MGV7 / LOJA_0001):
  1. Lê automaticamente as balanças ativas cadastradas em LOJA_0001.tbBalanca
     (1 IP fixo + endereço por modelo/versão: Prix 4 Uno, Due, Prix 5 Plus, Prix 6/6i).
  2. Monitora a porta TCP 9000 de cada IP a cada 2,5s em paralelo.
  3. Assim que uma balança é espetada na rede (offline -> online):
     - Avisa a TV discretamente no topo ("Detectada na rede! Enviando carga...")
     - Enfileira a carga oficial no MGV 7 (Item 1 + Mensagem de Visor + Config)
       para o serviço oficial `srvControle` transmitir via protocolo Toledo
     - Acompanha o resultado real no banco (`ECB_CODIGO = 3` Sucesso / `4` Falha)
     - Dispara o pop-up gigante + voz neural Edge-TTS na TV via VPS!
  4. Também detecta cargas manuais enviadas pela tela do MGV 7 e avisa na TV.
  5. 100% resiliente a desligamento/hibernação do notebook: ao ligar/voltar à rede,
     retoma automaticamente.

Zero dependências externas (usa stdlib Python + sqlcmd do próprio SQL Server MGV 7).
"""
from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler

SQL_INSTANCE = os.environ.get("A5_MGV7_SQL_INSTANCE", r".\SQL_MGV7").strip()
SQL_DB = os.environ.get("A5_MGV7_DB", "LOJA_0001").strip()
VPS_URL = os.environ.get("A5_VPS_URL", "https://a5painel.cloud").strip().rstrip("/")
POLL_INTERVAL_S = float(os.environ.get("A5_MGV7_POLL_S", "2.5") or "2.5")
TCP_TIMEOUT_S = float(os.environ.get("A5_MGV7_TCP_TIMEOUT_S", "0.45") or "0.45")
OFFLINE_RESET_SCANS = int(os.environ.get("A5_MGV7_OFFLINE_SCANS", "3") or "3")
LOAD_TIMEOUT_S = float(os.environ.get("A5_MGV7_LOAD_TIMEOUT_S", "75.0") or "75.0")
DISPLAY_MSG_DEFAULT = os.environ.get("A5_MGV7_DISPLAY_MSG", "TESTE REALIZADO COM SUCESSO").strip()

LOG_DIR = os.environ.get("A5_MGV7_LOG_DIR", r"C:\ProgramData\A5-MGV7")
os.makedirs(LOG_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOG_DIR, "agente_mgv7.log")

logger = logging.getLogger("a5.mgv7_autocarga")
logger.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s [MGV7-AUTO] %(levelname)s %(message)s")
_fh = RotatingFileHandler(LOG_FILE, maxBytes=2 * 1024 * 1024, backupCount=2, encoding="utf-8")
_fh.setFormatter(_fmt)
logger.addHandler(_fh)
if sys.stdout and hasattr(sys.stdout, "write"):
    _sh = logging.StreamHandler(sys.stdout)
    _sh.setFormatter(_fmt)
    logger.addHandler(_sh)


ECB_LABELS = {
    1: "Comunicação pendente",
    2: "Comunicando...",
    3: "Sucesso na comunicação",
    4: "Falha na comunicação",
    5: "Preparando informações...",
    6: "Salvando informações recebidas...",
    7: "Balança desativada",
    8: "Comunicação cancelada",
    9: "Sucesso na verificação do estado",
    10: "Falha na verificação do estado",
    11: "Sucesso na recepção",
    12: "Falha na recepção",
    14: "Verificando balança...",
    15: "Necessário atualização de firmware",
}

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0


def load_ingest_token() -> str:
    env_tok = (
        os.environ.get("A5_PDF_INGEST_TOKEN")
        or os.environ.get("A5_INTEGRATION_TOKEN")
        or ""
    ).strip()
    if env_tok:
        return env_tok
    candidates = [
        os.path.join(LOG_DIR, "token.txt"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "token.txt"),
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


def run_sql_tsv(query: str, timeout: float = 12.0) -> list[list[str]]:
    """Executa consulta no SQL Server local via sqlcmd retornando linhas separadas por TAB."""
    cmd = [
        "sqlcmd",
        "-S", SQL_INSTANCE,
        "-d", SQL_DB,
        "-E",
        "-h", "-1",
        "-W",
        "-s", "\t",
        "-f", "65001",
        "-Q", f"SET NOCOUNT ON; {query}",
    ]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        timeout=timeout,
        creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"sqlcmd falhou (rc={proc.returncode}): {err[:250]}")
    out = (proc.stdout or b"").decode("utf-8", errors="replace")
    rows: list[list[str]] = []
    for raw_line in out.splitlines():
        line = raw_line.strip("\r\n")
        if not line.strip():
            continue
        rows.append([col.strip() for col in line.split("\t")])
    return rows


def fetch_active_scales() -> list[dict]:
    """Lê todas as balanças ativas com IP configurado em LOJA_0001.tbBalanca."""
    rows = run_sql_tsv(
        "SELECT b.BAL_CODIGO, t.TPB_NOME, b.BAL_ENDERECO_IP, COALESCE(b.BAL_PORTA_COMUNICACAO, 9000), "
        "COALESCE(b.BAL_VERSAO, ''), COALESCE(b.BAL_OBSERVACAO, '') "
        "FROM tbBalanca b JOIN tbTipoBalanca t ON b.TPB_CODIGO = t.TPB_CODIGO "
        "WHERE b.BAL_ATIVA = 1 AND NULLIF(LTRIM(RTRIM(b.BAL_ENDERECO_IP)), '') IS NOT NULL "
        "ORDER BY b.BAL_CODIGO"
    )
    scales: list[dict] = []
    for r in rows:
        if len(r) < 4 or not r[0].isdigit():
            continue
        ip = r[2].strip()
        if not re.fullmatch(r"\d{1,3}(?:\.\d{1,3}){3}", ip):
            continue
        scales.append({
            "bal_codigo": int(r[0]),
            "model": r[1].strip(),
            "ip": ip,
            "port": int(r[3]) if r[3].isdigit() else 9000,
            "firmware": r[4].strip() if len(r) > 4 else "",
            "obs": r[5].strip() if len(r) > 5 else "",
        })
    return scales


def fetch_display_message() -> str:
    try:
        rows = run_sql_tsv(
            "SELECT TOP 1 LMS_DESCRICAO FROM tbLinhasMensagem WHERE MSG_CODIGO = 1 AND LMS_ATIVADO = 1 ORDER BY LMS_NUM_LINHA"
        )
        if rows and rows[0] and rows[0][0]:
            return rows[0][0].strip()
    except Exception:
        pass
    return DISPLAY_MSG_DEFAULT


def get_max_cco_codigo() -> int:
    rows = run_sql_tsv("SELECT COALESCE(MAX(CCO_CODIGO), 0) FROM tbCfgComunicacao")
    if rows and rows[0] and rows[0][0].isdigit():
        return int(rows[0][0])
    return 0


def probe_tcp_port(ip: str, port: int, timeout: float = TCP_TIMEOUT_S) -> bool:
    """Verifica se a balança está respondendo na porta TCP (padrão 9000)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect((ip, int(port)))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def enqueue_mgv7_load(bal_codigo: int) -> int:
    """
    Enfileira carga oficial no MGV 7 com todas as 15 opções padrão (idêntico à tela do MGV 7)
    para o serviço `srvControle` transmitir em ~4s (apenas Item 1 + Mensagem de Visor).
    Retorna o CCO_CODIGO criado.
    """
    sql = (
        "INSERT INTO tbCfgComunicacao "
        "(CCO_TIPO, CCO_OPC_COMUNICACAO, CCO_PROGRAMA, CCO_DATA, CCO_SIMULTANEIDADE, "
        "CCO_NUM_TENTATIVAS, CCO_AGENDAMENTO, CCO_SOLICITANTE, CCO_PORTA_SERIAL, CCO_VERSAO) "
        "VALUES (1, 3, 'MGV7', GETDATE(), 0, 5, 0, 'A5-AUTOCARGA', 0, ''); "
        "DECLARE @cco INT = SCOPE_IDENTITY(); "
        f"INSERT INTO tbCfgComunicacaoBal (CCO_CODIGO, BAL_CODIGO, ECB_CODIGO, CCB_TENTATIVA, CCB_PERC_PROGRESSO, CCB_TEMPOTRANSMISSAO) "
        f"VALUES (@cco, {int(bal_codigo)}, 1, 0, 0, 0); "
        "INSERT INTO tbOpcoesComunicacao (TPD_CODIGO, OPC_VALOR, CCO_CODIGO) "
        "VALUES (26,1,@cco),(3,1,@cco),(14,1,@cco),(13,1,@cco),(12,1,@cco),"
        "(4,1,@cco),(5,1,@cco),(6,1,@cco),(7,1,@cco),(8,1,@cco),"
        "(9,1,@cco),(10,1,@cco),(11,1,@cco),(16,1,@cco),(27,1,@cco); "
        "INSERT INTO tbFilaComunicacao (CCO_CODIGO, ECO_CODIGO, FLC_DATA, AGN_CODIGO) VALUES (@cco, 1, GETDATE(), NULL); "
        "SELECT @cco;"
    )
    rows = run_sql_tsv(sql)
    for r in rows:
        if r and r[0].isdigit():
            return int(r[0])
    raise RuntimeError("Não foi possível obter CCO_CODIGO ao enfileirar carga no MGV 7.")


def wait_for_load_completion(cco_codigo: int, bal_codigo: int, timeout_s: float = LOAD_TIMEOUT_S) -> dict:
    """Aguarda `srvControle` concluir a carga e retorna status detalhado + tempo + firmware."""
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    last_eco = 1
    last_ecb = 1
    firmware = ""

    while time.monotonic() < deadline:
        try:
            rows = run_sql_tsv(
                f"SELECT f.ECO_CODIGO, b.ECB_CODIGO, COALESCE(b.CCB_TEMPOTRANSMISSAO, 0), "
                f"COALESCE(bal.BAL_VERSAO, ''), COALESCE(b.CCB_DADOS_DMP, '') "
                f"FROM tbFilaComunicacao f "
                f"JOIN tbCfgComunicacaoBal b ON f.CCO_CODIGO = b.CCO_CODIGO AND b.BAL_CODIGO = {int(bal_codigo)} "
                f"JOIN tbBalanca bal ON bal.BAL_CODIGO = b.BAL_CODIGO "
                f"WHERE f.CCO_CODIGO = {int(cco_codigo)}"
            )
            if rows and len(rows[0]) >= 3:
                eco = int(rows[0][0]) if rows[0][0].isdigit() else 1
                ecb = int(rows[0][1]) if rows[0][1].isdigit() else 1
                tempo = int(rows[0][2]) if rows[0][2].isdigit() else 0
                fw_col = rows[0][3] if len(rows[0]) > 3 else ""
                dmp_raw = rows[0][4] if len(rows[0]) > 4 else ""
                if fw_col:
                    firmware = fw_col
                elif dmp_raw:
                    m_fw = re.search(r'"VersaoBalanca"\s*:\s*"([^"]+)"', dmp_raw)
                    if m_fw:
                        firmware = m_fw.group(1)

                last_eco, last_ecb = eco, ecb
                # Estados finais na fila e na balança
                if eco not in (1, 2) and ecb not in (1, 2, 5, 6, 14):
                    elapsed = round(time.monotonic() - t0, 1)
                    dur = float(tempo) if tempo > 0 else elapsed
                    ok = (ecb == 3) or (eco == 3 and ecb in (3, 9))
                    return {
                        "ok": ok,
                        "eco": eco,
                        "ecb": ecb,
                        "status_label": ECB_LABELS.get(ecb, f"Código {ecb}"),
                        "duration_s": round(dur, 1),
                        "firmware": firmware,
                    }
        except Exception as exc:
            logger.warning("Erro ao consultar status CCO=%s: %s", cco_codigo, exc)
        time.sleep(1.0)

    return {
        "ok": False,
        "eco": last_eco,
        "ecb": last_ecb,
        "status_label": f"Tempo esgotado ({ECB_LABELS.get(last_ecb, last_ecb)})",
        "duration_s": round(time.monotonic() - t0, 1),
        "firmware": firmware,
    }


def notify_tv(token: str, payload: dict) -> bool:
    if not VPS_URL or not token:
        logger.warning("VPS_URL ou token ausente — notificação ignorada.")
        return False
    url = f"{VPS_URL}/api/integration/mgv-load-event"
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-A5-Ingest-Token": token,
            "User-Agent": "A5-MGV7-AutoCarga/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return 200 <= resp.status < 300
    except Exception as exc:
        logger.warning("Falha ao notificar TV (%s): %s", url, exc)
        return False


def poll_manual_mgv_loads(last_seen_cco: int, scales_by_id: dict[int, dict], token: str, display_msg: str) -> int:
    """Também notifica a TV se alguém disparar uma carga manual diretamente pela interface do MGV 7."""
    rows = run_sql_tsv(
        f"SELECT c.CCO_CODIGO, b.BAL_CODIGO, f.ECO_CODIGO, b.ECB_CODIGO, COALESCE(b.CCB_TEMPOTRANSMISSAO, 0), "
        f"COALESCE(bal.BAL_VERSAO, ''), COALESCE(c.CCO_SOLICITANTE, '') "
        f"FROM tbCfgComunicacao c "
        f"JOIN tbFilaComunicacao f ON f.CCO_CODIGO = c.CCO_CODIGO "
        f"JOIN tbCfgComunicacaoBal b ON b.CCO_CODIGO = c.CCO_CODIGO "
        f"JOIN tbBalanca bal ON bal.BAL_CODIGO = b.BAL_CODIGO "
        f"WHERE c.CCO_CODIGO > {int(last_seen_cco)} AND c.CCO_TIPO = 1 "
        f"AND f.ECO_CODIGO IN (3, 4) AND b.ECB_CODIGO IN (3, 4, 15) "
        f"ORDER BY c.CCO_CODIGO ASC"
    )
    new_max = last_seen_cco
    for r in rows:
        if len(r) < 7 or not r[0].isdigit() or not r[1].isdigit():
            continue
        cco = int(r[0])
        bal_id = int(r[1])
        ecb = int(r[3]) if r[3].isdigit() else 4
        dur = int(r[4]) if r[4].isdigit() else 0
        fw = r[5]
        sol = r[6]
        if cco > new_max:
            new_max = cco
        if sol == "A5-AUTOCARGA":
            continue
        sc = scales_by_id.get(bal_id)
        if not sc:
            continue
        ok = (ecb == 3)
        logger.info("Carga manual MGV 7 detectada: CCO=%d BAL=%02d (%s) ok=%s", cco, bal_id, sc["model"], ok)
        notify_tv(token, {
            "event": "result",
            "ok": ok,
            "model": sc["model"],
            "ip": sc["ip"],
            "address": f"{bal_id:02d}",
            "port": sc["port"],
            "duration_s": dur if dur > 0 else None,
            "firmware": fw or sc.get("firmware", ""),
            "display_message": display_msg,
            "status_code": ecb,
            "status_label": ECB_LABELS.get(ecb, f"Código {ecb}"),
        })
    return new_max


def main() -> int:
    if "--list" in sys.argv:
        print(json.dumps(fetch_active_scales(), ensure_ascii=False, indent=2))
        return 0

    token = load_ingest_token()
    logger.info(
        "Iniciando Agente Auto-Carga MGV 7 | SQL=%s (%s) | VPS=%s | Token=%s",
        SQL_INSTANCE, SQL_DB, VPS_URL, "OK" if token else "AUSENTE",
    )

    scales: list[dict] = []
    scales_by_id: dict[int, dict] = {}
    display_msg = DISPLAY_MSG_DEFAULT
    last_refresh = 0.0
    last_seen_cco = 0
    # Estado por BAL_CODIGO: {"loaded": bool, "offline_streak": int}
    state: dict[int, dict] = {}

    while True:
        try:
            now = time.monotonic()
            if not scales or (now - last_refresh) >= 30.0:
                scales = fetch_active_scales()
                scales_by_id = {s["bal_codigo"]: s for s in scales}
                display_msg = fetch_display_message()
                if last_seen_cco == 0:
                    last_seen_cco = get_max_cco_codigo()
                if last_refresh == 0.0:
                    logger.info(
                        "Monitorando %d balança(s) cadastrada(s) em %s: %s",
                        len(scales),
                        SQL_DB,
                        ", ".join(f"{s['bal_codigo']:02d}={s['ip']}({s['model']})" for s in scales),
                    )
                last_refresh = now

            if not scales:
                time.sleep(5.0)
                continue

            # Sonda porta 9000 de todas as balanças em paralelo (~0.45s total!)
            online_map: dict[int, bool] = {}
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, max(1, len(scales)))) as pool:
                futs = {pool.submit(probe_tcp_port, s["ip"], s["port"]): s["bal_codigo"] for s in scales}
                for fut, bal_id in futs.items():
                    try:
                        online_map[bal_id] = bool(fut.result())
                    except Exception:
                        online_map[bal_id] = False

            for sc in scales:
                bal_id = sc["bal_codigo"]
                st = state.setdefault(bal_id, {"loaded": False, "offline_streak": OFFLINE_RESET_SCANS})
                is_up = online_map.get(bal_id, False)

                if not is_up:
                    st["offline_streak"] = min(OFFLINE_RESET_SCANS + 1, st["offline_streak"] + 1)
                    if st["loaded"] and st["offline_streak"] >= OFFLINE_RESET_SCANS:
                        st["loaded"] = False
                        logger.info("Balança %02d (%s - %s) desconectada — pronta para o próximo teste.", bal_id, sc["model"], sc["ip"])
                    continue

                # Está online na porta 9000!
                st["offline_streak"] = 0
                if st["loaded"]:
                    continue

                # Transição offline -> online detectada! Aguarda 1.5s para estabilizar pilha de rede da balança
                logger.info("Balança %02d (%s) detectada em %s:%d! Aguardando estabilizar...", bal_id, sc["model"], sc["ip"], sc["port"])
                time.sleep(1.5)
                if not probe_tcp_port(sc["ip"], sc["port"], timeout=0.8):
                    logger.info("Balança %02d (%s) saiu antes de iniciar carga.", bal_id, sc["ip"])
                    continue

                # Notifica início na faixa superior da TV
                notify_tv(token, {
                    "event": "started",
                    "model": sc["model"],
                    "ip": sc["ip"],
                    "address": f"{bal_id:02d}",
                    "message": f"{sc['model']} ({sc['ip']}) conectada na rede! Enviando carga MGV 7...",
                })

                # Enfileira carga oficial no MGV 7 e aguarda resultado real do srvControle
                cco = enqueue_mgv7_load(bal_id)
                logger.info("Carga MGV 7 enfileirada: CCO=%d -> BAL=%02d (%s @ %s)", cco, bal_id, sc["model"], sc["ip"])
                res = wait_for_load_completion(cco, bal_id)
                last_seen_cco = max(last_seen_cco, cco)
                st["loaded"] = True

                logger.info(
                    "Resultado CCO=%d BAL=%02d (%s): ok=%s ecb=%s (%s) dur=%.1fs fw=%s",
                    cco, bal_id, sc["model"], res["ok"], res["ecb"], res["status_label"], res["duration_s"], res["firmware"],
                )
                notify_tv(token, {
                    "event": "result",
                    "ok": res["ok"],
                    "model": sc["model"],
                    "ip": sc["ip"],
                    "address": f"{bal_id:02d}",
                    "port": sc["port"],
                    "duration_s": res["duration_s"],
                    "firmware": res["firmware"] or sc.get("firmware", ""),
                    "display_message": display_msg,
                    "status_code": res["ecb"],
                    "status_label": res["status_label"],
                })

            # Também avisa na TV se alguém enviar carga manual direto na tela do MGV 7
            if last_seen_cco > 0:
                last_seen_cco = poll_manual_mgv_loads(last_seen_cco, scales_by_id, token, display_msg)

        except KeyboardInterrupt:
            logger.info("Encerrado pelo usuário.")
            break
        except Exception as exc:
            logger.warning("Erro no ciclo principal (tentará novamente em 4s): %s", exc)
            time.sleep(4.0)

        time.sleep(POLL_INTERVAL_S)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
