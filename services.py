"""
services.py — Camada de Regras de Negócio, LGPD, Cofre Persistente (Neon/SQLite) e Adaptadores
Sistema Centralizado de Gestão de Ordens de Serviço (Multi-UF e Multi-Entidade)
SLC Comércio de Produtos e Serviços Ltda
"""

from __future__ import annotations

import io
import json
import os
import re
import smtplib
from datetime import date, datetime
from decimal import Decimal
from email.message import EmailMessage
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd
from openpyxl.styles import Alignment, Font, PatternFill
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from database import (
    BASE_DIR,
    IS_SQLITE,
    OPERACOES_AUDITORIA,
    PERFIS_ACESSO,
    STATUS_OS_VALIDOS,
    STORAGE_DIR,
    UFS_BRASIL,
    AgendamentoEtapa,
    AnexoFiscalOS,
    ArquivoCofre,
    InstituicaoPadrao,
    LogAuditoria,
    NotificacaoSandbox,
    OrdemServico,
    ParametroNotificacao,
    ParametroSequencia,
    SessionLocal,
    UsuarioSistema,
    _obter_config,
    hash_senha,
    verificar_senha,
)

GOOGLE_CREDENTIALS_FILE = BASE_DIR / "credentials.json"
MAX_UPLOAD_MB = 5
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024


# =============================================================================
# EXCEÇÃO DE REGRAS DE NEGÓCIO
# =============================================================================
class BusinessRuleError(Exception):
    """Exceção levantada quando uma regra de negócio ou portão de validação é violado."""


# =============================================================================
# RBAC E LGPD (MASCARAMENTO E CONTROLE DE PERMISSÕES)
# =============================================================================
def mascarar_cpf(cpf: Optional[str], perfil_acesso: str) -> str:
    """
    Aplica conformidade LGPD no CPF do cliente final:
    - Gestor Geral visualiza o CPF sem máscara.
    - Demais perfis visualizam estritamente no padrão '***.XXX.XXX-**'.
    """
    if not cpf:
        return "—"
    if perfil_acesso == "Gestor Geral":
        return cpf
    digitos = re.sub(r"\D", "", cpf)
    if len(digitos) == 11:
        return f"***.{digitos[3:6]}.{digitos[6:9]}-**"
    return "***.***.***-**"


def pode_ver_financeiro_completo(perfil_acesso: str) -> bool:
    return perfil_acesso in ("Gestor Geral", "Emissor de Notas Fiscais", "Cadastrador", "Agendador")


def pode_ver_valores_totais_os(perfil_acesso: str) -> bool:
    return perfil_acesso in ("Gestor Geral", "Emissor de Notas Fiscais")


def pode_criar_ou_editar_os(perfil_acesso: str) -> bool:
    return perfil_acesso in ("Gestor Geral", "Cadastrador")


def pode_gerenciar_etapas(perfil_acesso: str) -> bool:
    return perfil_acesso in ("Gestor Geral", "Agendador")


def pode_executar_etapa(perfil_acesso: str) -> bool:
    return perfil_acesso in ("Gestor Geral", "Consultor Independente", "Agendador")


def pode_gerenciar_cofre_fiscal(perfil_acesso: str) -> bool:
    return perfil_acesso in ("Gestor Geral", "Emissor de Notas Fiscais")


def pode_administrar_sistema(perfil_acesso: str) -> bool:
    return perfil_acesso == "Gestor Geral"


# =============================================================================
# COFRE DE ARQUIVOS PERSISTENTE (ADAPTER PATTERN — NEON/DB AGORA, GOOGLE DRIVE DEPOIS)
# =============================================================================
class StorageVaultService:
    """
    Centraliza o salvamento e leitura de arquivos da OS.
    - Fase 1 (Atual): persiste na tabela `arquivos_cofre` (funciona no Neon/Streamlit Cloud
      sem perda em disco efêmero) e espelha em `/storage/OS_<chave>/...` quando em SQLite local.
    - Fase 2 (Futura): basta substituir esta classe pelo adaptador Google Drive API sem alterar
      telas ou regras de negócio.
    """

    @staticmethod
    def _sanitizar_nome(filename: str) -> str:
        nome = Path(filename).name
        nome = re.sub(r"[^a-zA-Z0-9._-]", "_", nome)
        return nome or "arquivo.bin"

    @classmethod
    def salvar_arquivo(
        cls,
        chave_unica: str,
        categoria: str,
        filename: str,
        conteudo: bytes,
    ) -> str:
        if len(conteudo) > MAX_UPLOAD_BYTES:
            raise BusinessRuleError(
                f"Arquivo '{filename}' excede o limite de {MAX_UPLOAD_MB} MB permitido nesta fase "
                f"(tamanho enviado: {len(conteudo) / (1024 * 1024):.2f} MB)."
            )

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        nome_seguro = f"{timestamp}_{cls._sanitizar_nome(filename)}"
        referencia = f"vault://OS_{chave_unica}/{categoria}/{nome_seguro}"

        with SessionLocal() as vault_session:
            vault_session.add(
                ArquivoCofre(
                    referencia_logica=referencia,
                    chave_unica=chave_unica,
                    categoria=categoria,
                    nome_arquivo=nome_seguro,
                    tamanho_bytes=len(conteudo),
                    conteudo_binario=conteudo,
                )
            )
            vault_session.commit()

        # Espelho local conveniente para desenvolvimento em SQLite
        if IS_SQLITE:
            pasta_destino = STORAGE_DIR / f"OS_{chave_unica}" / categoria
            pasta_destino.mkdir(parents=True, exist_ok=True)
            (pasta_destino / nome_seguro).write_bytes(conteudo)

        return referencia

    @classmethod
    def ler_arquivo(cls, referencia: Optional[str]) -> Optional[Tuple[str, bytes]]:
        """Recupera (nome_arquivo, bytes) a partir da referência lógica no cofre."""
        if not referencia:
            return None
        with SessionLocal() as vault_session:
            arq = vault_session.execute(
                select(ArquivoCofre).where(ArquivoCofre.referencia_logica == referencia)
            ).scalar_one_or_none()
            if arq:
                return arq.nome_arquivo, arq.conteudo_binario
        # Fallback para caminho local legado (se existir em disco)
        p = Path(referencia)
        if p.exists() and p.is_file():
            return p.name, p.read_bytes()
        return None


# =============================================================================
# LOGS DE SANDBOX PERSISTENTES (BANCO DE DADOS — SOBREVIVE A REINÍCIOS NA NUVEM)
# =============================================================================
class SandboxNotificationStore:
    """Persiste eventos de e-mail e Google Calendar na tabela notificacoes_sandbox."""

    @staticmethod
    def registrar(canal: str, acao: str, destinatarios: List[str], assunto: str, detalhes: Dict[str, Any]) -> None:
        with SessionLocal() as log_session:
            log_session.add(
                NotificacaoSandbox(
                    timestamp=datetime.now(),
                    canal=canal,
                    acao=acao,
                    destinatarios=", ".join(destinatarios),
                    assunto=assunto,
                    detalhes_json=json.dumps(detalhes, ensure_ascii=False),
                )
            )
            log_session.commit()

    @staticmethod
    def listar(limite: int = 100) -> List[Dict[str, Any]]:
        with SessionLocal() as log_session:
            registros = list(
                log_session.execute(
                    select(NotificacaoSandbox)
                    .order_by(NotificacaoSandbox.timestamp.desc())
                    .limit(limite)
                )
                .scalars()
                .all()
            )
        return [
            {
                "timestamp": r.timestamp.strftime("%d/%m/%Y %H:%M:%S"),
                "canal": r.canal,
                "acao": r.acao,
                "destinatarios": [d.strip() for d in r.destinatarios.split(",") if d.strip()],
                "assunto": r.assunto,
                "detalhes": json.loads(r.detalhes_json) if r.detalhes_json else {},
            }
            for r in registros
        ]


