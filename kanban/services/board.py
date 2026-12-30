"""Leitura do quadro Kanban completo e métricas da gerência."""
import json
import re
from datetime import datetime

from ..config import SLA_HOURS
from ..database import connect


DEFAULT_QUOTE_DATA = {
    "weight_unit": "",
    "accessories": {
        "cabo_alimentacao": "",
        "fonte_externa": "",
        "tampa_impressor": "",
        "rebobinador": "",
        "prato": "",
    },
    "incoming_seal": {"type": "", "number": ""},
    "incoming_stamp": {"type": "", "number": ""},
    "contamination": [],
    "weights_initial": {
        "1kg": "", "5kg": "", "10kg": "", "15kg": "", "20kg": "",
        "40kg": "", "80kg": "", "100kg": "", "200kg": "", "400kg": "",
        "1g": "", "5g": "", "10g": "", "20g": "", "50g": "",
        "100g": "", "200g": "", "500g": "", "1000g": "", "2000g": "",
    },
    "weights_final": {
        "1kg": "", "5kg": "", "10kg": "", "15kg": "", "20kg": "",
        "50kg": "", "80kg": "", "100kg": "", "200kg": "", "400kg": "",
        "1g": "", "5g": "", "10g": "", "20g": "", "50g": "",
        "100g": "", "200g": "", "500g": "", "1000g": "", "2000g": "",
    },
    "technical_report": "",
    "solution": "",
    "parts_items": [],
    "service_checks": {
        "revisao_geral": False,
        "limpeza_externa": False,
        "calibracao_afericao": False,
        "cal_gap_sens": False,
        "calibracao_bater_peso": False,
    },
    "functional_tests": {
        "comunicacao": {"status": "", "note": ""},
        "teclado": {"status": "", "note": ""},
        "impressao": {"status": "", "note": ""},
        "display_traseiro": {"status": "", "note": ""},
    },
}


def detect_weight_unit(equipment_type, equipment_model, quote_data):
    """Detecta se a balança opera em gramas ('g') ou quilos ('kg')."""
    saved_unit = (quote_data or {}).get("weight_unit")
    if saved_unit in ("g", "kg"):
        return saved_unit
    eq_type = (equipment_type or "").upper()
    eq_model = (equipment_model or "").lower()
    if "ANALÍTICA" in eq_type or "ANALITICA" in eq_type or "PRECISÃO" in eq_type or "PRECISAO" in eq_type:
        return "g"
    if re.search(r"\b\d+(?:[.,]\d+)?\s*g\b", eq_model):
        return "g"
    wi = (quote_data or {}).get("weights_initial") or {}
    wf = (quote_data or {}).get("weights_final") or {}
    gram_keys = ("1g", "5g", "10g", "20g", "50g", "100g", "200g", "500g", "1000g", "2000g")
    if any(wi.get(k) for k in gram_keys) or any(wf.get(k) for k in gram_keys):
        return "g"
    return "kg"


