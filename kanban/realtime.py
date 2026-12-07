"""
Avisos em tempo real (WebSocket) para todas as telas: quadro atualizado e
anúncios sonoros/visuais da TV da oficina (os textos falados ficam todos aqui).
"""
import re
import threading

from flask import current_app, has_app_context

from .extensions import socketio
from .services.board import get_full_board, sanitize_board_for_tv
from .services.tts import get_neural_audio_base64, VOICE_JACSON, VOICE_RECEPTION, VOICE_OFICINA


def _emit_safe(event, *args, **kwargs):
    """Emite evento SocketIO somente se o servidor estiver inicializado."""
    if getattr(socketio, "server", None) is not None:
        try:
            socketio.emit(event, *args, **kwargs)
        except Exception:
            pass


def broadcast_board():
    """Envia o quadro completo para a equipe autenticada e o quadro sanitizado para telas públicas (TV)."""
    board = get_full_board()
    _emit_safe("board_updated", board, to="staff")
    _emit_safe("board_updated", sanitize_board_for_tv(board), to="public")
    return board


def _is_testing_context() -> bool:
    try:
        return bool(has_app_context() and current_app.config.get("TESTING"))
    except Exception:
        return False


def _announce(payload, voice=None):
    """
    Emite anúncio para a TV. Se o payload não tiver gravação de microfone (audio_base64),
    sintetiza fala neural humana de estúdio (Edge-TTS) em background para não travar
    o tempo de resposta HTTP no Kanban.
    """
    needs_tts = bool(not payload.get("audio_base64") and payload.get("tts_text"))
    chosen_voice = voice or (VOICE_JACSON if payload.get("type") == "director_call" else VOICE_RECEPTION)

    def _emit_with_tts():
        data = dict(payload)
        if needs_tts:
            neural_audio = get_neural_audio_base64(data["tts_text"], voice=chosen_voice)
            if neural_audio:
                data["audio_base64"] = neural_audio
                data["is_neural_audio"] = True
        _emit_safe("tv_announcement", data)

    # Em testes automatizados (ou sem servidor SocketIO ativo), mantém execução síncrona e determinística
    if not needs_tts or _is_testing_context() or getattr(socketio, "server", None) is None:
        _emit_with_tts()
        return

    try:
        socketio.start_background_task(_emit_with_tts)
    except Exception:
        threading.Thread(target=_emit_with_tts, daemon=True).start()


def announce_arrival(card, stage, intro=""):
    os_num = str(card.get("os_number") or "").strip()
    stage_low = str(stage or "").strip().lower()
    if "aprovad" in stage_low:
        tts_text = f"O.S. {os_num} aprovada."
    elif "não autorizado" in stage_low or "nao autorizado" in stage_low or "fechamento" in stage_low:
        tts_text = f"O.S. {os_num} não autorizada."
    elif "orçamento" in stage_low or "orcamento" in stage_low:
        tts_text = f"O.S. {os_num} para orçamento."
    else:
        tts_text = f"O.S. {os_num} para {stage}."

    _announce({
        "type": "new_arrival",
        "os_number": os_num,
        "client_name": card.get("client_name") or "",
        "equipment_type": card.get("equipment_type") or "",
        "stage": stage,
        "is_urgent": bool(card.get("is_urgent") or card.get("is_warranty")),
        "tts_text": tts_text,
    })


def _clean_tech_speech_name(tech_name):
    """Extrai o nome limpo do técnico (sem prefixos repetidos) para locução breve."""
    raw = str(tech_name or "").strip()
    clean = re.sub(r"^(?:TEC\.?|TÉC\.?|SR\.?|ADM\.?)\s+", "", raw, flags=re.IGNORECASE).strip()
    clean = re.sub(r"\s*\([^)]*\)", "", clean).strip()
    return clean.title() if clean else ""


def _finished_tts_text(os_number, tech_name):
    clean_tech = _clean_tech_speech_name(tech_name)
    if not clean_tech or clean_tech.lower() in ("oficina", "recepção", "recepcao", "sistema", "priscila"):
        return f"O.S. {os_number} finalizada."
    return f"O.S. {os_number} finalizada pelo técnico {clean_tech}."


def announce_finished_on_board(card, actor, finished_today):
    """O.S. arrastada para FINALIZADAS pela recepção."""
    os_num = str(card.get("os_number") or "").strip()
    tech_display = card.get("tech_name") or actor
    _announce({
        "type": "os_finished",
        "os_number": os_num,
        "client_name": card.get("client_name") or "",
        "tech_name": tech_display,
        "finished_today": finished_today,
        "tts_text": _finished_tts_text(os_num, card.get("tech_name")),
    })