# =============================================================================
# ADAPTADORES EXTERNOS (ADAPTER PATTERN — EMAIL & GOOGLE CALENDAR DUAL SYNC)
# =============================================================================
class EmailServiceAdapter:
    """
    Adaptador de envio de e-mail SMTP/Gmail.
    Lê SMTP_HOST/SMTP_PORT/SMTP_USER/SMTP_PASS de variáveis de ambiente ou st.secrets;
    se ausentes, opera automaticamente em modo Sandbox/Mock.
    """

    @staticmethod
    def enviar_email(
        destinatarios: Sequence[str],
        assunto: str,
        corpo: str,
        contexto: Optional[Dict[str, Any]] = None,
    ) -> str:
        lista_limpa = sorted({d.strip() for d in destinatarios if d and d.strip()})
        if not lista_limpa:
            return "SKIPPED_NO_RECIPIENTS"

        smtp_host = _obter_config("SMTP_HOST")
        smtp_port = int(_obter_config("SMTP_PORT", "587") or "587")
        smtp_user = _obter_config("SMTP_USER")
        smtp_pass = _obter_config("SMTP_PASS")

        if smtp_host and smtp_user and smtp_pass:
            try:
                msg = EmailMessage()
                msg["Subject"] = assunto
                msg["From"] = smtp_user
                msg["To"] = ", ".join(lista_limpa)
                msg.set_content(corpo)
                with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
                    server.starttls()
                    server.login(smtp_user, smtp_pass)
                    server.send_message(msg)
                SandboxNotificationStore.registrar(
                    canal="EMAIL_SMTP",
                    acao="SENT",
                    destinatarios=lista_limpa,
                    assunto=assunto,
                    detalhes={"corpo": corpo, **(contexto or {})},
                )
                return "SENT_SMTP"
            except Exception as exc:
                SandboxNotificationStore.registrar(
                    canal="EMAIL_FALLBACK_MOCK",
                    acao="FALLBACK_LOGGED",
                    destinatarios=lista_limpa,
                    assunto=assunto,
                    detalhes={"erro_smtp": str(exc), "corpo": corpo, **(contexto or {})},
                )
                return "SANDBOX_FALLBACK"

        SandboxNotificationStore.registrar(
            canal="EMAIL_SANDBOX_MOCK",
            acao="MOCK_SENT",
            destinatarios=lista_limpa,
            assunto=assunto,
            detalhes={"corpo": corpo, **(contexto or {})},
        )
        return "MOCK_SENT"


class GoogleCalendarAdapter:
    """
    Adaptador para Google Calendar API (Dual Sync: Agenda Central + Agenda do Consultor).
    Se `credentials.json` não existir, opera em modo Sandbox/Mock preservando IDs sem duplicação.
    """

    CALENDARIO_CENTRAL_ID = os.getenv("SLC_CENTRAL_CALENDAR_ID", "central.operacoes@slcservicos.com.br")

    @classmethod
    def modo_operacao(cls) -> str:
        return "PRODUCTION" if GOOGLE_CREDENTIALS_FILE.exists() else "SANDBOX_MOCK"

    @classmethod
    def sincronizar_etapa(
        cls,
        os_obj: OrdemServico,
        etapa: AgendamentoEtapa,
        consultor_calendar_id: Optional[str],
        operacao: str = "UPSERT",
    ) -> Tuple[str, str]:
        event_id_central = etapa.google_event_id_central or f"evt_central_{os_obj.chave_unica}_{etapa.numero_etapa}"
        event_id_consultor = etapa.google_event_id_consultor or f"evt_consultor_{os_obj.chave_unica}_{etapa.numero_etapa}"
        cal_consultor = consultor_calendar_id or os_obj.consultor_email or "consultor_sem_agenda"

        resumo = f"[OS {os_obj.chave_unica}] Etapa {etapa.numero_etapa} — {os_obj.instituicao_demandante_livre or os_obj.uf}"
        payload = {
            "operacao": operacao,
            "chave_unica": os_obj.chave_unica,
            "numero_etapa": etapa.numero_etapa,
            "inicio": etapa.data_hora_inicio.isoformat(timespec="minutes"),
            "fim": etapa.data_hora_fim.isoformat(timespec="minutes"),
            "calendario_central": cls.CALENDARIO_CENTRAL_ID,
            "event_id_central": event_id_central,
            "calendario_consultor": cal_consultor,
            "event_id_consultor": event_id_consultor,
            "modo": cls.modo_operacao(),
        }

        if GOOGLE_CREDENTIALS_FILE.exists():
            try:
                from google.oauth2 import service_account
                from googleapiclient.discovery import build

                creds = service_account.Credentials.from_service_account_file(
                    str(GOOGLE_CREDENTIALS_FILE),
                    scopes=["https://www.googleapis.com/auth/calendar"],
                )
                service = build("calendar", "v3", credentials=creds, cache_discovery=False)
                body = {
                    "summary": resumo,
                    "description": f"Cliente: {os_obj.cliente_nome_completo or 'N/A'} | Cidade/UF: {os_obj.cidade}/{os_obj.uf}",
                    "start": {"dateTime": etapa.data_hora_inicio.isoformat(), "timeZone": "America/Sao_Paulo"},
                    "end": {"dateTime": etapa.data_hora_fim.isoformat(), "timeZone": "America/Sao_Paulo"},
                }
                for cal_id, existing_id, attr in (
                    (cls.CALENDARIO_CENTRAL_ID, etapa.google_event_id_central, "central"),
                    (cal_consultor, etapa.google_event_id_consultor, "consultor"),
                ):
                    if existing_id and not existing_id.startswith("mock_") and not existing_id.startswith("evt_"):
                        updated = service.events().update(calendarId=cal_id, eventId=existing_id, body=body).execute()
                        new_id = updated.get("id", existing_id)
                    else:
                        created = service.events().insert(calendarId=cal_id, body=body).execute()
                        new_id = created.get("id", event_id_central if attr == "central" else event_id_consultor)
                    if attr == "central":
                        event_id_central = new_id
                    else:
                        event_id_consultor = new_id

                payload["event_id_central"] = event_id_central
                payload["event_id_consultor"] = event_id_consultor
                SandboxNotificationStore.registrar(
                    canal="GOOGLE_CALENDAR_API",
                    acao=operacao,
                    destinatarios=[cls.CALENDARIO_CENTRAL_ID, cal_consultor],
                    assunto=resumo,
                    detalhes=payload,
                )
                return event_id_central, event_id_consultor
            except Exception as exc:
                payload["fallback_erro"] = str(exc)

        if not etapa.google_event_id_central:
            event_id_central = f"mock_evt_central_{os_obj.chave_unica}_{etapa.numero_etapa}"
        if not etapa.google_event_id_consultor:
            event_id_consultor = f"mock_evt_consultor_{os_obj.chave_unica}_{etapa.numero_etapa}"

        payload["event_id_central"] = event_id_central
        payload["event_id_consultor"] = event_id_consultor
        SandboxNotificationStore.registrar(
            canal="GOOGLE_CALENDAR_SANDBOX",
            acao=f"DUAL_SYNC_{operacao}",
            destinatarios=[cls.CALENDARIO_CENTRAL_ID, cal_consultor],
            assunto=resumo,
            detalhes=payload,
        )
        return event_id_central, event_id_consultor


