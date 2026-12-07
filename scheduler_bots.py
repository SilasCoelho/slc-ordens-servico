"""
scheduler_bots.py — Automação em Background (APScheduler local + compatível com run_bots.py na nuvem)
Sistema Centralizado de Gestão de Ordens de Serviço (Multi-UF e Multi-Entidade)
SLC Comércio de Produtos e Serviços Ltda
"""

from __future__ import annotations

import threading
from datetime import date, datetime
from typing import Any, Dict, List, Optional

from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from database import AgendamentoEtapa, OrdemServico, SessionLocal
from services import (
    EmailServiceAdapter,
    _coletar_destinatarios_alerta_5d,
    obter_parametro_notificacao,
    registrar_auditoria,
)

_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_INSTANCE: Optional[BackgroundScheduler] = None


def executar_varredura_expiracao_5_dias() -> Dict[str, Any]:
    hoje = date.today()
    alertas_disparados: List[str] = []

    with SessionLocal() as session:
        param = obter_parametro_notificacao(session)
        antecedencia = param.antecedencia_dias

        stmt = select(OrdemServico).where(
            OrdemServico.status_os.notin_(["Concluída", "Cancelada"]),
            OrdemServico.flag_alerta_5d_expiracao_enviado.is_(False),
        )
        ordens = list(session.execute(stmt).scalars().all())

        for os_obj in ordens:
            dias_restantes = (os_obj.data_vencimento_os - hoje).days
            if dias_restantes <= antecedencia:
                destinatarios = _coletar_destinatarios_alerta_5d(
                    session,
                    usuario_atual_email=None,
                    consultor_email=os_obj.consultor_email,
                )
                EmailServiceAdapter.enviar_email(
                    destinatarios=destinatarios,
                    assunto=f"[ALERTA DE EXPIRAÇÃO <= {antecedencia} DIAS] OS {os_obj.chave_unica}",
                    corpo=(
                        f"A Ordem de Serviço {os_obj.chave_unica} ({os_obj.uf} - {os_obj.cidade or 'N/A'}) "
                        f"está a {dias_restantes} dia(s) da data de vencimento ({os_obj.data_vencimento_os.strftime('%d/%m/%Y')}).\n"
                        f"Status atual: {os_obj.status_os}\n"
                        f"Consultor alocado: {os_obj.consultor_email or 'Não definido'}\n"
                        f"Atenção: novos agendamentos ficam bloqueados dentro da janela de {antecedencia} dias."
                    ),
                    contexto={
                        "bot": "BOT_EXPIRACAO_5D",
                        "chave_unica": os_obj.chave_unica,
                        "dias_restantes": dias_restantes,
                    },
                )
                os_obj.flag_alerta_5d_expiracao_enviado = True
                registrar_auditoria(
                    session,
                    usuario_email="bot.expiracao@slcservicos.com.br",
                    perfil_usuario="Bot Automático",
                    tabela_afetada="ordens_servico",
                    chave_registro=os_obj.chave_unica,
                    operacao="UPDATE",
                    resumo_alteracao=(
                        f"Bot de Expiração disparou alerta (<= {antecedencia}d; restam {dias_restantes}d) "
                        f"para {len(destinatarios)} destinatário(s) e marcou flag_alerta_5d_expiracao_enviado=True."
                    ),
                )
                alertas_disparados.append(os_obj.chave_unica)

        session.commit()

    return {
        "executado_em": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
        "alertas_disparados": len(alertas_disparados),
        "chaves_notificadas": alertas_disparados,
    }


