"""Integração bidirecional Esteira A5 <-> Chatwoot / WhatsApp."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import urllib.error
import urllib.request
from urllib.parse import quote

from flask import Blueprint, jsonify, make_response, render_template, request, send_file

from .. import config
from ..auth import get_current_user, require_api_roles
from ..database import connect
from ..errors import ApiError
from ..services.board import enrich_card
from ..utils import resolve_public_base_url

bp = Blueprint("integrations", __name__)


def _active_integration_token() -> str:
    return (
        os.environ.get("A5_INTEGRATION_TOKEN", config.INTEGRATION_TOKEN).strip()
        or os.environ.get("A5_PDF_INGEST_TOKEN", config.PDF_INGEST_TOKEN).strip()
    )


def compute_chatwoot_dashboard_token() -> str:
    """Token determinístico derivado via HMAC para o Dashboard App embutido no Chatwoot."""
    base_secret = _active_integration_token() or os.environ.get("A5_SECRET_KEY", config.SECRET_KEY)
    return hmac.new(
        base_secret.encode("utf-8"),
        b"a5-chatwoot-dashboard-app-v1",
        hashlib.sha256,
    ).hexdigest()[:32]


def _is_authorized_integration_read() -> bool:
    user = get_current_user()
    if user and user.get("role") in ("admin_recepcao", "diretoria", "master"):
        return True

    expected = _active_integration_token()
    provided_hdr = (
        request.headers.get("X-A5-Integration-Token")
        or request.headers.get("X-A5-Ingest-Token")
        or ""
    ).strip()
    if expected and provided_hdr and hmac.compare_digest(provided_hdr, expected):
        return True

    dash_expected = compute_chatwoot_dashboard_token()
    dash_provided = (
        request.headers.get("X-A5-Dashboard-Token")
        or request.args.get("token")
        or ""
    ).strip()
    if dash_expected and dash_provided and hmac.compare_digest(dash_provided, dash_expected):
        return True

    return False


def _only_digits(value: str | None) -> str:
    return re.sub(r"\D+", "", str(value or ""))


def _describe_stage(card: dict) -> tuple[str, str, str]:
    """Retorna (stage_label, badge_tone, suggested_whatsapp_reply) conforme a etapa atual da O.S."""
    os_num = card.get("os_number") or ""
    eq = " ".join(
        p for p in [card.get("equipment_type") or "", card.get("equipment_model") or ""] if p
    ).strip() or "seu equipamento"
    phase = (card.get("pipeline_phase") or "").upper()
    ltitle = (card.get("list_title") or "").upper()
    tech = (card.get("finisher_tech") or card.get("evaluator_tech") or card.get("tech_name") or "").strip()
    seal = (card.get("inmetro_seal") or "").strip()
    labels_upper = {str(lb.get("name") or "").strip().upper() for lb in (card.get("labels") or []) if isinstance(lb, dict)}

    if phase in ("PRONTAS", "FINALIZADAS") or card.get("finished_at") or "FINALIZADA" in ltitle or "PRONTA" in ltitle:
        seal_txt = f" (Lacre IPEM: {seal})" if seal else ""
        return (
            "Pronta para retirada",
            "emerald",
            (
                f"Olá! Aqui é da A5 Tecnologia. Informamos que o equipamento referente à O.S. {os_num} "
                f"({eq}){seal_txt} já está finalizado e pronto para retirada em nossa oficina!"
            ),
        )
    if phase == "NAO_AUTORIZADO" or "NÃO AUTORIZAD" in ltitle or "NAO AUTORIZAD" in ltitle:
        return (
            "Orçamento não autorizado",
            "rose",
            (
                f"Olá! Referente à O.S. {os_num} ({eq}), consta como orçamento não autorizado. "
                f"O equipamento está disponível para retirada ou caso deseje reavaliar o orçamento, estamos à disposição."
            ),
        )
    if phase == "BALANCAS_PENDENTES" or "PENDENTE" in ltitle or "FALTA PEÇA" in labels_upper:
        return (
            "Aguardando peça",
            "orange",
            (
                f"Olá! Sobre a O.S. {os_num} ({eq}), o equipamento encontra-se aprovado e aguardando "
                f"a chegada de peça para conclusão do reparo. Assim que finalizar, avisaremos por aqui!"
            ),
        )
    if phase == "EM_MANUTENCAO":
        who = f" com {tech}" if tech else ""
        return (
            f"Em manutenção{who}",
            "blue",
            (
                f"Olá! Sobre a O.S. {os_num} ({eq}), o equipamento já está em manutenção em nossa bancada"
                f" e passando pelos testes técnicos. Assim que ficar pronto para retirada, avisamos por aqui!"
            ),
        )
    if phase == "APROVADOS" or "APROVAD" in ltitle:
        return (
            "Aprovado (aguardando bancada)",
            "teal",
            (
                f"Olá! Sobre a O.S. {os_num} ({eq}), seu orçamento já está aprovado e o equipamento está "
                f"na fila prioritária para manutenção na bancada. Assim que concluir, avisaremos!"
            ),
        )
    if phase == "ORCAMENTOS_ENVIADOS" or "ENVIAD" in ltitle:
        return (
            "Orçamento enviado (aguardando aprovação)",
            "indigo",
            (
                f"Olá! Sobre a O.S. {os_num} ({eq}), o orçamento já foi concluído e enviado. "
                f"Ficamos no aguardo da sua aprovação para darmos início ao serviço!"
            ),
        )
    if phase == "ORCAMENTOS_FEITOS" or "FEITO" in ltitle:
        return (
            "Orçamento concluído (pronto para envio)",
            "cyan",
            (
                f"Olá! O diagnóstico da O.S. {os_num} ({eq}) já foi finalizado pela nossa equipe técnica "
                f"e o orçamento está sendo encaminhado para sua análise."
            ),
        )
    if phase == "EM_ORCAMENTO" or (card.get("list_is_tech") and not card.get("finished_at")):
        who = f" com {tech}" if tech else ""
        return (
            f"Em diagnóstico / orçamento{who}",
            "sky",
            (
                f"Olá! Sobre a O.S. {os_num} ({eq}), o equipamento já está em análise técnica na bancada "
                f"para elaboração do orçamento. Em breve retornamos com os detalhes!"
            ),
        )
    return (
        "Na fila de orçamento",
        "amber",
        (
            f"Olá! Confirmamos que a O.S. {os_num} ({eq}) deu entrada em nossa oficina e está na fila "
            f"de avaliação técnica para orçamento. Assim que concluirmos o diagnóstico, avisamos por aqui!"
        ),
    )


def _format_card_for_integration(row_dict: dict, base_url: str) -> dict:
    card = enrich_card(row_dict)
    stage_label, badge_tone, suggested_reply = _describe_stage(card)
    safe_os = quote(str(card.get("os_number") or ""), safe="")
    tech = (card.get("finisher_tech") or card.get("evaluator_tech") or card.get("tech_name") or "").strip()
    is_finished = bool(
        card.get("finished_at")
        or (card.get("pipeline_phase") or "").upper() in ("PRONTAS", "FINALIZADAS")
        or "FINALIZADA" in (card.get("list_title") or "").upper()
    )
    photos = (
        (card.get("exit_photos") or [])[:2]
        + (card.get("entry_photos") or [])[:2]
        + (card.get("quote_photos") or [])[:2]
    )[:4]
    return {
        "id": card.get("id"),
        "os_number": card.get("os_number") or "",
        "client_name": card.get("client_name") or "",
        "trade_name": card.get("trade_name") or "",
        "phone": card.get("phone") or "",
        "cnpj_cpf": card.get("cnpj_cpf") or "",
        "equipment_type": card.get("equipment_type") or "",
        "equipment_model": card.get("equipment_model") or "",
        "serial_number": card.get("serial_number") or "",
        "reported_defect": card.get("reported_defect") or "",
        "list_title": card.get("list_title") or "",
        "pipeline_phase": card.get("pipeline_phase") or "",
        "stage_label": stage_label,
        "badge_tone": badge_tone,
        "tech_name": tech,
        "shelf_location": card.get("shelf_location") or "",
        "inmetro_seal": card.get("inmetro_seal") or "",
        "created_at": card.get("created_at") or "",
        "updated_at": card.get("updated_at") or "",
        "finished_at": card.get("finished_at") or "",
        "is_finished": is_finished,
        "timer_label": card.get("timer_label") or "",
        "timer_end_at": card.get("timer_end_at") or "",
        "labels": [lb.get("name") for lb in (card.get("labels") or []) if isinstance(lb, dict) and lb.get("name")],
        "technical_report": (card.get("quote_data") or {}).get("technical_report") or "",
        "solution": card.get("solution") or (card.get("quote_data") or {}).get("solution") or "",
        "photos": photos,
        "public_os_url": f"{base_url}/os/{safe_os}",
        "suggested_whatsapp_reply": suggested_reply,
    }


def lookup_os_records(q: str = "", phone: str = "", limit: int = 8, include_finished: bool = True) -> list[dict]:
    """Busca O.S. por número, nome/fantasia/série/CNPJ ou telefone (com normalização de últimos 8 dígitos)."""
    q_clean = (q or "").strip()
    phone_digits = _only_digits(phone)
    q_digits = _only_digits(q_clean)
    limit = max(1, min(int(limit or 8), 20))

    with connect() as conn:
        rows = conn.execute(
            """
            SELECT c.*, l.title AS list_title, l.role AS list_role, l.is_tech AS list_is_tech
            FROM cards c
            LEFT JOIN lists l ON l.id = c.list_id
            WHERE UPPER(COALESCE(l.title, '')) != 'EXCLUIR'
            ORDER BY
                CASE WHEN COALESCE(c.finished_at, '') = '' AND UPPER(COALESCE(l.title, '')) NOT LIKE '%FINALIZADA%' THEN 0 ELSE 1 END,
                COALESCE(c.updated_at, c.created_at) DESC,
                c.id DESC
            """
        ).fetchall()

        client_names_by_phone: set[str] = set()
        if len(phone_digits) >= 8:
            tail8 = phone_digits[-8:]
            for cl in conn.execute("SELECT client_name, trade_name, phone FROM clients WHERE phone IS NOT NULL").fetchall():
                cdig = _only_digits(cl["phone"])
                if len(cdig) >= 8 and cdig.endswith(tail8):
                    if cl["client_name"]:
                        client_names_by_phone.add(cl["client_name"].strip().upper())
                    if cl["trade_name"]:
                        client_names_by_phone.add(cl["trade_name"].strip().upper())

    scored: list[tuple[int, dict]] = []
    q_upper = q_clean.upper()
    q_tokens = [tok for tok in re.split(r"\s+", q_upper) if len(tok) >= 2]
    tail8_phone = phone_digits[-8:] if len(phone_digits) >= 8 else ""

    for r in rows:
        d = dict(r)
        ltitle_up = (d.get("list_title") or "").upper()
        is_fin = bool(d.get("finished_at") or "FINALIZADA" in ltitle_up)
        if not include_finished and is_fin:
            continue

        os_up = (d.get("os_number") or "").strip().upper()
        os_dig = _only_digits(os_up)
        cname_up = (d.get("client_name") or "").strip().upper()
        tname_up = (d.get("trade_name") or "").strip().upper()
        serial_up = (d.get("serial_number") or "").strip().upper()
        cnpj_dig = _only_digits(d.get("cnpj_cpf"))
        card_phone_dig = _only_digits(d.get("phone"))

        score = 0
        if q_clean:
            if os_up == q_upper or (q_digits and os_dig and os_dig == q_digits):
                score = max(score, 100)
            elif q_digits and os_dig and q_digits in os_dig:
                score = max(score, 80)
            elif serial_up and q_upper in serial_up:
                score = max(score, 78)
            elif len(q_digits) >= 6 and cnpj_dig and q_digits in cnpj_dig:
                score = max(score, 75)
            elif q_upper in cname_up or (tname_up and q_upper in tname_up):
                score = max(score, 70)
            elif q_tokens and all((tok in cname_up or tok in tname_up or tok in serial_up or tok in os_up) for tok in q_tokens):
                score = max(score, 62)

        if tail8_phone:
            if len(card_phone_dig) >= 8 and card_phone_dig.endswith(tail8_phone):
                score = max(score, 90)
            elif cname_up and cname_up in client_names_by_phone:
                score = max(score, 68)
            elif tname_up and tname_up in client_names_by_phone:
                score = max(score, 65)

        if not q_clean and not tail8_phone:
            # Sem filtro: retorna as O.S. ativas mais recentes
            score = 20 if not is_fin else 5

        if score > 0:
            # Pequeno bônus para O.S. ainda em andamento
            final_score = score + (5 if not is_fin else 0)
            scored.append((final_score, d))

    scored.sort(key=lambda item: item[0], reverse=True)
    base_url = resolve_public_base_url()
    return [_format_card_for_integration(d, base_url) for _, d in scored[:limit]]


@bp.route("/api/integration/os-lookup", methods=["GET"])
def api_integration_os_lookup():
    """Consulta de O.S. usada pelo comando /os do Chatwoot e pelo Dashboard App lateral."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401

    q = (request.args.get("q") or "").strip()
    phone = (request.args.get("phone") or "").strip()
    limit = request.args.get("limit", "8")
    include_finished = (request.args.get("include_finished", "1").strip().lower() not in ("0", "false", "no"))
    try:
        limit_int = int(limit)
    except ValueError:
        limit_int = 8

    items = lookup_os_records(q=q, phone=phone, limit=limit_int, include_finished=include_finished)
    if items:
        try:
            from ..db import connect
            os_nums = list({str(it.get("os_number") or "").strip().lstrip("0") for it in items if str(it.get("os_number") or "").strip()})
            os_nums = [n for n in os_nums if n]
            if os_nums:
                pdf_map = {}
                with connect() as conn:
                    for n in os_nums:
                        row = conn.execute(
                            "SELECT id, filename FROM pdf_library WHERE ltrim(trim(os_number), '0') = ? ORDER BY id DESC LIMIT 1",
                            (n,),
                        ).fetchone()
                        if row:
                            pdf_map[n] = (row["id"], row["filename"])
                for it in items:
                    key = str(it.get("os_number") or "").strip().lstrip("0")
                    if key in pdf_map:
                        it["pdf_id"], it["pdf_filename"] = pdf_map[key]
        except Exception:
            pass
    return jsonify({
        "success": True,
        "count": len(items),
        "query": q,
        "phone": phone,
        "items": items,
    })