# =============================================================================
# AUDITORIA LGPD E CHAVE ÚNICA ATÔMICA
# =============================================================================
def registrar_auditoria(
    session: Session,
    usuario_email: str,
    perfil_usuario: str,
    tabela_afetada: str,
    chave_registro: str,
    operacao: str,
    resumo_alteracao: str,
) -> LogAuditoria:
    if operacao not in OPERACOES_AUDITORIA:
        raise ValueError(f"Operação de auditoria inválida: {operacao}")
    log = LogAuditoria(
        data_hora=datetime.now(),
        usuario_email=usuario_email,
        perfil_usuario=perfil_usuario,
        tabela_afetada=tabela_afetada,
        chave_registro=str(chave_registro),
        operacao=operacao,
        resumo_alteracao=resumo_alteracao,
    )
    session.add(log)
    return log


def gerar_chave_unica_atomica(session: Session) -> str:
    """
    Incremento transacional em parametros_sequencia (id_parametro='SEQ_OS').
    Em PostgreSQL/Neon usa SELECT ... FOR UPDATE para travamento atômico contra colisões simultâneas.
    """
    stmt = select(ParametroSequencia).where(ParametroSequencia.id_parametro == "SEQ_OS")
    if not IS_SQLITE:
        stmt = stmt.with_for_update()
    seq = session.execute(stmt).scalar_one_or_none()
    if seq is None:
        seq = ParametroSequencia(id_parametro="SEQ_OS", ultimo_numero=0)
        session.add(seq)
        session.flush()
    seq.ultimo_numero += 1
    session.flush()
    return f"{seq.ultimo_numero:09d}"


def obter_parametro_notificacao(session: Session, id_parametro: str = "ALERTA_EXPIRACAO_OS") -> ParametroNotificacao:
    param = session.get(ParametroNotificacao, id_parametro)
    if param is None:
        param = ParametroNotificacao(id_parametro=id_parametro, emails_adicionais_csv="", antecedencia_dias=5)
        session.add(param)
        session.flush()
    return param


def _coletar_destinatarios_alerta_5d(
    session: Session,
    usuario_atual_email: Optional[str] = None,
    consultor_email: Optional[str] = None,
) -> List[str]:
    destinatarios = set()
    if usuario_atual_email:
        destinatarios.add(usuario_atual_email)
    if consultor_email:
        destinatarios.add(consultor_email)

    gestores_e_cadastradores = session.execute(
        select(UsuarioSistema.email_login).where(
            UsuarioSistema.ativo.is_(True),
            UsuarioSistema.perfil_acesso.in_(["Gestor Geral", "Cadastrador"]),
        )
    ).scalars().all()
    destinatarios.update(gestores_e_cadastradores)

    param = obter_parametro_notificacao(session)
    if param.emails_adicionais_csv:
        for email in param.emails_adicionais_csv.split(","):
            if email.strip():
                destinatarios.add(email.strip())

    return sorted(destinatarios)


# =============================================================================
# AUTENTICAÇÃO E CRUD ADMINISTRATIVO
# =============================================================================
def autenticar_usuario(session: Session, email: str, senha: str) -> Optional[UsuarioSistema]:
    usuario = session.get(UsuarioSistema, email.strip().lower())
    if usuario and usuario.ativo and verificar_senha(senha, usuario.senha_hash):
        return usuario
    return None


def listar_usuarios(session: Session, apenas_ativos: bool = False, perfil: Optional[str] = None) -> List[UsuarioSistema]:
    stmt = select(UsuarioSistema).order_by(UsuarioSistema.nome_completo)
    if apenas_ativos:
        stmt = stmt.where(UsuarioSistema.ativo.is_(True))
    if perfil:
        stmt = stmt.where(UsuarioSistema.perfil_acesso == perfil)
    return list(session.execute(stmt).scalars().all())


def salvar_usuario(
    session: Session,
    ator: UsuarioSistema,
    email_login: str,
    nome_completo: str,
    perfil_acesso: str,
    telefone: Optional[str],
    google_calendar_id: Optional[str],
    ativo: bool = True,
    senha_plana: Optional[str] = None,
) -> UsuarioSistema:
    if not pode_administrar_sistema(ator.perfil_acesso):
        raise BusinessRuleError("Apenas o perfil 'Gestor Geral' pode gerenciar usuários do sistema.")

    email_norm = email_login.strip().lower()
    if not email_norm or "@" not in email_norm:
        raise BusinessRuleError("Informe um e-mail de login válido.")
    if perfil_acesso not in PERFIS_ACESSO:
        raise BusinessRuleError(f"Perfil de acesso inválido: {perfil_acesso}")
    if perfil_acesso == "Consultor Independente" and not (telefone and telefone.strip()):
        raise BusinessRuleError("O campo 'Telefone' é obrigatório para o perfil 'Consultor Independente'.")

    usuario = session.get(UsuarioSistema, email_norm)
    is_novo = usuario is None
    if is_novo:
        usuario = UsuarioSistema(
            email_login=email_norm,
            nome_completo=nome_completo.strip(),
            senha_hash=hash_senha(senha_plana or "slc123"),
            perfil_acesso=perfil_acesso,
            telefone=(telefone or "").strip() or None,
            google_calendar_id=(google_calendar_id or "").strip() or (email_norm if perfil_acesso == "Consultor Independente" else None),
            ativo=ativo,
        )
        session.add(usuario)
    else:
        usuario.nome_completo = nome_completo.strip()
        usuario.perfil_acesso = perfil_acesso
        usuario.telefone = (telefone or "").strip() or None
        usuario.google_calendar_id = (google_calendar_id or "").strip() or None
        usuario.ativo = ativo
        if senha_plana:
            usuario.senha_hash = hash_senha(senha_plana)

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "usuarios_sistema",
        email_norm,
        "CREATE" if is_novo else "UPDATE",
        f"{'Criação' if is_novo else 'Atualização'} do usuário {nome_completo} ({perfil_acesso}, ativo={ativo}).",
    )
    session.commit()
    return usuario


def listar_instituicoes(session: Session, apenas_ativas: bool = False) -> List[InstituicaoPadrao]:
    stmt = select(InstituicaoPadrao).order_by(InstituicaoPadrao.nome_instituicao_padrao)
    if apenas_ativas:
        stmt = stmt.where(InstituicaoPadrao.ativo.is_(True))
    return list(session.execute(stmt).scalars().all())


def salvar_instituicao(
    session: Session,
    ator: UsuarioSistema,
    nome_instituicao_padrao: str,
    uf_sede: str,
    ativo: bool = True,
    id_instituicao: Optional[int] = None,
) -> InstituicaoPadrao:
    if not pode_administrar_sistema(ator.perfil_acesso):
        raise BusinessRuleError("Apenas o perfil 'Gestor Geral' pode gerenciar instituições padrão.")
    if not nome_instituicao_padrao.strip():
        raise BusinessRuleError("Informe o nome da instituição padrão.")
    if uf_sede not in UFS_BRASIL:
        raise BusinessRuleError(f"UF inválida: {uf_sede}")

    is_novo = id_instituicao is None
    if is_novo:
        inst = InstituicaoPadrao(
            nome_instituicao_padrao=nome_instituicao_padrao.strip(),
            uf_sede=uf_sede,
            ativo=ativo,
        )
        session.add(inst)
        session.flush()
    else:
        inst = session.get(InstituicaoPadrao, id_instituicao)
        if inst is None:
            raise BusinessRuleError("Instituição padrão não encontrada.")
        inst.nome_instituicao_padrao = nome_instituicao_padrao.strip()
        inst.uf_sede = uf_sede
        inst.ativo = ativo

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "instituicoes_padrao",
        str(inst.id_instituicao),
        "CREATE" if is_novo else "UPDATE",
        f"{'Criação' if is_novo else 'Atualização'} da instituição '{inst.nome_instituicao_padrao}' ({uf_sede}).",
    )
    session.commit()
    return inst