def announce_finished_mobile(os_number, client_name, tech_name, inmetro_seal, finished_today):
    """O.S. finalizada pelo técnico no celular (QR Code)."""
    _announce({
        "type": "os_finished",
        "os_number": os_number,
        "client_name": client_name,
        "tech_name": tech_name,
        "inmetro_seal": inmetro_seal,
        "finished_today": finished_today,
        "tts_text": _finished_tts_text(os_number, tech_name),
    })


def _normalize_speech_name(tech_name):
    """Normaliza o nome do funcionário/técnico para pronúncia natural no sintetizador de voz (TTS)."""
    t_name = (tech_name or "Oficina").strip()
    if t_name.upper().startswith("TODOS"):
        return "toda a equipe da oficina"
    elif t_name.upper().startswith("SR. "):
        return "Senhor " + t_name[4:].title()
    elif t_name.upper().startswith("TEC. "):
        return "Técnico " + t_name[5:].title()
    elif t_name.upper().startswith("ADM. "):
        return t_name[5:].title()

    clean = re.sub(r"\s*\([^)]*\)", "", t_name).strip()
    return clean.title() if clean else t_name.title()


def announce_call_tech(tech_name, reason):
    speech_name = _normalize_speech_name(tech_name)
    clean_reason = (reason or "Comparecer na recepção").strip()
    if clean_reason.lower().startswith("comparecer"):
        tts_text = f"Atenção, {speech_name}. Por favor, {clean_reason.lower()}."
    else:
        tts_text = f"Atenção, {speech_name}. Por favor, comparecer na recepção: {clean_reason}."

    _announce({
        "type": "call_alert",
        "title": "CHAMADO NA RECEPÇÃO",
        "tech_name": tech_name or "Oficina",
        "reason": clean_reason,
        "is_urgent": True,
        "tts_text": tts_text,
    })


def announce_director_call(tech_name, message="", is_urgent=False, audio_base64=None, sender="Sr. Jacson"):
    """Chamado ou áudio enviado pelo Sr. Jacson para a TV da oficina."""
    title = "🚨 CHAMADO URGENTE DO SR. JACSON" if is_urgent else "📢 MENSAGEM DO SR. JACSON"
    clean_msg = (message or "").strip()
    speech_name = _normalize_speech_name(tech_name)

    if clean_msg:
        tts_text = f"Atenção, {speech_name}. Mensagem do Senhor Jacson: {clean_msg}."
    else:
        tts_text = f"Atenção, {speech_name}. Por favor, comparecer à sala do Senhor Jacson."

    is_voice_rec = bool(audio_base64)

    _announce({
        "type": "director_call",
        "title": title,
        "tech_name": tech_name or "Oficina",
        "reason": clean_msg or "Comparecer à Sala do Sr. Jacson",
        "is_urgent": bool(is_urgent),
        "tts_text": tts_text,
        "audio_base64": audio_base64,
        "is_voice_record": is_voice_rec,
        "sender": sender or "Sr. Jacson"
    }, voice=VOICE_JACSON)


def announce_bench_support(tech_name, os_number):
    _announce({
        "type": "support_alert",
        "title": "APOIO SOLICITADO NA BANCADA",
        "tech_name": tech_name,
        "os_number": os_number,
        "is_urgent": True,
        "tts_text": f"Atenção oficina. {tech_name} solicita apoio técnico na bancada para a O.S. {os_number}."
    })


def announce_timer_done(os_number, client_name, label):
    clean_label = (label or "Estufa").strip()
    ending = "Retirar equipamento da estufa." if "estufa" in clean_label.lower() else "Conferir equipamento na bancada."
    _announce({
        "type": "timer_done",
        "os_number": os_number,
        "client_name": client_name,
        "label": clean_label,
        "is_urgent": True,
        "tts_text": f"Atenção oficina! Tempo de {clean_label} concluído para a O.S. {os_number}, cliente {client_name}. {ending}"
    })


def notify_timer_started(os_number, client_name, minutes, end_time, label):
    _emit_safe("timer_started", {
        "os_number": os_number,
        "client_name": client_name,
        "minutes": minutes,
        "end_time": end_time,
        "label": label
    })


def notify_tv_mute(muted):
    _emit_safe("tv_mute_changed", {"muted": muted})