def normalize_quote_data(raw):
    """Mescla o JSON salvo do orçamento com a estrutura padrão da folha técnica."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "{}")
        except Exception:
            raw = {}
    if not isinstance(raw, dict):
        raw = {}

    merged = json.loads(json.dumps(DEFAULT_QUOTE_DATA))
    if raw.get("weight_unit") in ("g", "kg"):
        merged["weight_unit"] = raw.get("weight_unit")

    for k in ("accessories", "incoming_seal", "incoming_stamp", "weights_initial", "weights_final", "service_checks"):
        if isinstance(raw.get(k), dict):
            merged[k].update(raw[k])

    if isinstance(raw.get("functional_tests"), dict):
        for test_key, test_val in raw["functional_tests"].items():
            if test_key in merged["functional_tests"] and isinstance(test_val, dict):
                merged["functional_tests"][test_key].update(test_val)

    if isinstance(raw.get("contamination"), list):
        merged["contamination"] = raw["contamination"]
    if isinstance(raw.get("parts_items"), list):
        merged["parts_items"] = raw["parts_items"]
    if raw.get("technical_report") is not None:
        merged["technical_report"] = str(raw.get("technical_report") or "")
    if raw.get("solution") is not None:
        merged["solution"] = str(raw.get("solution") or "")
    return merged


def _compute_mobile_stage(card):
    if card.get("finished_at"):
        return "finished"
    q_status = (card.get("quote_status") or "pending_claim").strip()
    if q_status == "approved":
        return "finalization"
    if q_status == "done":
        return "waiting_approval"
    if q_status == "in_progress":
        return "quoting"
    return "claim"


def enrich_card(row_dict):
    """Converte campos JSON do cartão e calcula indicadores de SLA (24h), prioridade e estágio do QR Code."""
    card = dict(row_dict)
    if card.get("os_number"):
        from ..utils import format_os_number
        card["os_number"] = format_os_number(card["os_number"])
    card["labels"] = json.loads(card.get("labels_json") or "[]")
    card["entry_photos"] = json.loads(card.get("entry_photos_json") or "[]")
    card["exit_photos"] = json.loads(card.get("exit_photos_json") or "[]")
    card["label_before_photos"] = json.loads(card.get("label_before_photos_json") or "[]")
    card["label_after_photos"] = json.loads(card.get("label_after_photos_json") or "[]")
    card["quote_photos"] = json.loads(card.get("quote_photos_json") or "[]")
    qd = normalize_quote_data(card.get("quote_data_json"))
    qd["weight_unit"] = detect_weight_unit(card.get("equipment_type"), card.get("equipment_model"), qd)
    card["quote_data"] = qd
    card["quote_status"] = card.get("quote_status") or "pending_claim"
    card["admin_notes"] = card.get("admin_notes") or ""
    card["reopen_requested"] = int(card.get("reopen_requested") or 0)
    card["reopen_requested_by"] = card.get("reopen_requested_by") or ""
    card["reopen_requested_at"] = card.get("reopen_requested_at")
    card["mobile_stage"] = _compute_mobile_stage(card)

    # Cálculo de SLA (> 24 horas parado na mesma coluna)
    moved_at_str = card.get("moved_at") or card.get("created_at")
    try:
        moved_dt = datetime.fromisoformat(moved_at_str)
        hours_in_stage = (datetime.now() - moved_dt).total_seconds() / 3600.0
    except Exception:
        hours_in_stage = 0.0

    card["hours_in_stage"] = round(hours_in_stage, 1)
    card["elapsed_minutes"] = max(0, int(hours_in_stage * 60))
    card["sla_expired"] = hours_in_stage >= SLA_HOURS and card.get("finished_at") is None

    # Identifica se tem etiqueta crítica (URGENTE / URGÊNCIA ou EM GARANTIA)
    label_names = [lbl.get("name", "").upper() for lbl in card["labels"]]
    card["is_urgent"] = any(u in label_names for u in ("URGENTE", "URGÊNCIA", "URGENCIA"))
    card["is_warranty"] = "EM GARANTIA" in label_names

    est_min, est_lbl = _estimate_repair_time(card)
    card["estimated_minutes"] = est_min
    card["estimated_label"] = est_lbl

    return card


def _extract_os_items_services_text(card: dict) -> str:
    """Extrai exclusivamente a seção ITENS e SERVIÇOS do PDF salvo na pdf_library (ou parts_used/quote_data)."""
    chunks = []
    if card.get("parts_used"):
        chunks.append(str(card.get("parts_used")))
    qd = card.get("quote_data")
    if isinstance(qd, dict) and qd.get("parts"):
        val = qd.get("parts")
        chunks.append(json.dumps(val, ensure_ascii=False) if isinstance(val, (list, dict)) else str(val))

    pdf_items = card.get("_pdf_items_text")
    if pdf_items:
        chunks.append(str(pdf_items))

    return " ".join(chunks).lower().strip()


_TOLEDO_PARTS_CATS: dict | None = None


def _load_toledo_parts_categories() -> dict:
    """Carrega o índice compacto gerado a partir do catálogo oficial 'Matriz Peças - Julho 2026.pdf'."""
    global _TOLEDO_PARTS_CATS
    if _TOLEDO_PARTS_CATS is not None:
        return _TOLEDO_PARTS_CATS
    import os
    cat_path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "toledo_pecas_categorias.json")
    try:
        with open(cat_path, "r", encoding="utf-8") as f:
            _TOLEDO_PARTS_CATS = json.load(f)
    except Exception:
        _TOLEDO_PARTS_CATS = {}
    return _TOLEDO_PARTS_CATS


def _norm_ascii(s: str) -> str:
    import re
    import unicodedata
    out = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"\s+", " ", out).strip().lower()


def _estimate_repair_time(card: dict) -> tuple[int, str]:
    """Estima o tempo de reparo (min) usando ITENS e SERVIÇOS da O.S. + catálogo Toledo Julho/2026."""
    import re
    txt = _extract_os_items_services_text(card)
    if not txt:
        return 0, ""

    ntxt = _norm_ascii(txt)
    total = 0
    tags = []

    if re.search(r"revisao\s*geral|manutencao\s*geral", ntxt):
        total += 300
        tags.append("Revisão geral")
    if re.search(r"celula(\s+de\s+carga)?|\biwm\b", ntxt):
        total += 60
        tags.append("Célula")
    if re.search(r"teclado|membrana", ntxt):
        total += 40
        tags.append("Teclado")
    # Remove menções a "cabo interl pci" / "cabo flat pci" antes de checar troca de PCI
    ntxt_no_cable = re.sub(r"cabo\s+(?:interl\.?|flat)\s*pci", "cabo", ntxt)
    if re.search(r"\bpci\b|placa\s+principal|placa\s+fonte", ntxt_no_cable):
        total += 40
        tags.append("PCI")

    # Mecanismo de impressão (40 min): apoio de borracha/cabeçote, trava do rebobinador, rolete, etc. + catálogo Toledo
    is_mec_imp = bool(re.search(
        r"apoio\s+do\s+cabecote|rolo\s+de\s+borracha|rebobinador|desbobinador|rolete|tracionador|guia\s+etiqueta|bucha\s+p/\s*eixo\s+apoio|alavanca\s+(?:do\s+)?cabecote|mola\s+(?:do\s+)?(?:cabecote|rebob)|sensor\s+(?:de\s+)?(?:etiqueta|gap|papel)",
        ntxt,
    ))
    if not is_mec_imp:
        cats = _load_toledo_parts_categories()
        for part_desc in cats.get("mecanismo_impressao", []):
            if len(part_desc) >= 12 and not part_desc.startswith(("cabo ", "base ", "apoio do prato", "(")) and part_desc in ntxt:
                is_mec_imp = True
                break
    if is_mec_imp:
        total += 40
        tags.append("Mec. Impressão")

    # Cabeçote térmico / limpeza (15 min): ignora apoio do cabeçote / rolo de borracha
    ntxt_no_roller = re.sub(r"apoio\s+do\s+cabecote|rolo\s+de\s+borracha|bucha\s+p/\s*eixo\s+apoio", "", ntxt)
    if re.search(r"cabecote\s+termico|cabecote\s+impressor|cabeca\s+termica|\blimpeza\b", ntxt_no_roller):
        total += 15
        tags.append("Cabeçote")

    if re.search(r"calibracao|calibrar|afericao", ntxt):
        total += 30
        tags.append("Calibração")

    if "Revisão geral" in tags and total < 300:
        total = 300

    return total, " + ".join(tags)


_PDF_ITEMS_CACHE: dict[int, str] = {}
_PDF_ITEMS_BY_OS_CACHE: dict[str, str] = {}
_PDF_ITEMS_LAST_MAX_ID: int = 0
_PDF_ITEMS_CACHE_INITIALIZED: bool = False


def _extract_snippet_from_pdf_row(row) -> str:
    import os
    import re
    pid = int(row["id"])
    if pid in _PDF_ITEMS_CACHE:
        return _PDF_ITEMS_CACHE[pid]

    txt = ""
    rel = str(row["stored_rel_path"] or "").strip()
    if rel:
        full_path = os.path.join("/data", rel)
        if os.path.exists(full_path):
            try:
                import pypdf
                txt = "\n".join(p.extract_text() or "" for p in pypdf.PdfReader(full_path).pages)
            except Exception:
                txt = ""
    if not txt:
        txt = str(row["search_text"] or "")

    low = txt.lower()
    m_start = re.search(r"i\s+t\s+e\s+n\s+s|s\s+e\s+r\s+v\s+i\s+[cç]\s+o\s+s", low)
    snippet = ""
    if m_start:
        start = m_start.start()
        m_end = re.search(r"vl\s+total", low[start:])
        end = start + m_end.start() if m_end else start + 2500
        snippet = low[start:end].strip()

    _PDF_ITEMS_CACHE[pid] = snippet
    return snippet


def _fetch_pdf_items_map(conn, os_numbers: list[str]) -> dict[str, str]:
    """Lê a seção ITENS e SERVIÇOS com cache incremental por MAX(id) da pdf_library (<1ms quando nada mudou)."""
    global _PDF_ITEMS_LAST_MAX_ID, _PDF_ITEMS_CACHE_INITIALIZED
    clean = [str(o).strip() for o in os_numbers if str(o).strip()]
    if not clean:
        return {}

    try:
        max_row = conn.execute("SELECT COALESCE(MAX(id), 0) AS mx FROM pdf_library").fetchone()
        cur_max_id = int(max_row["mx"]) if max_row else 0
    except Exception:
        return {}

    # Se chegou PDF novo desde a última chamada, atualiza apenas os PDFs novos (zero full-table scan!)
    if _PDF_ITEMS_CACHE_INITIALIZED and cur_max_id > _PDF_ITEMS_LAST_MAX_ID:
        try:
            new_rows = conn.execute(
                "SELECT id, os_number, filename, stored_rel_path, search_text FROM pdf_library WHERE id > ? ORDER BY id ASC",
                (_PDF_ITEMS_LAST_MAX_ID,),
            ).fetchall()
            for r in new_rows:
                snip = _extract_snippet_from_pdf_row(r)
                fn = str(r["filename"] or "")
                os_col = str(r["os_number"] or "").strip()
                if os_col:
                    _PDF_ITEMS_BY_OS_CACHE[os_col] = snip
                for osn in clean:
                    if osn in fn:
                        _PDF_ITEMS_BY_OS_CACHE[osn] = snip
            _PDF_ITEMS_LAST_MAX_ID = cur_max_id
        except Exception:
            pass
    elif not _PDF_ITEMS_CACHE_INITIALIZED:
        # Primeira inicialização: carrega apenas as linhas necessárias de uma vez (1 único scan!)
        _PDF_ITEMS_LAST_MAX_ID = cur_max_id
        _PDF_ITEMS_CACHE_INITIALIZED = True

    # Busca apenas os os_numbers que ainda não estão no cache em memória
    missing = [osn for osn in clean if osn not in _PDF_ITEMS_BY_OS_CACHE]
    if missing:
        try:
            # 1 única consulta leve trazendo id, os_number, filename (SEM search_text!)
            all_meta = conn.execute("SELECT id, os_number, filename FROM pdf_library ORDER BY id DESC").fetchall()
            missing_set = set(missing)
            found_ids: dict[str, int] = {}
            for mr in all_meta:
                if not missing_set:
                    break
                mid = int(mr["id"])
                os_col = str(mr["os_number"] or "").strip()
                fn = str(mr["filename"] or "")
                matched = []
                if os_col in missing_set:
                    matched.append(os_col)
                for osn in list(missing_set):
                    if osn not in matched and osn in fn:
                        matched.append(osn)
                for osn in matched:
                    found_ids[osn] = mid
                    missing_set.discard(osn)
            for osn in missing_set:
                _PDF_ITEMS_BY_OS_CACHE[osn] = ""
            if found_ids:
                unique_ids = list(set(found_ids.values()))
                ph = ",".join("?" for _ in unique_ids)
                full_rows = conn.execute(
                    f"SELECT id, stored_rel_path, search_text FROM pdf_library WHERE id IN ({ph})",
                    unique_ids,
                ).fetchall()
                id_to_snip = {int(r["id"]): _extract_snippet_from_pdf_row(r) for r in full_rows}
                for osn, fid in found_ids.items():
                    _PDF_ITEMS_BY_OS_CACHE[osn] = id_to_snip.get(fid, "")
        except Exception:
            pass

    return {osn: _PDF_ITEMS_BY_OS_CACHE[osn] for osn in clean if _PDF_ITEMS_BY_OS_CACHE.get(osn)}


_SECRET_SETTING_FRAGMENTS = ("pass", "secret", "token", "key")


def _strip_secret_settings(settings_dict: dict) -> dict:
    """Remove chaves sensíveis (ex: director_pass) antes de expor settings em APIs ou backups JSON."""
    return {
        k: v
        for k, v in (settings_dict or {}).items()
        if not any(frag in str(k).lower() for frag in _SECRET_SETTING_FRAGMENTS)
    }


_TV_PUBLIC_CARD_FIELDS = (
    "id",
    "os_number",
    "client_name",
    "equipment_type",
    "equipment_model",
    "list_id",
    "list_title",
    "list_role",
    "list_is_tech",
    "position",
    "pipeline_phase",
    "tech_name",
    "labels",
    "is_urgent",
    "is_warranty",
    "sla_expired",
    "hours_in_stage",
    "elapsed_minutes",
    "timer_end_at",
    "timer_label",
    "admin_notes",
    "estimated_minutes",
    "estimated_label",
    "created_at",
    "moved_at",
    "finished_at",
)


def sanitize_board_for_tv(board: dict) -> dict:
    """
    Remove dados pessoais/internos (CNPJ, telefone, e-mail, endereço, anotações, fotos, pré-entradas)
    e omite cartões antigos de FINALIZADAS/PENDENTES que a TV não exibe, reduzindo o payload em >95%.
    """
    safe_lists = []
    for lst in board.get("lists") or []:
        role = (lst.get("role") or "").strip().lower()
        title_up = (lst.get("title") or "").upper()
        hide_cards_on_tv = role in ("finalizada", "balancas_pendentes") or "FINALIZAD" in title_up
        if hide_cards_on_tv:
            safe_cards = []
        else:
            safe_cards = [
                {k: c.get(k) for k in _TV_PUBLIC_CARD_FIELDS if k in c}
                for c in (lst.get("cards") or [])
            ]
        safe_lists.append({
            "id": lst.get("id"),
            "title": lst.get("title"),
            "position": lst.get("position"),
            "is_tech": lst.get("is_tech"),
            "role": lst.get("role"),
            "cards": safe_cards,
            "card_count": lst.get("card_count", len(safe_cards)),
        })

    raw_settings = board.get("settings") or {}
    safe_settings = {
        k: raw_settings[k]
        for k in ("tv_muted", "daily_goal", "admin_theme")
        if k in raw_settings
    }
    return {
        "lists": safe_lists,
        "labels": board.get("labels") or [],
        "settings": safe_settings,
        "pending_entries": [],
        "stats": board.get("stats") or {},
    }


DEFAULT_FINISHED_BOARD_LIMIT = 60


def get_full_board(finished_limit: int | None = DEFAULT_FINISHED_BOARD_LIMIT):
    """Retorna o estado do Kanban (limitando FINALIZADAS antigas por padrão para reduzir payload de ~3.7MB para ~350KB)."""
    from ..backup import perform_daily_backup
    perform_daily_backup(force=False)

    now_dt = datetime.now()
    today_prefix = f"{now_dt.strftime('%Y-%m-%d')}%"

    with connect() as conn:
        # [F-03] Limpa automaticamente cronômetros expirados há mais de 60s caso nenhuma TV estivesse aberta
        active_timers = conn.execute(
            "SELECT id, timer_end_at FROM cards WHERE timer_end_at IS NOT NULL AND timer_end_at != ''"
        ).fetchall()
        for t_row in active_timers:
            try:
                end_dt = datetime.fromisoformat(t_row["timer_end_at"])
                if (now_dt - end_dt).total_seconds() > 60:
                    conn.execute("UPDATE cards SET timer_end_at = NULL WHERE id = ?", (t_row["id"],))
            except Exception:
                conn.execute("UPDATE cards SET timer_end_at = NULL WHERE id = ?", (t_row["id"],))

        lists = [dict(r) for r in conn.execute("SELECT * FROM lists ORDER BY position ASC").fetchall()]
        labels = [dict(r) for r in conn.execute("SELECT * FROM labels ORDER BY priority DESC").fetchall()]
        raw_cards = conn.execute("SELECT * FROM cards ORDER BY position ASC, id ASC").fetchall()
        active_os_list = [r["os_number"] for r in raw_cards if not r["finished_at"] and r["os_number"]]
        pdf_items_map = _fetch_pdf_items_map(conn, active_os_list)
        settings = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM settings").fetchall()}
        raw_pending = conn.execute("SELECT * FROM pending_entries ORDER BY id DESC").fetchall()

        pending_entries = []
        for pr in raw_pending:
            p_item = dict(pr)
            p_item["photos"] = json.loads(p_item.get("photos_json") or "[]")
            pending_entries.append(p_item)

        metrics_start_at = settings.get("metrics_start_at") or ""

        # Produtividade do dia (O.S. finalizadas hoje após o marco de início oficial)
        finished_today = conn.execute(
            "SELECT COUNT(*) as total FROM cards WHERE finished_at LIKE ? AND finished_at >= ?",
            (today_prefix, metrics_start_at)
        ).fetchone()["total"]

        # Produtividade de hoje por técnico
        tech_scores_today = [dict(r) for r in conn.execute("""
            SELECT COALESCE(NULLIF(finisher_tech, ''), tech_name) as tech_name, COUNT(*) as count
            FROM cards
            WHERE finished_at LIKE ? AND finished_at >= ? AND COALESCE(NULLIF(finisher_tech, ''), tech_name) != ''
            GROUP BY COALESCE(NULLIF(finisher_tech, ''), tech_name)
            ORDER BY count DESC
        """, (today_prefix, metrics_start_at)).fetchall()]

    list_map = {lst["id"]: lst for lst in lists}
    cards_by_list = {lst["id"]: [] for lst in lists}
    for r in raw_cards:
        r_dict = dict(r)
        os_key = str(r_dict.get("os_number") or "").strip()
        if os_key and os_key in pdf_items_map:
            r_dict["_pdf_items_text"] = pdf_items_map[os_key]
        c = enrich_card(r_dict)
        parent_lst = list_map.get(c["list_id"])
        if parent_lst:
            c["list_title"] = parent_lst.get("title", "")
            c["list_role"] = parent_lst.get("role", "")
            c["list_is_tech"] = parent_lst.get("is_tech", 0)
        if c["list_id"] in cards_by_list:
            cards_by_list[c["list_id"]].append(c)

    for lst in lists:
        col_cards = cards_by_list.get(lst["id"], [])
        title_up = (lst.get("title") or "").upper()
        role_low = (lst.get("role") or "").strip().lower()
        total_in_col = len(col_cards)
        truncated = False

        if "ENVIADO" in title_up:
            # Na coluna ORÇAMENTOS ENVIADOS, ordena sempre pelo que acabou de ser enviado (mais recente no topo)
            col_cards.sort(
                key=lambda c: (
                    c.get("moved_at") or c.get("updated_at") or c.get("fim_orcamento") or c.get("created_at") or "",
                    int(c.get("id") or 0),
                ),
                reverse=True,
            )
        elif role_low == "finalizada" or "FINALIZAD" in title_up:
            # Ordena FINALIZADAS pelas mais recentes primeiro e limita payload inicial (ex: 60 mais recentes)
            col_cards.sort(
                key=lambda c: (
                    c.get("finished_at") or c.get("moved_at") or c.get("updated_at") or c.get("created_at") or "",
                    int(c.get("id") or 0),
                ),
                reverse=True,
            )
            if finished_limit is not None and total_in_col > finished_limit:
                col_cards = col_cards[:finished_limit]
                truncated = True

        lst["cards"] = col_cards
        lst["card_count"] = total_in_col
        lst["total_card_count"] = total_in_col
        lst["truncated"] = truncated

    return {
        "lists": lists,
        "labels": labels,
        "settings": _strip_secret_settings(settings),
        "pending_entries": pending_entries,
        "stats": {
            "finished_today": finished_today,
            "tech_scores_today": tech_scores_today,
            "total_active": sum(len(l["cards"]) for l in lists if l["role"] != "finalizada")
        }
    }


def get_analytics_summary():
    """Retorna métricas consolidadas (diária, mensal, anual e ranking de técnicos) para /gerencia."""
    now = datetime.now()
    today_str = now.strftime("%Y-%m-%d")
    month_str = now.strftime("%Y-%m")
    year_str = now.strftime("%Y")

    with connect() as conn:
        cutoff_row = conn.execute("SELECT value FROM settings WHERE key = 'metrics_start_at'").fetchone()
        metrics_start_at = (cutoff_row["value"] if cutoff_row else "") or ""

        def count_finished(prefix):
            return conn.execute(
                "SELECT COUNT(*) as c FROM cards WHERE finished_at LIKE ? AND finished_at >= ?",
                (f"{prefix}%", metrics_start_at)
            ).fetchone()["c"]

        daily_count = count_finished(today_str)
        monthly_count = count_finished(month_str)
        yearly_count = count_finished(year_str)

        # Ranking de técnicos no mês
        tech_ranking = [dict(r) for r in conn.execute("""
            SELECT COALESCE(NULLIF(finisher_tech, ''), NULLIF(tech_name, ''), 'Não Informado') as tech,
                   COUNT(*) as total
            FROM cards
            WHERE finished_at LIKE ? AND finished_at >= ?
            GROUP BY tech
            ORDER BY total DESC
        """, (f"{month_str}%", metrics_start_at)).fetchall()]

        finished_cards = conn.execute("""
            SELECT created_at, finished_at FROM cards
            WHERE finished_at IS NOT NULL AND finished_at != '' AND finished_at >= ?
        """, (metrics_start_at,)).fetchall()

        recent_history = [dict(r) for r in conn.execute(
            "SELECT * FROM card_history ORDER BY id DESC LIMIT 100"
        ).fetchall()]

    # Tempo médio de ciclo (criação até finalização)
    durations = []
    for fc in finished_cards:
        try:
            diff_hours = (datetime.fromisoformat(fc["finished_at"])
                          - datetime.fromisoformat(fc["created_at"])).total_seconds() / 3600.0
            if diff_hours >= 0:
                durations.append(diff_hours)
        except Exception:
            pass

    avg_hours = round(sum(durations) / len(durations), 1) if durations else 0.0

    return {
        "daily_count": daily_count,
        "monthly_count": monthly_count,
        "yearly_count": yearly_count,
        "avg_Lead_time_hours": avg_hours,  # nome usado pelo gerencia.html
        "tech_ranking": tech_ranking,
        "recent_history": recent_history
    }