def atualizar_parametros_notificacao(
    session: Session,
    ator: UsuarioSistema,
    emails_adicionais_csv: str,
    antecedencia_dias: int,
) -> ParametroNotificacao:
    if not pode_administrar_sistema(ator.perfil_acesso):
        raise BusinessRuleError("Apenas o perfil 'Gestor Geral' pode alterar parâmetros de notificação.")
    if antecedencia_dias < 1 or antecedencia_dias > 90:
        raise BusinessRuleError("A antecedência de alerta deve estar entre 1 e 90 dias.")

    param = obter_parametro_notificacao(session)
    param.emails_adicionais_csv = emails_adicionais_csv.strip()
    param.antecedencia_dias = int(antecedencia_dias)

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "parametros_notificacao",
        param.id_parametro,
        "UPDATE",
        f"Parâmetros atualizados: antecedencia_dias={antecedencia_dias}, emails_adicionais='{param.emails_adicionais_csv}'.",
    )
    session.commit()
    return param


# =============================================================================
# ORDENS DE SERVIÇO (ABERTURA, LISTAGEM RLS E MÁQUINA DE ESTADOS)
# =============================================================================
def criar_ordem_servico(
    session: Session,
    ator: UsuarioSistema,
    dados: Dict[str, Any],
    documento_entrada_bytes: Optional[bytes] = None,
    documento_entrada_filename: Optional[str] = None,
) -> OrdemServico:
    if not pode_criar_ou_editar_os(ator.perfil_acesso):
        raise BusinessRuleError("Seu perfil não possui permissão para abrir novas Ordens de Serviço.")

    registro_legado = bool(dados.get("registro_legado", False))
    uf = dados.get("uf", "")
    if uf not in UFS_BRASIL:
        raise BusinessRuleError("Selecione uma UF válida dentre as 27 UFs do Brasil.")

    data_vencimento = dados.get("data_vencimento_os")
    if not isinstance(data_vencimento, date):
        raise BusinessRuleError("A data de vencimento da OS é obrigatória.")

    consultor_email = (dados.get("consultor_email") or "").strip().lower() or None
    if consultor_email:
        consultor = session.get(UsuarioSistema, consultor_email)
        if not consultor or consultor.perfil_acesso != "Consultor Independente" or not consultor.ativo:
            raise BusinessRuleError(
                "O consultor selecionado deve ser um usuário ativo com perfil 'Consultor Independente'."
            )

    if not registro_legado:
        obrigatorios = {
            "cidade": "Cidade",
            "instituicao_demandante_livre": "Instituição Demandante (texto livre)",
            "id_instituicao_padrao": "Instituição Padrão",
            "consultor_email": "Consultor Responsável",
            "cliente_nome_completo": "Nome Completo do Cliente",
            "cliente_email": "E-mail do Cliente",
            "cliente_telefone": "Telefone do Cliente",
            "cliente_endereco_completo": "Endereço Completo do Cliente",
            "cliente_cpf": "CPF do Cliente",
        }
        faltantes = [label for campo, label in obrigatorios.items() if not dados.get(campo)]
        if faltantes:
            raise BusinessRuleError(f"Campos obrigatórios não preenchidos: {', '.join(faltantes)}.")
        if not documento_entrada_bytes or not documento_entrada_filename:
            raise BusinessRuleError(
                "O upload do Documento de Entrada (OS/Contrato) é obrigatório para registros não-legado."
            )
        if float(dados.get("tempo_total_os_horas") or 0) <= 0:
            raise BusinessRuleError("O Tempo Total da OS (horas) deve ser maior que zero.")

    chave_unica = gerar_chave_unica_atomica(session)
    doc_path: Optional[str] = None
    if documento_entrada_bytes and documento_entrada_filename:
        doc_path = StorageVaultService.salvar_arquivo(
            chave_unica=chave_unica,
            categoria="entrada",
            filename=documento_entrada_filename,
            conteudo=documento_entrada_bytes,
        )

    nova_os = OrdemServico(
        chave_unica=chave_unica,
        data_hora_abertura=datetime.now(),
        registro_legado=registro_legado,
        uf=uf,
        cidade=(dados.get("cidade") or "").strip() or None,
        instituicao_demandante_livre=(dados.get("instituicao_demandante_livre") or "").strip() or None,
        id_instituicao_padrao=dados.get("id_instituicao_padrao") or None,
        documento_entrada_path=doc_path,
        codigo_sgf_contratacao=(dados.get("codigo_sgf_contratacao") or "").strip() or None,
        consultor_email=consultor_email,
        status_os="Cadastrada",
        data_vencimento_os=data_vencimento,
        tempo_total_os_horas=float(dados.get("tempo_total_os_horas") or 0.0),
        data_previsao_pagamento=dados.get("data_previsao_pagamento"),
        valor_fixo_os=Decimal(str(dados.get("valor_fixo_os") or "0.00")).quantize(Decimal("0.01")),
        cliente_nome_completo=(dados.get("cliente_nome_completo") or "").strip() or None,
        cliente_email=(dados.get("cliente_email") or "").strip() or None,
        cliente_telefone=(dados.get("cliente_telefone") or "").strip() or None,
        cliente_endereco_completo=(dados.get("cliente_endereco_completo") or "").strip() or None,
        cliente_cpf=(dados.get("cliente_cpf") or "").strip() or None,
        flag_alerta_5d_expiracao_enviado=False,
        observacoes=(dados.get("observacoes") or "").strip() or None,
    )
    session.add(nova_os)

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "ordens_servico",
        chave_unica,
        "CREATE",
        f"Abertura da OS {chave_unica} (UF={uf}, legado={registro_legado}, vencimento={data_vencimento}).",
    )
    session.commit()
    return nova_os


def atualizar_dados_gerais_os(
    session: Session,
    ator: UsuarioSistema,
    chave_unica: str,
    dados: Dict[str, Any],
) -> OrdemServico:
    if not pode_criar_ou_editar_os(ator.perfil_acesso):
        raise BusinessRuleError("Seu perfil não possui permissão para editar dados gerais da OS.")

    os_obj = session.get(OrdemServico, chave_unica)
    if not os_obj:
        raise BusinessRuleError(f"OS {chave_unica} não encontrada.")

    if "consultor_email" in dados and dados["consultor_email"]:
        consultor = session.get(UsuarioSistema, dados["consultor_email"])
        if not consultor or consultor.perfil_acesso != "Consultor Independente" or not consultor.ativo:
            raise BusinessRuleError("Consultor selecionado inválido ou inativo.")
        os_obj.consultor_email = consultor.email_login

    campos_editaveis = (
        "uf",
        "cidade",
        "instituicao_demandante_livre",
        "id_instituicao_padrao",
        "codigo_sgf_contratacao",
        "data_vencimento_os",
        "tempo_total_os_horas",
        "data_previsao_pagamento",
        "cliente_nome_completo",
        "cliente_email",
        "cliente_telefone",
        "cliente_endereco_completo",
        "observacoes",
    )
    for campo in campos_editaveis:
        if campo in dados:
            setattr(os_obj, campo, dados[campo])

    if "valor_fixo_os" in dados and dados["valor_fixo_os"] is not None:
        os_obj.valor_fixo_os = Decimal(str(dados["valor_fixo_os"])).quantize(Decimal("0.01"))

    if "cliente_cpf" in dados and ator.perfil_acesso == "Gestor Geral" and dados["cliente_cpf"]:
        os_obj.cliente_cpf = dados["cliente_cpf"].strip()

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "ordens_servico",
        chave_unica,
        "UPDATE",
        f"Atualização de dados gerais da OS {chave_unica}.",
    )
    session.commit()
    return os_obj