def notify_admin(payload):
    """Envia uma notificação em tempo real apenas para usuários autenticados da equipe."""
    _emit_safe("admin_notification", payload, to="staff")


def emit_tv_mini_alert(os_number, client_name, label_name, color="#EF4444"):
    """
    Envia notificação pequena e discreta para a TV da oficina quando uma O.S.
    em Orçamentos é marcada com URGÊNCIA ou EM GARANTIA.
    """
    clean_label = str(label_name or "").strip()
    payload = {
        "os_number": str(os_number or ""),
        "client_name": str(client_name or ""),
        "label_name": clean_label,
        "color": color,
        "is_urgent": "URG" in clean_label.upper(),
        "is_warranty": "GARANTIA" in clean_label.upper(),
        "message": f"O.S. {os_number} ({client_name}) marcada como {clean_label} na fila de Orçamentos!"
    }
    _emit_safe("tv_mini_alert", payload)


def format_scale_weight_speech(
    weight_kg: float | None,
    status: str = "stable",
    ok: bool = True,
    model: str = "8217",
) -> str:
    """Formata a locução natural em Português do Brasil para o teste serial de balança na TV."""
    clean_model = str(model or "8217").strip() or "8217"
    st = str(status or "").strip().lower()

    if not ok:
        if st == "no_port":
            return "Atenção! Conversor USB serial não detectado no computador da TV."
        if st == "framing_error":
            return f"Atenção! Sinal recebido com ruído na balança {clean_model}. Confira a velocidade 2400."
        return f"Atenção! Sem comunicação com a balança {clean_model} na porta serial."

    if st == "unstable":
        return f"Comunicação {clean_model} OK! Peso instável no prato, aguarde estabilizar."
    if st == "overload":
        return f"Comunicação {clean_model} OK! Sobrecarga na balança."
    if st == "negative":
        if weight_kg is not None:
            total_g = abs(int(round(float(weight_kg) * 1000)))
            kg, g = divmod(total_g, 1000)
            if kg and g:
                val = f"menos {kg} {'quilo' if kg == 1 else 'quilos'} e {g} {'grama' if g == 1 else 'gramas'}"
            elif kg:
                val = f"menos {kg} {'quilo' if kg == 1 else 'quilos'}"
            else:
                val = f"menos {g} {'grama' if g == 1 else 'gramas'}"
            return f"Comunicação {clean_model} OK! Peso negativo: {val}."
        return f"Comunicação {clean_model} OK! Peso negativo na balança."
    if st == "raw" or weight_kg is None:
        return f"Comunicação {clean_model} OK! Dados recebidos na porta serial."

    total_g = int(round(float(weight_kg) * 1000))
    if total_g == 0:
        return f"Comunicação {clean_model} OK! Balança zerada, zero quilos."

    neg_prefix = "menos " if total_g < 0 else ""
    kg, g = divmod(abs(total_g), 1000)
    if kg and g:
        val = f"{neg_prefix}{kg} {'quilo' if kg == 1 else 'quilos'} e {g} {'grama' if g == 1 else 'gramas'}"
    elif kg:
        val = f"{neg_prefix}{kg} {'quilo' if kg == 1 else 'quilos'}"
    else:
        val = f"{neg_prefix}{g} {'grama' if g == 1 else 'gramas'}"
    return f"Comunicação {clean_model} OK! Peso: {val}."


def announce_scale_test(
    ok: bool,
    status: str = "stable",
    weight_kg: float | None = None,
    weight_formatted: str = "",
    port: str = "",
    baudrate: int = 2400,
    raw_text: str = "",
    raw_hex: str = "",
    message: str = "",
    model: str = "8217",
    test_id: str = "",
):
    """Emite o pop-up gigante + locução neural na TV para o teste de comunicação serial (ex.: Toledo 8217)."""
    clean_model = str(model or "8217").strip()[:32] or "8217"
    clean_status = str(status or ("stable" if ok else "timeout")).strip().lower()[:32]
    clean_port = str(port or "").strip()[:32]
    try:
        clean_baud = int(baudrate or 2400)
    except (TypeError, ValueError):
        clean_baud = 2400

    parsed_kg = None
    if weight_kg is not None and weight_kg != "":
        try:
            parsed_kg = round(float(weight_kg), 4)
        except (TypeError, ValueError):
            parsed_kg = None

    clean_weight_fmt = str(weight_formatted or "").strip()[:40]
    if not clean_weight_fmt and parsed_kg is not None:
        clean_weight_fmt = f"{parsed_kg:.3f}".replace(".", ",") + " kg"

    tts_text = format_scale_weight_speech(
        weight_kg=parsed_kg,
        status=clean_status,
        ok=bool(ok),
        model=clean_model,
    )

    payload = {
        "type": "scale_test",
        "ok": bool(ok),
        "status": clean_status,
        "model": clean_model,
        "weight_kg": parsed_kg,
        "weight_formatted": clean_weight_fmt,
        "port": clean_port,
        "baudrate": clean_baud,
        "raw_text": str(raw_text or "").strip()[:80],
        "raw_hex": str(raw_hex or "").strip()[:120],
        "message": str(message or "").strip()[:180],
        "test_id": str(test_id or "").strip()[:64],
        "is_urgent": not bool(ok),
        "tts_text": tts_text,
    }
    _announce(payload, voice=VOICE_OFICINA)
    return payload