@bp.route("/integracao/chatwoot", methods=["GET"])
def chatwoot_dashboard_app_page():
    """Painel lateral (Dashboard App) da Esteira A5 embutido diretamente nas conversas do Chatwoot."""
    if not _is_authorized_integration_read():
        return make_response("Acesso não autorizado ao painel de integração Esteira A5.", 401)

    dash_token = compute_chatwoot_dashboard_token()
    chatwoot_origin = os.environ.get("A5_CHATWOOT_PUBLIC_URL", config.CHATWOOT_PUBLIC_URL).strip().rstrip("/") or "https://chat.a5painel.cloud"
    resp = make_response(
        render_template(
            "chatwoot_panel.html",
            dashboard_token=dash_token,
            public_url=resolve_public_base_url(),
            chatwoot_origin=chatwoot_origin,
        )
    )
    resp.headers["Content-Security-Policy"] = f"frame-ancestors 'self' {chatwoot_origin}"
    return resp


@bp.route("/api/integration/notify-whatsapp", methods=["POST"])
@require_api_roles("admin_recepcao", "master", "diretoria")
def api_integration_notify_whatsapp():
    """Envia aviso de status de O.S. para o cliente no WhatsApp via ponte Chatwoot/Evolution."""
    data = request.get_json(silent=True) or {}
    phone = (data.get("phone") or "").strip()
    message = (data.get("message") or "").strip()
    os_number = (data.get("os_number") or "").strip()
    client_name = (data.get("client_name") or "").strip()
    inbox = (data.get("inbox") or "laboratorio").strip().lower()

    digits = _only_digits(phone)
    if len(digits) < 8:
        raise ApiError("Informe um número de WhatsApp válido (com DDD).", status=400)
    if not message:
        raise ApiError("A mensagem não pode estar vazia.", status=400)

    bridge_base = os.environ.get("A5_CHATWOOT_BRIDGE_URL", config.CHATWOOT_BRIDGE_URL).strip().rstrip("/")
    bridge_token = _active_integration_token()
    if not bridge_base or not bridge_token:
        raise ApiError("Ponte Chatwoot/WhatsApp não configurada no servidor.", status=503)

    payload = json.dumps({
        "phone": digits,
        "message": message,
        "os_number": os_number,
        "client_name": client_name,
        "inbox": inbox,
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{bridge_base}/internal/send-whatsapp",
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "X-Bridge-Token": bridge_token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            res_json = json.loads(raw) if raw else {"success": True}
            return jsonify(res_json), 200
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:300]
        try:
            err_data = json.loads(body)
            err_msg = err_data.get("error") or body
        except Exception:
            err_msg = body or f"HTTP {exc.code}"
        return jsonify({"success": False, "error": f"Falha ao enviar via Chatwoot/WhatsApp: {err_msg}"}), 502
    except Exception as exc:
        return jsonify({"success": False, "error": f"Ponte WhatsApp indisponível: {exc}"}), 502


def _is_authorized_integration_write() -> bool:
    """Aceita apenas sessão admin/master OU token mestre (X-A5-Ingest-Token / X-A5-Integration-Token)."""
    user = get_current_user()
    if user and user.get("role") in ("admin_recepcao", "master"):
        return True
    expected = _active_integration_token()
    provided_hdr = (
        request.headers.get("X-A5-Integration-Token")
        or request.headers.get("X-A5-Ingest-Token")
        or ""
    ).strip()
    return bool(expected and provided_hdr and hmac.compare_digest(provided_hdr, expected))


@bp.route("/api/integration/pdf-library/check", methods=["POST"])
def api_pdf_library_check():
    """Verifica em lote quais hashes SHA-256 de PDFs já existem no acervo da VPS."""
    if not _is_authorized_integration_write():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import check_existing_hashes

    data = request.get_json(silent=True) or {}
    hashes = data.get("hashes") if isinstance(data.get("hashes"), list) else []
    existing = check_existing_hashes(hashes)
    return jsonify({"success": True, "existing": existing})


@bp.route("/api/integration/pdf-library/upload", methods=["POST"])
def api_pdf_library_upload():
    """Recebe uma cópia somente-leitura de um PDF da pasta do PC da Recepção e indexa no acervo."""
    if not _is_authorized_integration_write():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import store_and_index_uploaded_pdf

    pdf_file = request.files.get("file") or request.files.get("pdf")
    if not pdf_file or not pdf_file.filename:
        raise ApiError("Nenhum arquivo PDF enviado.", status=400)

    raw_bytes = pdf_file.read()
    source_rel_path = (request.form.get("source_rel_path") or pdf_file.filename or "").strip()
    raw_mtime = request.form.get("file_mtime")
    try:
        file_mtime = float(raw_mtime) if raw_mtime else None
    except ValueError:
        file_mtime = None

    try:
        res = store_and_index_uploaded_pdf(
            raw_bytes=raw_bytes,
            orig_filename=os.path.basename(pdf_file.filename),
            source_rel_path=source_rel_path,
            file_mtime=file_mtime,
        )
    except ValueError as exc:
        raise ApiError(str(exc), status=400)

    return jsonify({"success": True, **res}), 200


@bp.route("/api/integration/pdf-library/search", methods=["GET"])
def api_pdf_library_search():
    """Busca PDFs de O.S. no acervo ordenados dos mais recentes para os mais antigos."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import get_library_stats, search_pdf_library

    q = (request.args.get("q") or "").strip()
    phone = (request.args.get("phone") or "").strip()
    try:
        limit = int(request.args.get("limit", "8"))
    except ValueError:
        limit = 8

    items = search_pdf_library(q=q, phone=phone, limit=limit)
    return jsonify({
        "success": True,
        "count": len(items),
        "query": q,
        "phone": phone,
        "items": items,
        "stats": get_library_stats(),
    })


@bp.route("/api/integration/pdf-library/stats", methods=["GET"])
def api_pdf_library_stats():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import get_library_stats

    return jsonify({"success": True, **get_library_stats()})


@bp.route("/api/integration/serial-lookup", methods=["GET"])
def api_integration_serial_lookup():
    """Consulta de balança por número de série (Esteira A5 + acervo de PDFs) para identificar loja e histórico."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import lookup_scale_by_serial

    serial = (request.args.get("serial") or request.args.get("q") or "").strip()
    if len(serial) < 4:
        return jsonify({"success": False, "error": "Informe ao menos 4 caracteres do número de série."}), 400
    try:
        limit = int(request.args.get("limit", "10"))
    except ValueError:
        limit = 10

    res = lookup_scale_by_serial(serial, limit=limit)
    return jsonify({"success": True, **res})


@bp.route("/api/integration/pdf-library/<int:pdf_id>/download", methods=["GET"])
def api_pdf_library_download(pdf_id: int):
    """Baixa o arquivo PDF real do acervo (usado pelo Chatwoot /enviarpdf e pelo painel)."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import resolve_safe_pdf_path

    abs_path, filename = resolve_safe_pdf_path(pdf_id)
    if not abs_path:
        return jsonify({"success": False, "error": "PDF não encontrado no acervo."}), 404
    as_inline = request.args.get("inline", "").strip() in ("1", "true", "yes")
    return send_file(
        abs_path,
        mimetype="application/pdf",
        as_attachment=(not as_inline),
        download_name=filename,
    )


@bp.route("/api/integration/scale-serial-test", methods=["POST"])
def api_integration_scale_serial_test():
    """
    Recebe o resultado do teste de comunicação RS-232 do PC da TV (Toledo 8217 @ 2400 bps)
    e dispara o aviso gigante + locução neural Edge-TTS na TV da oficina.
    """
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401

    from .. import realtime

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "JSON inválido."}), 400

    payload = realtime.announce_scale_test(
        ok=bool(body.get("ok")),
        status=body.get("status") or ("stable" if body.get("ok") else "timeout"),
        weight_kg=body.get("weight_kg"),
        weight_formatted=body.get("weight_formatted") or "",
        port=body.get("port") or "",
        baudrate=body.get("baudrate") or 2400,
        raw_text=body.get("raw_text") or "",
        raw_hex=body.get("raw_hex") or "",
        message=body.get("message") or "",
        model=body.get("model") or "8217",
        test_id=body.get("test_id") or "",
    )
    return jsonify({"success": True, "announcement": payload})


@bp.route("/api/integration/mgv-load-event", methods=["POST"])
def api_integration_mgv_load_event():
    """
    Recebe eventos da Carga Automática MGV 7 (detectou balança Prix na rede / carga concluída / falha)
    e notifica a TV da oficina com aviso visual + locução neural Edge-TTS.
    """
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401

    from .. import realtime

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"success": False, "error": "JSON inválido."}), 400

    event_kind = str(body.get("event") or "result").strip().lower()
    if event_kind == "started":
        realtime.emit_mgv_load_progress(
            model=body.get("model") or "Balança Prix",
            ip=body.get("ip") or "",
            address=body.get("address") or "",
            message=body.get("message") or "",
        )
        return jsonify({"success": True, "event": "started"})

    payload = realtime.announce_mgv_load(
        ok=bool(body.get("ok")),
        model=body.get("model") or "Balança Prix",
        ip=body.get("ip") or "",
        address=body.get("address") or "",
        port=int(body.get("port") or 9000),
        duration_s=body.get("duration_s"),
        firmware=body.get("firmware") or "",
        display_message=body.get("display_message") or "TESTE REALIZADO COM SUCESSO",
        status_code=body.get("status_code"),
        status_label=body.get("status_label") or "",
        message=body.get("message") or "",
    )
    return jsonify({"success": True, "event": "result", "announcement": payload})


@bp.route("/integracao/relatorio-chamados", methods=["GET"])
def chatwoot_chamados_report_page():
    """Dashboard App no Chatwoot com levantamento completo de chamados por loja, balanças distintas e defeitos."""
    if not _is_authorized_integration_read():
        return make_response("Acesso não autorizado ao relatório de chamados.", 401)

    dash_token = compute_chatwoot_dashboard_token()
    chatwoot_origin = os.environ.get("A5_CHATWOOT_PUBLIC_URL", config.CHATWOOT_PUBLIC_URL).strip().rstrip("/") or "https://chat.a5painel.cloud"
    resp = make_response(
        render_template(
            "chatwoot_chamados_report.html",
            dashboard_token=dash_token,
            chatwoot_origin=chatwoot_origin,
        )
    )
    resp.headers["X-Frame-Options"] = "ALLOWALL"
    resp.headers["Content-Security-Policy"] = f"frame-ancestors 'self' {chatwoot_origin}"
    return resp


@bp.route("/api/integration/chamados-report", methods=["GET"])
def api_integration_chamados_report():
    """Proxy autenticado para os dados estruturados de chamados no gemini-assistant."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401

    bridge_base = os.environ.get("A5_CHATWOOT_BRIDGE_URL", "http://gemini-assistant:4000").strip().rstrip("/")
    req = urllib.request.Request(f"{bridge_base}/internal/chamados-stats", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao consultar estatísticas de chamados: {exc}"}), 502


@bp.route("/api/integration/chamados-report/mark-done", methods=["POST"])
def api_integration_chamados_mark_done():
    """Marca um chamado específico como atendido diretamente pelo relatório no Chatwoot."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401

    body = request.get_json(silent=True) or {}
    ticket_id = body.get("id")
    if not ticket_id:
        return jsonify({"success": False, "error": "Informe o ID do chamado."}), 400

    bridge_base = os.environ.get("A5_CHATWOOT_BRIDGE_URL", "http://gemini-assistant:4000").strip().rstrip("/")
    req = urllib.request.Request(
        f"{bridge_base}/internal/chamados-mark-done",
        data=json.dumps({"id": ticket_id}).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        return jsonify({"success": True, **data})
    except urllib.error.HTTPError as err:
        return jsonify({"success": False, "error": f"Erro HTTP {err.code}"}), err.code
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao atualizar chamado: {exc}"}), 502


def _proxy_bridge_json(path: str, method: str = "GET", payload: dict | None = None, timeout: int = 15):
    bridge_base = os.environ.get("A5_CHATWOOT_BRIDGE_URL", "http://gemini-assistant:4000").strip().rstrip("/")
    data_bytes = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Content-Type": "application/json"} if payload is not None else {}
    req = urllib.request.Request(f"{bridge_base}{path}", data=data_bytes, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


@bp.route("/integracao/abrir-chamado", methods=["GET"])
def chatwoot_abrir_chamado_page():
    """Dashboard App no Chatwoot para gerar, revisar e enviar chamados com 1 clique."""
    if not _is_authorized_integration_read():
        return make_response("Acesso não autorizado ao painel de chamados.", 401)

    dash_token = compute_chatwoot_dashboard_token()
    chatwoot_origin = os.environ.get("A5_CHATWOOT_PUBLIC_URL", config.CHATWOOT_PUBLIC_URL).strip().rstrip("/") or "https://chat.a5painel.cloud"
    resp = make_response(
        render_template(
            "chatwoot_abrir_chamado.html",
            dashboard_token=dash_token,
            chatwoot_origin=chatwoot_origin,
        )
    )
    resp.headers["X-Frame-Options"] = "ALLOWALL"
    resp.headers["Content-Security-Policy"] = f"frame-ancestors 'self' {chatwoot_origin}"
    return resp


@bp.route("/api/integration/chamado-panel/draft", methods=["GET"])
def api_chamado_panel_draft():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    conv_id = request.args.get("conv_id", type=int)
    if not conv_id:
        return jsonify({"success": False, "error": "conv_id obrigatório."}), 400
    try:
        data = _proxy_bridge_json(f"/internal/chamado-draft?conv_id={conv_id}", method="GET", timeout=10)
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao buscar rascunho: {exc}"}), 502


@bp.route("/api/integration/chamado-panel/generate", methods=["POST"])
def api_chamado_panel_generate():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    body = request.get_json(silent=True) or {}
    conv_id = body.get("conv_id")
    if not conv_id:
        return jsonify({"success": False, "error": "conv_id obrigatório."}), 400
    try:
        data = _proxy_bridge_json(
            "/internal/chamado-generate",
            method="POST",
            payload={"conv_id": int(conv_id), "instruction": str(body.get("instruction") or "")},
            timeout=50,
        )
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao gerar chamado: {exc}"}), 502


@bp.route("/api/integration/chamado-panel/send", methods=["POST"])
def api_chamado_panel_send():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    body = request.get_json(silent=True) or {}
    conv_id = body.get("conv_id")
    if not conv_id:
        return jsonify({"success": False, "error": "conv_id obrigatório."}), 400
    try:
        payload = {"conv_id": int(conv_id), "resolve": body.get("resolve", True)}
        if isinstance(body.get("items"), list) and body.get("items"):
            payload["items"] = body["items"]
        else:
            payload["chamado_index"] = body.get("chamado_index") or 1
            payload["media_indices"] = body.get("media_indices") or []
            payload["text"] = str(body.get("text") or "")

        data = _proxy_bridge_json(
            "/internal/chamado-send",
            method="POST",
            payload=payload,
            timeout=65,
        )
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao enviar chamado: {exc}"}), 502


@bp.route("/api/integration/chamado-panel/cancel", methods=["POST"])
def api_chamado_panel_cancel():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    body = request.get_json(silent=True) or {}
    conv_id = body.get("conv_id")
    if not conv_id:
        return jsonify({"success": False, "error": "conv_id obrigatório."}), 400
    try:
        data = _proxy_bridge_json(
            "/internal/chamado-cancel",
            method="POST",
            payload={"conv_id": int(conv_id)},
            timeout=10,
        )
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao cancelar rascunho: {exc}"}), 502


@bp.route("/api/integration/chamado-panel/reply", methods=["POST"])
def api_chamado_panel_reply():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    body = request.get_json(silent=True) or {}
    conv_id = body.get("conv_id")
    message = (body.get("message") or "").strip()
    if not conv_id or not message:
        return jsonify({"success": False, "error": "conv_id e message obrigatórios."}), 400
    try:
        data = _proxy_bridge_json(
            "/internal/chamado-reply",
            method="POST",
            payload={
                "conv_id": int(conv_id),
                "message": message,
                "resolve": bool(body.get("resolve", True)),
            },
            timeout=15,
        )
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao enviar resposta: {exc}"}), 502


@bp.route("/api/integration/chamado-panel/media", methods=["GET"])
def api_chamado_panel_media():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    conv_id = request.args.get("conv_id", type=int)
    idx = request.args.get("index", type=int)
    if not conv_id or not idx:
        return jsonify({"success": False, "error": "conv_id e index obrigatórios."}), 400
    bridge_base = os.environ.get("A5_CHATWOOT_BRIDGE_URL", "http://gemini-assistant:4000").strip().rstrip("/")
    req = urllib.request.Request(f"{bridge_base}/internal/chamado-media?conv_id={conv_id}&index={idx}", method="GET")
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            ctype = resp.headers.get("Content-Type", "application/octet-stream")
            payload = resp.read()
        out = make_response(payload)
        out.headers["Content-Type"] = ctype
        out.headers["Cache-Control"] = "private, max-age=300"
        return out
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao carregar mídia: {exc}"}), 502


@bp.route("/api/integration/chamado-panel/serial-history", methods=["GET"])
def api_chamado_panel_serial_history():
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    from ..services.pdf_library import lookup_scale_by_serial

    serial = (request.args.get("serial") or "").strip()
    if len(serial) < 4:
        return jsonify({"success": False, "error": "Informe ao menos 4 caracteres da série."}), 400
    res = lookup_scale_by_serial(serial, limit=3)
    return jsonify({"success": True, **res})


@bp.route("/api/integration/chamado-panel/autopilot", methods=["GET", "POST"])
def api_chamado_panel_autopilot():
    """Consulta ou alterna o atendimento automático da IA para uma conversa específica."""
    if not _is_authorized_integration_read():
        return jsonify({"success": False, "error": "Token ou sessão inválida."}), 401
    if request.method == "GET":
        conv_id = request.args.get("conv_id", type=int)
        if not conv_id:
            return jsonify({"success": False, "error": "conv_id obrigatório."}), 400
        try:
            data = _proxy_bridge_json(f"/internal/autopilot-status?conv_id={conv_id}", method="GET", timeout=8)
            return jsonify({"success": True, **data})
        except Exception as exc:
            return jsonify({"success": False, "error": f"Falha ao consultar IA: {exc}"}), 502

    body = request.get_json(silent=True) or {}
    conv_id = body.get("conv_id")
    if not conv_id:
        return jsonify({"success": False, "error": "conv_id obrigatório."}), 400
    try:
        data = _proxy_bridge_json(
            "/internal/autopilot-toggle",
            method="POST",
            payload={
                "conv_id": int(conv_id),
                "enabled": bool(body.get("enabled")),
                "contact_name": str(body.get("contact_name") or ""),
            },
            timeout=10,
        )
        return jsonify({"success": True, **data})
    except Exception as exc:
        return jsonify({"success": False, "error": f"Falha ao alternar IA: {exc}"}), 502