def listar_ordens_servico(
    session: Session,
    usuario: UsuarioSistema,
    ufs: Optional[Sequence[str]] = None,
    status_list: Optional[Sequence[str]] = None,
    data_inicio: Optional[date] = None,
    data_fim: Optional[date] = None,
) -> List[OrdemServico]:
    stmt = (
        select(OrdemServico)
        .options(
            selectinload(OrdemServico.etapas),
            selectinload(OrdemServico.anexos_fiscais),
            selectinload(OrdemServico.instituicao_padrao),
            selectinload(OrdemServico.consultor),
        )
        .order_by(OrdemServico.chave_unica.desc())
    )

    if usuario.perfil_acesso == "Consultor Independente":
        stmt = stmt.where(OrdemServico.consultor_email == usuario.email_login)
    if ufs:
        stmt = stmt.where(OrdemServico.uf.in_(list(ufs)))
    if status_list:
        stmt = stmt.where(OrdemServico.status_os.in_(list(status_list)))
    if data_inicio:
        stmt = stmt.where(OrdemServico.data_hora_abertura >= datetime.combine(data_inicio, datetime.min.time()))
    if data_fim:
        stmt = stmt.where(OrdemServico.data_hora_abertura <= datetime.combine(data_fim, datetime.max.time()))

    return list(session.execute(stmt).scalars().all())


def obter_os_por_chave(session: Session, usuario: UsuarioSistema, chave_unica: str) -> Optional[OrdemServico]:
    stmt = (
        select(OrdemServico)
        .options(
            selectinload(OrdemServico.etapas),
            selectinload(OrdemServico.anexos_fiscais),
            selectinload(OrdemServico.instituicao_padrao),
            selectinload(OrdemServico.consultor),
        )
        .where(OrdemServico.chave_unica == chave_unica)
    )
    os_obj = session.execute(stmt).scalar_one_or_none()
    if os_obj and usuario.perfil_acesso == "Consultor Independente":
        if os_obj.consultor_email != usuario.email_login:
            return None
    return os_obj


def transicionar_status_os(
    session: Session,
    ator: UsuarioSistema,
    chave_unica: str,
    novo_status: str,
) -> OrdemServico:
    if novo_status not in STATUS_OS_VALIDOS:
        raise BusinessRuleError(f"Status de OS inválido: {novo_status}")

    os_obj = obter_os_por_chave(session, ator, chave_unica)
    if not os_obj:
        raise BusinessRuleError(f"OS {chave_unica} não encontrada ou sem permissão de acesso.")

    status_anterior = os_obj.status_os
    if status_anterior == novo_status:
        return os_obj

    if novo_status in ("Concluída - aguardando pagamento", "Concluída", "Aguardando NF"):
        if not pode_gerenciar_cofre_fiscal(ator.perfil_acesso):
            raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Emissor de Notas Fiscais' podem avançar etapas fiscais.")
    elif novo_status == "Executada":
        if not pode_executar_etapa(ator.perfil_acesso):
            raise BusinessRuleError("Seu perfil não tem permissão para marcar a OS como 'Executada'.")
    elif novo_status == "Agendada":
        if not pode_gerenciar_etapas(ator.perfil_acesso):
            raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Agendador' podem avançar a OS para 'Agendada'.")
    elif novo_status == "Cancelada":
        if ator.perfil_acesso not in ("Gestor Geral", "Cadastrador"):
            raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Cadastrador' podem cancelar uma OS.")

    if novo_status == "Agendada" and len(os_obj.etapas) == 0:
        raise BusinessRuleError("Bloqueio: É necessário cadastrar ao menos 1 etapa de agendamento antes de avançar para 'Agendada'.")

    if novo_status == "Executada":
        etapas_com_evidencia = [
            e for e in os_obj.etapas
            if e.status_etapa in ("Executada", "No Show") and e.evidencia_atendimento_foto_path
        ]
        if not etapas_com_evidencia:
            raise BusinessRuleError(
                "Portão de Evidência Fotográfica: Não é possível avançar a OS para 'Executada' sem ao menos uma etapa "
                "finalizada (Executada/No Show) com foto de evidência salva no cofre."
            )

    if novo_status in ("Concluída - aguardando pagamento", "Concluída"):
        anexos_validos = [
            a for a in os_obj.anexos_fiscais
            if a.status_documento == "Ativa" and a.arquivo_nf_pdf_path and a.arquivo_nf_xml_path
        ]
        if not anexos_validos:
            raise BusinessRuleError(
                "Portão Fiscal (Paridade PDF + XML): É obrigatório existir ao menos 1 anexo fiscal com status 'Ativa' "
                "contendo ambos os arquivos (PDF e XML) para avançar para conclusão."
            )

    os_obj.status_os = novo_status
    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "ordens_servico",
        chave_unica,
        "UPDATE",
        f"Transição de status da OS {chave_unica}: '{status_anterior}' -> '{novo_status}'.",
    )
    session.commit()
    return os_obj


# =============================================================================
# AGENDAMENTOS DE ETAPA (LIMITE 10, TRAVA 5 DIAS, FOTO, REAGENDAMENTO, DUAL SYNC)
# =============================================================================
def _registrar_bloqueio_5_dias(
    ator: UsuarioSistema,
    os_obj: OrdemServico,
    motivo: str,
) -> None:
    with SessionLocal() as audit_session:
        registrar_auditoria(
            audit_session,
            ator.email_login,
            ator.perfil_acesso,
            "agendamentos_etapa",
            os_obj.chave_unica,
            "BLOCK_ATTEMPT",
            motivo,
        )
        destinatarios = _coletar_destinatarios_alerta_5d(
            audit_session,
            usuario_atual_email=ator.email_login,
            consultor_email=os_obj.consultor_email,
        )
        audit_session.commit()

    EmailServiceAdapter.enviar_email(
        destinatarios=destinatarios,
        assunto=f"[BLOQUEIO DE PRAZO <=5 DIAS] OS {os_obj.chave_unica}",
        corpo=(
            f"Tentativa bloqueada de agendamento na OS {os_obj.chave_unica}.\n"
            f"Usuário: {ator.nome_completo} ({ator.email_login})\n"
            f"Vencimento da OS: {os_obj.data_vencimento_os.strftime('%d/%m/%Y')}\n"
            f"Motivo: {motivo}"
        ),
        contexto={"chave_unica": os_obj.chave_unica, "tipo": "BLOCK_ATTEMPT_5D"},
    )


def _validar_trava_5_dias(
    session: Session,
    ator: UsuarioSistema,
    os_obj: OrdemServico,
    data_inicio: datetime,
    data_fim: datetime,
) -> None:
    param = obter_parametro_notificacao(session)
    antecedencia = param.antecedencia_dias
    hoje = date.today()
    dias_ate_vencimento_hoje = (os_obj.data_vencimento_os - hoje).days
    dias_ate_vencimento_agendamento = (os_obj.data_vencimento_os - data_inicio.date()).days

    if dias_ate_vencimento_hoje <= antecedencia:
        motivo = (
            f"OS {os_obj.chave_unica} vence em {dias_ate_vencimento_hoje} dia(s) "
            f"(limite mínimo: > {antecedencia} dias antes do vencimento em {os_obj.data_vencimento_os.strftime('%d/%m/%Y')})."
        )
        _registrar_bloqueio_5_dias(ator, os_obj, motivo)
        raise BusinessRuleError(f"Trava de {antecedencia} Dias acionada: {motivo}")

    if dias_ate_vencimento_agendamento <= antecedencia or data_fim.date() > os_obj.data_vencimento_os:
        motivo = (
            f"A data agendada ({data_inicio.strftime('%d/%m/%Y %H:%M')}) invade a janela restrita de "
            f"{antecedencia} dias antes do vencimento da OS ({os_obj.data_vencimento_os.strftime('%d/%m/%Y')})."
        )
        _registrar_bloqueio_5_dias(ator, os_obj, motivo)
        raise BusinessRuleError(f"Trava de {antecedencia} Dias acionada: {motivo}")