def emit_mgv_load_progress(model: str, ip: str, address: int | str, message: str = ""):
    """Mostra faixa azul discreta no topo da TV assim que uma balança Prix entra na rede e inicia carga MGV 7."""
    clean_model = str(model or "Balança Prix").strip()[:60]
    clean_ip = str(ip or "").strip()[:32]
    clean_addr = str(address or "").strip().zfill(2)[:6]
    _emit_safe("tv_mgv_progress", {
        "model": clean_model,
        "ip": clean_ip,
        "address": clean_addr,
        "message": str(message or "").strip()[:180] or f"{clean_model} ({clean_ip}) detectada na rede! Enviando carga MGV 7...",
    })


def announce_mgv_load(
    ok: bool,
    model: str = "Prix 5",
    ip: str = "",
    address: int | str = "",
    port: int = 9000,
    duration_s: float | None = None,
    firmware: str = "",
    display_message: str = "TESTE REALIZADO COM SUCESSO",
    status_code: int | None = None,
    status_label: str = "",
    message: str = "",
):
    """Emite o pop-up gigante + locução neural na TV ao concluir (ou falhar) a carga automática MGV 7."""
    clean_model = str(model or "Balança Prix").strip()[:60]
    clean_ip = str(ip or "").strip()[:32]
    clean_addr = str(address or "").strip().zfill(2)[:6] if str(address or "").strip() else ""
    last_octet = clean_ip.split(".")[-1] if "." in clean_ip else clean_ip
    clean_fw = str(firmware or "").strip()[:24]
    clean_disp = str(display_message or "TESTE REALIZADO COM SUCESSO").strip()[:80]
    clean_label = str(status_label or ("Sucesso na comunicação" if ok else "Falha na comunicação")).strip()[:80]

    speech_model = (
        clean_model
        .replace("Prix4", "Prix 4")
        .replace("(V7.xx)", "versão 7")
        .replace("(V8.xx)", "versão 8")
        .replace("(V9.xx)", "versão 9")
        .replace("(V8.0)", "versão 8")
        .replace("(V9.0)", "versão 9")
        .replace("(V8.6)", "versão 8 ponto 6")
        .replace("(V8.8)", "versão 8 ponto 8")
        .replace("(V8.9)", "versão 8 ponto 9")
    )

    if ok:
        tts_text = (
            f"Carga concluída com sucesso na {speech_model}, IP {last_octet}! "
            f"Produto código 1 e mensagem gravados no visor."
        )
    elif status_code == 15:
        tts_text = (
            f"Atenção! A balança {speech_model}, IP {last_octet}, precisa de atualização de firmware no MGV 7."
        )
    else:
        tts_text = (
            f"Atenção! Falha na carga da {speech_model}, IP {last_octet}. "
            f"Verifique o endereço {clean_addr or ''} e o modelo configurado."
        )

    parsed_dur = None
    if duration_s is not None and duration_s != "":
        try:
            parsed_dur = round(float(duration_s), 1)
        except (TypeError, ValueError):
            parsed_dur = None

    payload = {
        "type": "mgv_load",
        "ok": bool(ok),
        "model": clean_model,
        "ip": clean_ip,
        "address": clean_addr,
        "port": int(port or 9000),
        "duration_s": parsed_dur,
        "firmware": clean_fw,
        "display_message": clean_disp,
        "status_code": status_code,
        "status_label": clean_label,
        "message": str(message or "").strip()[:180],
        "is_urgent": not bool(ok),
        "tts_text": tts_text,
    }
    _announce(payload, voice=VOICE_OFICINA)
    return payload