def executar_varredura_lembretes_etapas() -> Dict[str, Any]:
    agora = datetime.now()
    enviados_24h: List[str] = []
    enviados_2h: List[str] = []

    with SessionLocal() as session:
        stmt = (
            select(AgendamentoEtapa)
            .options(selectinload(AgendamentoEtapa.ordem_servico))
            .where(AgendamentoEtapa.status_etapa.in_(["Agendada", "Reagendada"]))
        )
        etapas = list(session.execute(stmt).scalars().all())

        for etapa in etapas:
            os_obj = etapa.ordem_servico
            if not os_obj or os_obj.status_os in ("Concluída", "Cancelada"):
                continue

            horas_faltantes = (etapa.data_hora_inicio - agora).total_seconds() / 3600.0
            if horas_faltantes <= 0:
                continue

            destinatarios = [e for e in (os_obj.cliente_email, os_obj.consultor_email) if e]
            etiqueta = f"{os_obj.chave_unica}#E{etapa.numero_etapa}"

            if 2.0 < horas_faltantes <= 24.0 and not etapa.flag_aviso_24h_enviado:
                EmailServiceAdapter.enviar_email(
                    destinatarios=destinatarios,
                    assunto=f"[LEMBRETE 24H] Atendimento OS {os_obj.chave_unica} — Etapa {etapa.numero_etapa}",
                    corpo=(
                        f"Lembrete de atendimento agendado em aproximadamente {horas_faltantes:.1f} hora(s).\n"
                        f"OS: {os_obj.chave_unica} | Etapa: {etapa.numero_etapa}\n"
                        f"Data/Hora: {etapa.data_hora_inicio.strftime('%d/%m/%Y %H:%M')} às "
                        f"{etapa.data_hora_fim.strftime('%H:%M')}\n"
                        f"Cliente: {os_obj.cliente_nome_completo or 'N/A'}\n"
                        f"Endereço: {os_obj.cliente_endereco_completo or 'N/A'}"
                    ),
                    contexto={"bot": "BOT_LEMBRETE_24H", "etapa": etiqueta},
                )
                etapa.flag_aviso_24h_enviado = True
                registrar_auditoria(
                    session,
                    usuario_email="bot.lembretes@slcservicos.com.br",
                    perfil_usuario="Bot Automático",
                    tabela_afetada="agendamentos_etapa",
                    chave_registro=etiqueta,
                    operacao="UPDATE",
                    resumo_alteracao=f"Lembrete 24h enviado para {', '.join(destinatarios)}.",
                )
                enviados_24h.append(etiqueta)

            if 0.0 < horas_faltantes <= 2.0 and not etapa.flag_aviso_2h_enviado:
                EmailServiceAdapter.enviar_email(
                    destinatarios=destinatarios,
                    assunto=f"[LEMBRETE 2H] Atendimento Iminente OS {os_obj.chave_unica} — Etapa {etapa.numero_etapa}",
                    corpo=(
                        f"Seu atendimento ocorrerá em breve ({horas_faltantes:.1f} hora(s)).\n"
                        f"OS: {os_obj.chave_unica} | Etapa: {etapa.numero_etapa}\n"
                        f"Data/Hora: {etapa.data_hora_inicio.strftime('%d/%m/%Y %H:%M')} às "
                        f"{etapa.data_hora_fim.strftime('%H:%M')}\n"
                        f"Cliente: {os_obj.cliente_nome_completo or 'N/A'}"
                    ),
                    contexto={"bot": "BOT_LEMBRETE_2H", "etapa": etiqueta},
                )
                etapa.flag_aviso_2h_enviado = True
                registrar_auditoria(
                    session,
                    usuario_email="bot.lembretes@slcservicos.com.br",
                    perfil_usuario="Bot Automático",
                    tabela_afetada="agendamentos_etapa",
                    chave_registro=etiqueta,
                    operacao="UPDATE",
                    resumo_alteracao=f"Lembrete 2h enviado para {', '.join(destinatarios)}.",
                )
                enviados_2h.append(etiqueta)

        session.commit()

    return {
        "executado_em": datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
        "enviados_24h": len(enviados_24h),
        "etapas_24h": enviados_24h,
        "enviados_2h": len(enviados_2h),
        "etapas_2h": enviados_2h,
    }


def iniciar_scheduler_bots() -> BackgroundScheduler:
    global _SCHEDULER_INSTANCE
    with _SCHEDULER_LOCK:
        if _SCHEDULER_INSTANCE is not None and _SCHEDULER_INSTANCE.running:
            return _SCHEDULER_INSTANCE

        scheduler = BackgroundScheduler(daemon=True, timezone="America/Sao_Paulo")
        scheduler.add_job(
            executar_varredura_expiracao_5_dias,
            trigger="cron",
            hour=8,
            minute=0,
            id="bot_expiracao_5_dias",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.add_job(
            executar_varredura_lembretes_etapas,
            trigger="interval",
            hours=1,
            id="bot_lembretes_24h_2h",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.start()
        _SCHEDULER_INSTANCE = scheduler
        return scheduler


def obter_status_scheduler() -> List[Dict[str, str]]:
    if _SCHEDULER_INSTANCE is None or not _SCHEDULER_INSTANCE.running:
        return []
    return [
        {
            "id": job.id,
            "proxima_execucao": (
                job.next_run_time.strftime("%d/%m/%Y %H:%M:%S")
                if job.next_run_time
                else "Não agendado"
            ),
            "trigger": str(job.trigger),
        }
        for job in _SCHEDULER_INSTANCE.get_jobs()
    ]