def criar_etapa(
    session: Session,
    ator: UsuarioSistema,
    chave_unica: str,
    data_hora_inicio: datetime,
    data_hora_fim: datetime,
    valor_etapa: Decimal,
) -> AgendamentoEtapa:
    if not pode_gerenciar_etapas(ator.perfil_acesso):
        raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Agendador' podem cadastrar etapas.")

    os_obj = obter_os_por_chave(session, ator, chave_unica)
    if not os_obj:
        raise BusinessRuleError(f"OS {chave_unica} não encontrada.")

    if os_obj.status_os in ("Concluída", "Cancelada"):
        raise BusinessRuleError(f"Não é permitido agendar etapas em OS com status '{os_obj.status_os}'.")

    if data_hora_fim <= data_hora_inicio:
        raise BusinessRuleError("A data/hora de término deve ser posterior à data/hora de início.")

    if len(os_obj.etapas) >= 10:
        raise BusinessRuleError("Limite estrutural atingido: cada OS suporta no máximo 10 etapas de agendamento.")

    _validar_trava_5_dias(session, ator, os_obj, data_hora_inicio, data_hora_fim)

    proximo_numero = max((e.numero_etapa for e in os_obj.etapas), default=0) + 1
    etapa = AgendamentoEtapa(
        chave_unica=chave_unica,
        numero_etapa=proximo_numero,
        data_hora_inicio=data_hora_inicio,
        data_hora_fim=data_hora_fim,
        status_etapa="Agendada",
        valor_etapa=Decimal(str(valor_etapa)).quantize(Decimal("0.01")),
        flag_aviso_24h_enviado=False,
        flag_aviso_2h_enviado=False,
    )
    session.add(etapa)
    session.flush()

    consultor_cal_id = os_obj.consultor.google_calendar_id if os_obj.consultor else os_obj.consultor_email
    evt_central, evt_consultor = GoogleCalendarAdapter.sincronizar_etapa(
        os_obj=os_obj,
        etapa=etapa,
        consultor_calendar_id=consultor_cal_id,
        operacao="CREATE",
    )
    etapa.google_event_id_central = evt_central
    etapa.google_event_id_consultor = evt_consultor

    if os_obj.status_os == "Cadastrada":
        os_obj.status_os = "Agendada"

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "agendamentos_etapa",
        f"{chave_unica}#E{proximo_numero}",
        "CREATE",
        f"Agendamento da Etapa {proximo_numero} ({data_hora_inicio.strftime('%d/%m/%Y %H:%M')} - "
        f"{data_hora_fim.strftime('%H:%M')}) sincronizado em Dual Sync.",
    )
    session.commit()
    return etapa


def finalizar_ou_atualizar_etapa(
    session: Session,
    ator: UsuarioSistema,
    id_etapa: int,
    novo_status: str,
    foto_bytes: Optional[bytes] = None,
    foto_filename: Optional[str] = None,
) -> AgendamentoEtapa:
    if not pode_executar_etapa(ator.perfil_acesso):
        raise BusinessRuleError("Seu perfil não possui permissão para executar/finalizar etapas.")

    if novo_status not in ("Executada", "No Show"):
        raise BusinessRuleError("Use esta operação apenas para 'Executada' ou 'No Show'.")

    etapa = session.get(AgendamentoEtapa, id_etapa)
    if not etapa:
        raise BusinessRuleError("Etapa não encontrada.")

    os_obj = obter_os_por_chave(session, ator, etapa.chave_unica)
    if not os_obj:
        raise BusinessRuleError("Sem permissão de acesso à OS vinculada a esta etapa.")

    if foto_bytes and foto_filename:
        etapa.evidencia_atendimento_foto_path = StorageVaultService.salvar_arquivo(
            chave_unica=etapa.chave_unica,
            categoria="evidencias",
            filename=foto_filename,
            conteudo=foto_bytes,
        )

    if not etapa.evidencia_atendimento_foto_path:
        raise BusinessRuleError(
            f"Portão de Evidência Fotográfica: é obrigatório anexar a foto comprobatória antes de marcar a etapa "
            f"como '{novo_status}'."
        )

    status_ant = etapa.status_etapa
    etapa.status_etapa = novo_status

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "agendamentos_etapa",
        f"{etapa.chave_unica}#E{etapa.numero_etapa}",
        "UPDATE",
        f"Etapa {etapa.numero_etapa} alterada de '{status_ant}' para '{novo_status}' com evidência fotográfica salva.",
    )
    session.commit()
    return etapa


def reagendar_etapa(
    session: Session,
    ator: UsuarioSistema,
    id_etapa: int,
    nova_data_hora_inicio: datetime,
    nova_data_hora_fim: datetime,
) -> AgendamentoEtapa:
    if not pode_gerenciar_etapas(ator.perfil_acesso):
        raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Agendador' podem reagendar etapas.")

    etapa = session.get(AgendamentoEtapa, id_etapa)
    if not etapa:
        raise BusinessRuleError("Etapa não encontrada.")

    os_obj = obter_os_por_chave(session, ator, etapa.chave_unica)
    if not os_obj:
        raise BusinessRuleError("OS vinculada não encontrada.")

    if not nova_data_hora_inicio or not nova_data_hora_fim:
        raise BusinessRuleError("Informe simultaneamente a nova data/hora de início e término para reagendar.")
    if nova_data_hora_fim <= nova_data_hora_inicio:
        raise BusinessRuleError("A nova data/hora de término deve ser posterior ao novo início.")

    _validar_trava_5_dias(session, ator, os_obj, nova_data_hora_inicio, nova_data_hora_fim)

    etapa.nova_data_hora_inicio = nova_data_hora_inicio
    etapa.nova_data_hora_fim = nova_data_hora_fim
    etapa.data_hora_inicio = nova_data_hora_inicio
    etapa.data_hora_fim = nova_data_hora_fim
    etapa.status_etapa = "Reagendada"
    etapa.flag_aviso_24h_enviado = False
    etapa.flag_aviso_2h_enviado = False

    consultor_cal_id = os_obj.consultor.google_calendar_id if os_obj.consultor else os_obj.consultor_email
    evt_central, evt_consultor = GoogleCalendarAdapter.sincronizar_etapa(
        os_obj=os_obj,
        etapa=etapa,
        consultor_calendar_id=consultor_cal_id,
        operacao="UPDATE_RESCHEDULE",
    )
    etapa.google_event_id_central = evt_central
    etapa.google_event_id_consultor = evt_consultor

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "agendamentos_etapa",
        f"{etapa.chave_unica}#E{etapa.numero_etapa}",
        "UPDATE",
        f"Etapa {etapa.numero_etapa} reagendada para {nova_data_hora_inicio.strftime('%d/%m/%Y %H:%M')} - "
        f"{nova_data_hora_fim.strftime('%H:%M')}. Flags 24h/2h resetadas e agendas sincronizadas sem duplicação.",
    )
    session.commit()
    return etapa


# =============================================================================
# COFRE FISCAL (PARIDADE OBRIGATÓRIA PDF + XML E HISTÓRICO DE CANCELAMENTOS)
# =============================================================================
def adicionar_anexo_fiscal(
    session: Session,
    ator: UsuarioSistema,
    chave_unica: str,
    identificador_pagamento_parcela: str,
    numero_nf: str,
    data_emissao_nf: date,
    pdf_bytes: Optional[bytes],
    pdf_filename: Optional[str],
    xml_bytes: Optional[bytes],
    xml_filename: Optional[str],
    comp_bytes: Optional[bytes] = None,
    comp_filename: Optional[str] = None,
) -> AnexoFiscalOS:
    if not pode_gerenciar_cofre_fiscal(ator.perfil_acesso):
        raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Emissor de Notas Fiscais' podem anexar documentos fiscais.")

    os_obj = session.get(OrdemServico, chave_unica)
    if not os_obj:
        raise BusinessRuleError(f"OS {chave_unica} não encontrada.")

    if not identificador_pagamento_parcela.strip() or not numero_nf.strip():
        raise BusinessRuleError("Informe o identificador da parcela e o número da Nota Fiscal.")

    if not pdf_bytes or not pdf_filename or not xml_bytes or not xml_filename:
        raise BusinessRuleError(
            "Regra de Paridade Fiscal: é obrigatório enviar simultaneamente o arquivo PDF e o arquivo XML da Nota Fiscal."
        )
    if not pdf_filename.lower().endswith(".pdf"):
        raise BusinessRuleError("O arquivo da Nota Fiscal (DANFE/PDF) deve possuir extensão .pdf.")
    if not xml_filename.lower().endswith(".xml"):
        raise BusinessRuleError("O arquivo estruturado da Nota Fiscal deve possuir extensão .xml.")

    pdf_path = StorageVaultService.salvar_arquivo(chave_unica, "fiscal", pdf_filename, pdf_bytes)
    xml_path = StorageVaultService.salvar_arquivo(chave_unica, "fiscal", xml_filename, xml_bytes)
    comp_path = None
    if comp_bytes and comp_filename:
        comp_path = StorageVaultService.salvar_arquivo(chave_unica, "complementares", comp_filename, comp_bytes)

    anexo = AnexoFiscalOS(
        chave_unica=chave_unica,
        identificador_pagamento_parcela=identificador_pagamento_parcela.strip(),
        numero_nf=numero_nf.strip(),
        data_emissao_nf=data_emissao_nf,
        status_documento="Ativa",
        arquivo_nf_pdf_path=pdf_path,
        arquivo_nf_xml_path=xml_path,
        arquivos_complementares_path=comp_path,
        enviado_por=ator.email_login,
        data_hora_upload=datetime.now(),
    )
    session.add(anexo)

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "anexos_fiscais_os",
        f"{chave_unica}#NF-{numero_nf.strip()}",
        "CREATE",
        f"Upload fiscal (PDF + XML) para OS {chave_unica} — NF {numero_nf.strip()} ({identificador_pagamento_parcela}).",
    )
    session.commit()
    return anexo


def cancelar_anexo_fiscal(session: Session, ator: UsuarioSistema, id_anexo: int) -> AnexoFiscalOS:
    if not pode_gerenciar_cofre_fiscal(ator.perfil_acesso):
        raise BusinessRuleError("Apenas 'Gestor Geral' ou 'Emissor de Notas Fiscais' podem cancelar anexos fiscais.")

    anexo = session.get(AnexoFiscalOS, id_anexo)
    if not anexo:
        raise BusinessRuleError("Anexo fiscal não encontrado.")
    if anexo.status_documento == "Cancelada":
        return anexo

    anexo.status_documento = "Cancelada"
    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "anexos_fiscais_os",
        f"{anexo.chave_unica}#NF-{anexo.numero_nf}",
        "UPDATE",
        f"Anexo fiscal NF {anexo.numero_nf} da OS {anexo.chave_unica} marcado como 'Cancelada' (mantido no histórico).",
    )
    session.commit()
    return anexo


# =============================================================================
# DASHBOARD GERENCIAL (KPI 1 E KPI 2) E PENDÊNCIAS DIÁRIAS (PULL SOB DEMANDA)
# =============================================================================
def calcular_metricas_dashboard(
    session: Session,
    usuario: UsuarioSistema,
    data_inicio: date,
    data_fim: date,
) -> Dict[str, Any]:
    dt_ini = datetime.combine(data_inicio, datetime.min.time())
    dt_fim = datetime.combine(data_fim, datetime.max.time())

    ordens = listar_ordens_servico(session, usuario)

    horas_global = 0.0
    horas_por_consultor: Dict[str, float] = {}
    previsao_pos_finalizacao = Decimal("0.00")
    parcelas_em_andamento = Decimal("0.00")
    serie_financeira_mensal: Dict[str, Dict[str, float]] = {}

    status_finalizados = {"Concluída - aguardando pagamento", "Concluída"}

    for os_obj in ordens:
        nome_consultor = os_obj.consultor.nome_completo if os_obj.consultor else (os_obj.consultor_email or "Sem Consultor")

        for etapa in os_obj.etapas:
            if dt_ini <= etapa.data_hora_inicio <= dt_fim:
                hrs = etapa.horas_programadas_etapa
                horas_global += hrs
                horas_por_consultor[nome_consultor] = round(horas_por_consultor.get(nome_consultor, 0.0) + hrs, 2)

                if os_obj.status_os not in status_finalizados and os_obj.status_os != "Cancelada":
                    val_etapa = Decimal(str(etapa.valor_etapa or Decimal("0.00")))
                    parcelas_em_andamento += val_etapa
                    mes_ref = etapa.data_hora_inicio.strftime("%Y-%m")
                    serie_financeira_mensal.setdefault(mes_ref, {"Previsão Pós-Finalização": 0.0, "Parcelas em Andamento": 0.0})
                    serie_financeira_mensal[mes_ref]["Parcelas em Andamento"] += float(val_etapa)

        if os_obj.status_os in status_finalizados and os_obj.data_previsao_pagamento:
            if data_inicio <= os_obj.data_previsao_pagamento <= data_fim:
                val_os = os_obj.valor_total_previsto_os
                previsao_pos_finalizacao += val_os
                mes_ref = os_obj.data_previsao_pagamento.strftime("%Y-%m")
                serie_financeira_mensal.setdefault(mes_ref, {"Previsão Pós-Finalização": 0.0, "Parcelas em Andamento": 0.0})
                serie_financeira_mensal[mes_ref]["Previsão Pós-Finalização"] += float(val_os)

    return {
        "horas_global": round(horas_global, 2),
        "horas_por_consultor": horas_por_consultor,
        "previsao_pos_finalizacao": float(previsao_pos_finalizacao.quantize(Decimal("0.01"))),
        "parcelas_em_andamento": float(parcelas_em_andamento.quantize(Decimal("0.01"))),
        "serie_financeira_mensal": dict(sorted(serie_financeira_mensal.items())),
        "total_oss_visiveis": len(ordens),
    }


def obter_pendencias_diarias(session: Session, usuario: UsuarioSistema) -> List[Dict[str, Any]]:
    agora = datetime.now()
    ordens = listar_ordens_servico(session, usuario)
    pendencias: List[Dict[str, Any]] = []
    perfil = usuario.perfil_acesso

    for os_obj in ordens:
        if os_obj.status_os in ("Concluída", "Cancelada"):
            continue

        prazo_os_dt = datetime.combine(os_obj.data_vencimento_os, datetime.max.time().replace(microsecond=0))
        atrasada_os = prazo_os_dt < agora

        if perfil in ("Gestor Geral", "Cadastrador"):
            if os_obj.status_os in ("Cadastrada", "Executada", "Cadastrada no sistema do cliente"):
                pendencias.append(
                    {
                        "chave_unica": os_obj.chave_unica,
                        "uf": os_obj.uf,
                        "tipo": "Transição de Status da OS",
                        "descricao": f"Status atual: '{os_obj.status_os}' → Próxima fase: '{os_obj.proxima_fase}'",
                        "prazo": prazo_os_dt,
                        "atrasada": atrasada_os,
                        "responsavel": usuario.nome_completo,
                    }
                )
            elif (os_obj.data_vencimento_os - date.today()).days <= 5:
                pendencias.append(
                    {
                        "chave_unica": os_obj.chave_unica,
                        "uf": os_obj.uf,
                        "tipo": "SLA de Vencimento (<= 5 dias)",
                        "descricao": f"OS próxima do vencimento ({os_obj.data_vencimento_os.strftime('%d/%m/%Y')}) — Status: {os_obj.status_os}",
                        "prazo": prazo_os_dt,
                        "atrasada": atrasada_os or (os_obj.data_vencimento_os <= date.today()),
                        "responsavel": usuario.nome_completo,
                    }
                )

        if perfil in ("Gestor Geral", "Agendador"):
            if os_obj.status_os == "Cadastrada" and len(os_obj.etapas) == 0:
                pendencias.append(
                    {
                        "chave_unica": os_obj.chave_unica,
                        "uf": os_obj.uf,
                        "tipo": "Agendamento Inicial Pendente",
                        "descricao": "OS cadastrada sem nenhuma etapa agendada no calendário.",
                        "prazo": prazo_os_dt,
                        "atrasada": atrasada_os,
                        "responsavel": usuario.nome_completo,
                    }
                )

        if perfil in ("Gestor Geral", "Consultor Independente", "Agendador"):
            for etapa in os_obj.etapas:
                if etapa.status_etapa in ("Agendada", "Reagendada"):
                    atrasada_etapa = etapa.data_hora_fim < agora
                    pendencias.append(
                        {
                            "chave_unica": os_obj.chave_unica,
                            "uf": os_obj.uf,
                            "tipo": f"Etapa {etapa.numero_etapa} ({etapa.status_etapa})",
                            "descricao": (
                                f"Atendimento previsto de {etapa.data_hora_inicio.strftime('%d/%m/%Y %H:%M')} "
                                f"a {etapa.data_hora_fim.strftime('%H:%M')} — Aguardando execução e foto de evidência."
                            ),
                            "prazo": etapa.data_hora_fim,
                            "atrasada": atrasada_etapa,
                            "responsavel": os_obj.consultor.nome_completo if os_obj.consultor else "Sem Consultor",
                        }
                    )

        if perfil in ("Gestor Geral", "Emissor de Notas Fiscais"):
            if os_obj.status_os in ("Aprovada para emissão de NF", "Aguardando NF", "Concluída - aguardando pagamento"):
                tem_par_ativo = any(
                    a.status_documento == "Ativa" and a.arquivo_nf_pdf_path and a.arquivo_nf_xml_path
                    for a in os_obj.anexos_fiscais
                )
                desc = (
                    "Par PDF + XML já anexado — pendente confirmação de pagamento/conclusão."
                    if tem_par_ativo
                    else "Pendente upload obrigatório de Nota Fiscal (PDF + XML) no Cofre Fiscal."
                )
                pendencias.append(
                    {
                        "chave_unica": os_obj.chave_unica,
                        "uf": os_obj.uf,
                        "tipo": "Pendência Fiscal (Cofre PDF+XML)",
                        "descricao": desc,
                        "prazo": prazo_os_dt,
                        "atrasada": atrasada_os,
                        "responsavel": usuario.nome_completo,
                    }
                )

    pendencias.sort(key=lambda item: (not item["atrasada"], item["prazo"]))
    return pendencias


# =============================================================================
# EXPORTAÇÃO DE RELATÓRIOS (.XLSX) — 6 COLUNAS CANÔNICAS
# =============================================================================
COLUNAS_CANONICAS_XLSX: Tuple[str, ...] = (
    "Chave Única",
    "Instituição Demandante",
    "Última Fase que Passou",
    "Próxima Fase",
    "Tempo Total de Execução da Consultoria",
    "Consultor Responsável",
)


def exportar_relatorio_xlsx(
    session: Session,
    ator: UsuarioSistema,
    data_inicio: Optional[date] = None,
    data_fim: Optional[date] = None,
    ufs: Optional[Sequence[str]] = None,
    status_list: Optional[Sequence[str]] = None,
) -> Tuple[bytes, int]:
    ordens = listar_ordens_servico(
        session=session,
        usuario=ator,
        ufs=ufs,
        status_list=status_list,
        data_inicio=data_inicio,
        data_fim=data_fim,
    )

    linhas = []
    for os_obj in ordens:
        nome_inst = (
            os_obj.instituicao_padrao.nome_instituicao_padrao
            if os_obj.instituicao_padrao
            else (os_obj.instituicao_demandante_livre or "Não informada")
        )
        if os_obj.instituicao_padrao and os_obj.instituicao_demandante_livre:
            nome_inst = f"{os_obj.instituicao_padrao.nome_instituicao_padrao} ({os_obj.instituicao_demandante_livre})"

        nome_consultor = os_obj.consultor.nome_completo if os_obj.consultor else (os_obj.consultor_email or "Não alocado")
        linhas.append(
            {
                "Chave Única": os_obj.chave_unica,
                "Instituição Demandante": nome_inst,
                "Última Fase que Passou": os_obj.ultima_fase,
                "Próxima Fase": os_obj.proxima_fase,
                "Tempo Total de Execução da Consultoria": float(os_obj.tempo_total_os_horas or 0.0),
                "Consultor Responsável": nome_consultor,
            }
        )

    df = pd.DataFrame(linhas, columns=list(COLUNAS_CANONICAS_XLSX))

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        df.to_excel(writer, index=False, sheet_name="Relatorio_OS_SLC")
        ws = writer.sheets["Relatorio_OS_SLC"]

        header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
        header_font = Font(bold=True, color="FFFFFF", size=11)
        for col_idx, col_name in enumerate(COLUNAS_CANONICAS_XLSX, start=1):
            cell = ws.cell(row=1, column=col_idx)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = Alignment(horizontal="center", vertical="center")

            max_len = max([len(col_name)] + [len(str(ws.cell(row=r, column=col_idx).value or "")) for r in range(2, ws.max_row + 1)])
            ws.column_dimensions[cell.column_letter].width = min(max_len + 4, 48)

        for row_idx in range(2, ws.max_row + 1):
            ws.cell(row=row_idx, column=1).number_format = "@"
            ws.cell(row=row_idx, column=5).number_format = "0.00"

    registrar_auditoria(
        session,
        ator.email_login,
        ator.perfil_acesso,
        "ordens_servico",
        "RELATORIO_XLSX",
        "EXPORT_REPORT",
        f"Exportação .xlsx com {len(linhas)} OS(s) | Filtros: inicio={data_inicio}, fim={data_fim}, ufs={ufs}, status={status_list}.",
    )
    session.commit()
    return buffer.getvalue(), len(linhas)


def listar_logs_auditoria(
    session: Session,
    chave_registro: Optional[str] = None,
    limite: int = 200,
) -> List[LogAuditoria]:
    stmt = select(LogAuditoria).order_by(LogAuditoria.data_hora.desc()).limit(limite)
    if chave_registro:
        stmt = stmt.where(LogAuditoria.chave_registro.like(f"{chave_registro}%"))
    return list(session.execute(stmt).scalars().all())
