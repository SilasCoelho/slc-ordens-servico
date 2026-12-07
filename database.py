"""
database.py — Camada de Persistência Relacional Cloud-Ready (Neon PostgreSQL + fallback SQLite local)
Sistema Centralizado de Gestão de Ordens de Serviço (Multi-UF e Multi-Entidade)
SLC Comércio de Produtos e Serviços Ltda
"""

from __future__ import annotations

import hashlib
import os
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    Numeric,
    String,
    Text,
    create_engine,
    event,
)
from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    relationship,
    sessionmaker,
)

# =============================================================================
# DETECÇÃO AUTOMÁTICA DE BANCO (NEON POSTGRESQL NA NUVEM OU SQLITE LOCAL)
# =============================================================================
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "slc_ordens_servico.db"
STORAGE_DIR = BASE_DIR / "storage"


def _obter_config(chave: str, padrao: Optional[str] = None) -> Optional[str]:
    """Lê configuração primeiro de variável de ambiente e depois de st.secrets (se disponível)."""
    val = os.getenv(chave)
    if val:
        return val
    try:
        import streamlit as st

        if chave in st.secrets:
            return str(st.secrets[chave])
    except Exception:
        pass
    return padrao


def _normalizar_database_url(raw_url: Optional[str]) -> str:
    """Converte URLs do Neon ('postgres://' ou 'postgresql://') para o driver psycopg3."""
    if not raw_url or not raw_url.strip():
        return f"sqlite:///{DB_PATH}"
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://") and "+psycopg" not in url and "+psycopg2" not in url:
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


DATABASE_URL = _normalizar_database_url(_obter_config("DATABASE_URL"))
IS_SQLITE = DATABASE_URL.startswith("sqlite:")
DB_BACKEND_LABEL = "SQLite Local" if IS_SQLITE else "Neon PostgreSQL (Nuvem)"

if IS_SQLITE:
    engine = create_engine(
        DATABASE_URL,
        connect_args={"check_same_thread": False},
        echo=False,
        future=True,
    )

    @event.listens_for(engine, "connect")
    def _set_sqlite_pragma(dbapi_connection, _connection_record) -> None:
        """Ativa integridade referencial (FK) e modo WAL no SQLite local."""
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.close()
else:
    # Configuração otimizada para Neon Serverless (scale-to-zero / conexões efêmeras)
    engine = create_engine(
        DATABASE_URL,
        pool_pre_ping=True,
        pool_recycle=300,
        pool_size=5,
        max_overflow=5,
        echo=False,
        future=True,
    )

SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, expire_on_commit=False)


# =============================================================================
# CONSTANTES E ENUMS DO DOMÍNIO
# =============================================================================
UFS_BRASIL: tuple[str, ...] = (
    "AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO",
    "MA", "MT", "MS", "MG", "PA", "PB", "PR", "PE", "PI",
    "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO",
)

PERFIS_ACESSO: tuple[str, ...] = (
    "Gestor Geral",
    "Cadastrador",
    "Agendador",
    "Emissor de Notas Fiscais",
    "Consultor Independente",
)

STATUS_OS_FLOW: tuple[str, ...] = (
    "Cadastrada",
    "Agendada",
    "Executada",
    "Cadastrada no sistema do cliente",
    "Aprovada para emissão de NF",
    "Aguardando NF",
    "Concluída - aguardando pagamento",
    "Concluída",
)

STATUS_OS_VALIDOS: tuple[str, ...] = STATUS_OS_FLOW + ("Cancelada",)

STATUS_ETAPA_VALIDOS: tuple[str, ...] = (
    "Agendada",
    "Executada",
    "Reagendada",
    "No Show",
)

STATUS_DOCUMENTO_FISCAL: tuple[str, ...] = (
    "Ativa",
    "Cancelada",
)

OPERACOES_AUDITORIA: tuple[str, ...] = (
    "CREATE",
    "UPDATE",
    "DELETE",
    "EXPORT_REPORT",
    "BLOCK_ATTEMPT",
)


# =============================================================================
# FUNÇÕES AUXILIARES DE SENHA (STDLIB — PBKDF2-HMAC-SHA256)
# =============================================================================
def hash_senha(senha_plana: str, salt: Optional[str] = None) -> str:
    """Gera hash seguro PBKDF2-HMAC-SHA256 no formato 'salt$hex_digest'."""
    if salt is None:
        salt = os.urandom(16).hex()
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        senha_plana.encode("utf-8"),
        salt.encode("utf-8"),
        100_000,
    ).hex()
    return f"{salt}${digest}"


def verificar_senha(senha_plana: str, senha_hash: str) -> bool:
    """Verifica uma senha em texto plano contra o hash armazenado."""
    if not senha_hash or "$" not in senha_hash:
        return False
    salt, _ = senha_hash.split("$", 1)
    return hash_senha(senha_plana, salt=salt) == senha_hash


# =============================================================================
# BASE DECLARATIVA — 8 TABELAS CANÔNICAS + TABELAS DE SUPORTE CLOUD
# =============================================================================
class Base(DeclarativeBase):
    pass


# 1. usuarios_sistema
class UsuarioSistema(Base):
    __tablename__ = "usuarios_sistema"

    email_login: Mapped[str] = mapped_column(String(255), primary_key=True)
    nome_completo: Mapped[str] = mapped_column(String(255), nullable=False)
    senha_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    perfil_acesso: Mapped[str] = mapped_column(
        SAEnum(*PERFIS_ACESSO, name="perfil_acesso_enum", native_enum=False),
        nullable=False,
    )
    telefone: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    google_calendar_id: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    ativo: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    ordens_servico: Mapped[List["OrdemServico"]] = relationship(
        "OrdemServico",
        back_populates="consultor",
        foreign_keys="OrdemServico.consultor_email",
    )


# 2. parametros_notificacao
class ParametroNotificacao(Base):
    __tablename__ = "parametros_notificacao"

    id_parametro: Mapped[str] = mapped_column(String(100), primary_key=True)
    emails_adicionais_csv: Mapped[Optional[str]] = mapped_column(Text, nullable=True, default="")
    antecedencia_dias: Mapped[int] = mapped_column(Integer, default=5, nullable=False)


# 3. instituicoes_padrao
class InstituicaoPadrao(Base):
    __tablename__ = "instituicoes_padrao"

    id_instituicao: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    nome_instituicao_padrao: Mapped[str] = mapped_column(String(255), nullable=False)
    uf_sede: Mapped[str] = mapped_column(
        SAEnum(*UFS_BRASIL, name="uf_sede_enum", native_enum=False),
        nullable=False,
    )
    ativo: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    ordens_servico: Mapped[List["OrdemServico"]] = relationship(
        "OrdemServico",
        back_populates="instituicao_padrao",
    )


# 4. parametros_sequencia
class ParametroSequencia(Base):
    __tablename__ = "parametros_sequencia"

    id_parametro: Mapped[str] = mapped_column(String(50), primary_key=True, default="SEQ_OS")
    ultimo_numero: Mapped[int] = mapped_column(Integer, default=0, nullable=False)


# 5. ordens_servico
class OrdemServico(Base):
    __tablename__ = "ordens_servico"

    chave_unica: Mapped[str] = mapped_column(String(9), primary_key=True)
    data_hora_abertura: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, nullable=False)
    registro_legado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    uf: Mapped[str] = mapped_column(
        SAEnum(*UFS_BRASIL, name="uf_os_enum", native_enum=False),
        nullable=False,
    )
    cidade: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    instituicao_demandante_livre: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    id_instituicao_padrao: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("instituicoes_padrao.id_instituicao"),
        nullable=True,
    )

    documento_entrada_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    codigo_sgf_contratacao: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)

    consultor_email: Mapped[Optional[str]] = mapped_column(
        String(255),
        ForeignKey("usuarios_sistema.email_login"),
        nullable=True,
    )

    status_os: Mapped[str] = mapped_column(
        SAEnum(*STATUS_OS_VALIDOS, name="status_os_enum", native_enum=False),
        default="Cadastrada",
        nullable=False,
    )
    data_vencimento_os: Mapped[date] = mapped_column(Date, nullable=False)
    tempo_total_os_horas: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    data_previsao_pagamento: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    valor_fixo_os: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        default=Decimal("0.00"),
        nullable=False,
    )

    # Dados Sensíveis (LGPD)
    cliente_nome_completo: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    cliente_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    cliente_telefone: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    cliente_endereco_completo: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    cliente_cpf: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)

    flag_alerta_5d_expiracao_enviado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    observacoes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Relacionamentos
    instituicao_padrao: Mapped[Optional["InstituicaoPadrao"]] = relationship(
        "InstituicaoPadrao",
        back_populates="ordens_servico",
    )
    consultor: Mapped[Optional["UsuarioSistema"]] = relationship(
        "UsuarioSistema",
        back_populates="ordens_servico",
        foreign_keys=[consultor_email],
    )
    etapas: Mapped[List["AgendamentoEtapa"]] = relationship(
        "AgendamentoEtapa",
        back_populates="ordem_servico",
        cascade="all, delete-orphan",
        order_by="AgendamentoEtapa.numero_etapa",
    )
    anexos_fiscais: Mapped[List["AnexoFiscalOS"]] = relationship(
        "AnexoFiscalOS",
        back_populates="ordem_servico",
        cascade="all, delete-orphan",
        order_by="AnexoFiscalOS.data_hora_upload",
    )

    # Propriedades Calculadas (Virtuais)
    @property
    def soma_valores_etapas(self) -> Decimal:
        total = Decimal("0.00")
        for etapa in self.etapas or []:
            if etapa.status_etapa == "Executada" and etapa.valor_etapa is not None:
                total += Decimal(str(etapa.valor_etapa))
        return total.quantize(Decimal("0.01"))

    @property
    def valor_total_previsto_os(self) -> Decimal:
        fixo = Decimal(str(self.valor_fixo_os or Decimal("0.00")))
        return (fixo + self.soma_valores_etapas).quantize(Decimal("0.01"))

    @property
    def ultima_fase(self) -> str:
        if self.status_os == "Cancelada":
            return "Cancelada"
        return self.status_os

    @property
    def proxima_fase(self) -> str:
        if self.status_os == "Cancelada":
            return "Cancelada"
        if self.status_os == "Concluída":
            return "Encerrada (Sem pendências)"
        try:
            idx = STATUS_OS_FLOW.index(self.status_os)
            if idx + 1 < len(STATUS_OS_FLOW):
                return STATUS_OS_FLOW[idx + 1]
        except ValueError:
            pass
        return "Não definida"


# 6. agendamentos_etapa
class AgendamentoEtapa(Base):
    __tablename__ = "agendamentos_etapa"

    id_etapa: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chave_unica: Mapped[str] = mapped_column(
        String(9),
        ForeignKey("ordens_servico.chave_unica", ondelete="CASCADE"),
        nullable=False,
    )
    numero_etapa: Mapped[int] = mapped_column(Integer, nullable=False)
    data_hora_inicio: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    data_hora_fim: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status_etapa: Mapped[str] = mapped_column(
        SAEnum(*STATUS_ETAPA_VALIDOS, name="status_etapa_enum", native_enum=False),
        default="Agendada",
        nullable=False,
    )
    nova_data_hora_inicio: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    nova_data_hora_fim: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    evidencia_atendimento_foto_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    valor_etapa: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        default=Decimal("0.00"),
        nullable=False,
    )
    google_event_id_central: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    google_event_id_consultor: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    flag_aviso_24h_enviado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    flag_aviso_2h_enviado: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    ordem_servico: Mapped["OrdemServico"] = relationship("OrdemServico", back_populates="etapas")

    @property
    def horas_programadas_etapa(self) -> float:
        if not self.data_hora_inicio or not self.data_hora_fim:
            return 0.0
        delta = (self.data_hora_fim - self.data_hora_inicio).total_seconds() / 3600.0
        return round(max(delta, 0.0), 2)


# 7. anexos_fiscais_os
class AnexoFiscalOS(Base):
    __tablename__ = "anexos_fiscais_os"

    id_anexo: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    chave_unica: Mapped[str] = mapped_column(
        String(9),
        ForeignKey("ordens_servico.chave_unica", ondelete="CASCADE"),
        nullable=False,
    )
    identificador_pagamento_parcela: Mapped[str] = mapped_column(String(120), nullable=False)
    numero_nf: Mapped[str] = mapped_column(String(80), nullable=False)
    data_emissao_nf: Mapped[date] = mapped_column(Date, nullable=False)
    status_documento: Mapped[str] = mapped_column(
        SAEnum(*STATUS_DOCUMENTO_FISCAL, name="status_doc_fiscal_enum", native_enum=False),
        default="Ativa",
        nullable=False,
    )
    arquivo_nf_pdf_path: Mapped[str] = mapped_column(String(500), nullable=False)
    arquivo_nf_xml_path: Mapped[str] = mapped_column(String(500), nullable=False)
    arquivos_complementares_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    enviado_por: Mapped[str] = mapped_column(String(255), nullable=False)
    data_hora_upload: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, nullable=False)

    ordem_servico: Mapped["OrdemServico"] = relationship("OrdemServico", back_populates="anexos_fiscais")


# 8. logs_auditoria (Imutável — LGPD)
class LogAuditoria(Base):
    __tablename__ = "logs_auditoria"

    id_log: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    data_hora: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, nullable=False)
    usuario_email: Mapped[str] = mapped_column(String(255), nullable=False)
    perfil_usuario: Mapped[str] = mapped_column(String(100), nullable=False)
    tabela_afetada: Mapped[str] = mapped_column(String(100), nullable=False)
    chave_registro: Mapped[str] = mapped_column(String(100), nullable=False)
    operacao: Mapped[str] = mapped_column(
        SAEnum(*OPERACOES_AUDITORIA, name="operacao_auditoria_enum", native_enum=False),
        nullable=False,
    )
    resumo_alteracao: Mapped[str] = mapped_column(Text, nullable=False)


# Suporte Cloud 1: Cofre Persistente em Banco (evita perda em disco efêmero do Streamlit Cloud;
# preparado para futura migração 1-para-1 para Google Drive API)
class ArquivoCofre(Base):
    __tablename__ = "arquivos_cofre"

    id_arquivo: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    referencia_logica: Mapped[str] = mapped_column(String(500), unique=True, nullable=False, index=True)
    chave_unica: Mapped[str] = mapped_column(String(9), nullable=False, index=True)
    categoria: Mapped[str] = mapped_column(String(50), nullable=False)
    nome_arquivo: Mapped[str] = mapped_column(String(255), nullable=False)
    tamanho_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    conteudo_binario: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)
    criado_em: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, nullable=False)


# Suporte Cloud 2: Log Persistente de Notificações Sandbox/Mock (sobrevive a reinícios na nuvem)
class NotificacaoSandbox(Base):
    __tablename__ = "notificacoes_sandbox"

    id_notificacao: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.now, nullable=False)
    canal: Mapped[str] = mapped_column(String(80), nullable=False)
    acao: Mapped[str] = mapped_column(String(80), nullable=False)
    destinatarios: Mapped[str] = mapped_column(Text, nullable=False)
    assunto: Mapped[str] = mapped_column(String(500), nullable=False)
    detalhes_json: Mapped[str] = mapped_column(Text, nullable=False)


# =============================================================================
# INICIALIZAÇÃO E SEED DE DEMONSTRAÇÃO (IDEMPOTENTE)
# =============================================================================
def _criar_arquivo_demo_cofre(session, chave_unica: str, categoria: str, nome: str, conteudo_texto: str) -> str:
    """Registra arquivo demonstrativo no cofre persistente (DB) e espelha em /storage se SQLite."""
    ref = f"vault://OS_{chave_unica}/{categoria}/{nome}"
    conteudo = conteudo_texto.encode("utf-8")
    existente = session.query(ArquivoCofre).filter_by(referencia_logica=ref).first()
    if not existente:
        session.add(
            ArquivoCofre(
                referencia_logica=ref,
                chave_unica=chave_unica,
                categoria=categoria,
                nome_arquivo=nome,
                tamanho_bytes=len(conteudo),
                conteudo_binario=conteudo,
            )
        )
    if IS_SQLITE:
        full_path = STORAGE_DIR / f"OS_{chave_unica}" / categoria / nome
        full_path.parent.mkdir(parents=True, exist_ok=True)
        if not full_path.exists():
            full_path.write_bytes(conteudo)
    return ref


def init_and_seed_db() -> None:
    """
    Cria todas as tabelas no banco configurado (Neon PostgreSQL ou SQLite local)
    e popula a massa inicial de demonstração se o banco estiver vazio.
    """
    if IS_SQLITE:
        STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    Base.metadata.create_all(bind=engine)

    with SessionLocal() as session:
        if session.query(UsuarioSistema).count() > 0:
            return

        senha_padrao = hash_senha("slc123")

        usuarios = [
            UsuarioSistema(
                email_login="gestor@slcservicos.com.br",
                nome_completo="Ricardo Mendes (Gestor Geral)",
                senha_hash=senha_padrao,
                perfil_acesso="Gestor Geral",
                telefone="(11) 99100-0001",
                google_calendar_id="gestor@slcservicos.com.br",
                ativo=True,
            ),
            UsuarioSistema(
                email_login="cadastrador@slcservicos.com.br",
                nome_completo="Camila Ferreira (Cadastradora)",
                senha_hash=senha_padrao,
                perfil_acesso="Cadastrador",
                telefone="(11) 99100-0002",
                google_calendar_id=None,
                ativo=True,
            ),
            UsuarioSistema(
                email_login="agendador@slcservicos.com.br",
                nome_completo="Bruno Costa (Agendador)",
                senha_hash=senha_padrao,
                perfil_acesso="Agendador",
                telefone="(11) 99100-0003",
                google_calendar_id="agendador@slcservicos.com.br",
                ativo=True,
            ),
            UsuarioSistema(
                email_login="fiscal@slcservicos.com.br",
                nome_completo="Fernanda Lima (Emissora de NF)",
                senha_hash=senha_padrao,
                perfil_acesso="Emissor de Notas Fiscais",
                telefone="(11) 99100-0004",
                google_calendar_id=None,
                ativo=True,
            ),
            UsuarioSistema(
                email_login="consultor@slcservicos.com.br",
                nome_completo="Lucas Almeida (Consultor Independente)",
                senha_hash=senha_padrao,
                perfil_acesso="Consultor Independente",
                telefone="(11) 99100-0005",
                google_calendar_id="consultor@slcservicos.com.br",
                ativo=True,
            ),
        ]
        session.add_all(usuarios)

        session.add(
            ParametroNotificacao(
                id_parametro="ALERTA_EXPIRACAO_OS",
                emails_adicionais_csv="diretoria@slcservicos.com.br,compliance@slcservicos.com.br",
                antecedencia_dias=5,
            )
        )
        session.add(ParametroSequencia(id_parametro="SEQ_OS", ultimo_numero=4))

        inst_sp = InstituicaoPadrao(
            nome_instituicao_padrao="SEBRAE-SP — Serviço de Apoio às Micro e Pequenas Empresas",
            uf_sede="SP",
            ativo=True,
        )
        inst_mg = InstituicaoPadrao(
            nome_instituicao_padrao="FIEMG — Federação das Indústrias do Estado de Minas Gerais",
            uf_sede="MG",
            ativo=True,
        )
        inst_rj = InstituicaoPadrao(
            nome_instituicao_padrao="FIRJAN — Federação das Indústrias do Estado do Rio de Janeiro",
            uf_sede="RJ",
            ativo=True,
        )
        session.add_all([inst_sp, inst_mg, inst_rj])
        session.flush()

        agora = datetime.now().replace(minute=0, second=0, microsecond=0)
        hoje = date.today()

        doc_os1 = _criar_arquivo_demo_cofre(session, "000000001", "entrada", "contrato_os_000000001.pdf", "PDF DEMO OS 000000001")
        doc_os2 = _criar_arquivo_demo_cofre(session, "000000002", "entrada", "contrato_os_000000002.pdf", "PDF DEMO OS 000000002")
        foto_os2 = _criar_arquivo_demo_cofre(session, "000000002", "evidencias", "etapa_1_foto.jpg", "EVIDENCIA FOTO DEMO OS 000000002")
        doc_os3 = _criar_arquivo_demo_cofre(session, "000000003", "entrada", "contrato_os_000000003.pdf", "PDF DEMO OS 000000003")
        foto_os3 = _criar_arquivo_demo_cofre(session, "000000003", "evidencias", "etapa_1_foto.jpg", "EVIDENCIA FOTO DEMO OS 000000003")
        doc_os4 = _criar_arquivo_demo_cofre(session, "000000004", "entrada", "contrato_os_000000004.pdf", "PDF DEMO OS 000000004")
        foto_os4 = _criar_arquivo_demo_cofre(session, "000000004", "evidencias", "etapa_1_foto.jpg", "EVIDENCIA FOTO DEMO OS 000000004")
        nf_pdf_os4 = _criar_arquivo_demo_cofre(session, "000000004", "fiscal", "NF_1024.pdf", "PDF NF 1024 DEMO")
        nf_xml_os4 = _criar_arquivo_demo_cofre(
            session,
            "000000004",
            "fiscal",
            "NF_1024.xml",
            "<NFe><infNFe><ide><nNF>1024</nNF></ide></infNFe></NFe>",
        )

        os_1 = OrdemServico(
            chave_unica="000000001",
            data_hora_abertura=agora - timedelta(days=15),
            registro_legado=False,
            uf="SP",
            cidade="Campinas",
            instituicao_demandante_livre="SEBRAE Regional Campinas",
            id_instituicao_padrao=inst_sp.id_instituicao,
            documento_entrada_path=doc_os1,
            codigo_sgf_contratacao="SGF-2026-1001",
            consultor_email="consultor@slcservicos.com.br",
            status_os="Agendada",
            data_vencimento_os=hoje + timedelta(days=3),
            tempo_total_os_horas=16.0,
            data_previsao_pagamento=hoje + timedelta(days=20),
            valor_fixo_os=Decimal("3200.00"),
            cliente_nome_completo="João Pedro Nogueira",
            cliente_email="joao.nogueira@cliente-exemplo.com.br",
            cliente_telefone="(19) 98811-2233",
            cliente_endereco_completo="Av. Norte-Sul, 1200 — Cambuí, Campinas/SP",
            cliente_cpf="123.456.789-01",
            flag_alerta_5d_expiracao_enviado=False,
            observacoes="OS próxima do vencimento (3 dias) para demonstração do bloqueio e Bot de 5 dias.",
        )

        os_2 = OrdemServico(
            chave_unica="000000002",
            data_hora_abertura=agora - timedelta(days=10),
            registro_legado=False,
            uf="MG",
            cidade="Belo Horizonte",
            instituicao_demandante_livre="FIEMG Unidade Pampulha",
            id_instituicao_padrao=inst_mg.id_instituicao,
            documento_entrada_path=doc_os2,
            codigo_sgf_contratacao="SGF-2026-2044",
            consultor_email="consultor@slcservicos.com.br",
            status_os="Executada",
            data_vencimento_os=hoje + timedelta(days=25),
            tempo_total_os_horas=20.0,
            data_previsao_pagamento=hoje + timedelta(days=15),
            valor_fixo_os=Decimal("4500.00"),
            cliente_nome_completo="Mariana Souza Ribeiro",
            cliente_email="mariana.ribeiro@industria-mg.com.br",
            cliente_telefone="(31) 99722-3344",
            cliente_endereco_completo="Av. Afonso Pena, 2500 — Funcionários, Belo Horizonte/MG",
            cliente_cpf="987.654.321-99",
            flag_alerta_5d_expiracao_enviado=False,
            observacoes="Consultoria de gestão financeira com evidência fotográfica validada.",
        )

        os_3 = OrdemServico(
            chave_unica="000000003",
            data_hora_abertura=agora - timedelta(days=22),
            registro_legado=False,
            uf="RJ",
            cidade="Niterói",
            instituicao_demandante_livre="FIRJAN Leste Fluminense",
            id_instituicao_padrao=inst_rj.id_instituicao,
            documento_entrada_path=doc_os3,
            codigo_sgf_contratacao="SGF-2026-3099",
            consultor_email="consultor@slcservicos.com.br",
            status_os="Aprovada para emissão de NF",
            data_vencimento_os=hoje + timedelta(days=40),
            tempo_total_os_horas=12.0,
            data_previsao_pagamento=hoje + timedelta(days=10),
            valor_fixo_os=Decimal("2800.00"),
            cliente_nome_completo="Carlos Eduardo Teles",
            cliente_email="carlos.teles@metalurgica-rj.com.br",
            cliente_telefone="(21) 99633-4455",
            cliente_endereco_completo="Rua Moreira César, 410 — Icaraí, Niterói/RJ",
            cliente_cpf="456.789.123-45",
            flag_alerta_5d_expiracao_enviado=False,
            observacoes="Aguardando upload do par fiscal PDF + XML pelo perfil Emissor de Notas Fiscais.",
        )

        os_4 = OrdemServico(
            chave_unica="000000004",
            data_hora_abertura=agora - timedelta(days=35),
            registro_legado=False,
            uf="SP",
            cidade="São Paulo",
            instituicao_demandante_livre="SEBRAE Escritório Paulista",
            id_instituicao_padrao=inst_sp.id_instituicao,
            documento_entrada_path=doc_os4,
            codigo_sgf_contratacao="SGF-2026-0880",
            consultor_email="consultor@slcservicos.com.br",
            status_os="Concluída",
            data_vencimento_os=hoje + timedelta(days=60),
            tempo_total_os_horas=24.0,
            data_previsao_pagamento=hoje + timedelta(days=5),
            valor_fixo_os=Decimal("6000.00"),
            cliente_nome_completo="Patrícia Helena Duarte",
            cliente_email="patricia.duarte@comercio-sp.com.br",
            cliente_telefone="(11) 99544-5566",
            cliente_endereco_completo="Av. Paulista, 1578 — Bela Vista, São Paulo/SP",
            cliente_cpf="321.654.987-12",
            flag_alerta_5d_expiracao_enviado=False,
            observacoes="OS finalizada com documentação fiscal completa e validada.",
        )
        session.add_all([os_1, os_2, os_3, os_4])
        session.flush()

        etapas_seed = [
            AgendamentoEtapa(
                chave_unica="000000001",
                numero_etapa=1,
                data_hora_inicio=agora - timedelta(days=1, hours=2),
                data_hora_fim=agora - timedelta(days=1),
                status_etapa="Agendada",
                valor_etapa=Decimal("600.00"),
                google_event_id_central="mock_evt_central_000000001_1",
                google_event_id_consultor="mock_evt_consultor_000000001_1",
                flag_aviso_24h_enviado=True,
                flag_aviso_2h_enviado=True,
            ),
            AgendamentoEtapa(
                chave_unica="000000001",
                numero_etapa=2,
                data_hora_inicio=agora + timedelta(hours=23),
                data_hora_fim=agora + timedelta(hours=26),
                status_etapa="Agendada",
                valor_etapa=Decimal("750.00"),
                google_event_id_central="mock_evt_central_000000001_2",
                google_event_id_consultor="mock_evt_consultor_000000001_2",
                flag_aviso_24h_enviado=False,
                flag_aviso_2h_enviado=False,
            ),
            AgendamentoEtapa(
                chave_unica="000000002",
                numero_etapa=1,
                data_hora_inicio=agora - timedelta(days=3),
                data_hora_fim=agora - timedelta(days=3) + timedelta(hours=4),
                status_etapa="Executada",
                evidencia_atendimento_foto_path=foto_os2,
                valor_etapa=Decimal("900.00"),
                google_event_id_central="mock_evt_central_000000002_1",
                google_event_id_consultor="mock_evt_consultor_000000002_1",
                flag_aviso_24h_enviado=True,
                flag_aviso_2h_enviado=True,
            ),
            AgendamentoEtapa(
                chave_unica="000000002",
                numero_etapa=2,
                data_hora_inicio=agora + timedelta(hours=1, minutes=30),
                data_hora_fim=agora + timedelta(hours=4, minutes=30),
                status_etapa="Agendada",
                valor_etapa=Decimal("850.00"),
                google_event_id_central="mock_evt_central_000000002_2",
                google_event_id_consultor="mock_evt_consultor_000000002_2",
                flag_aviso_24h_enviado=True,
                flag_aviso_2h_enviado=False,
            ),
            AgendamentoEtapa(
                chave_unica="000000003",
                numero_etapa=1,
                data_hora_inicio=agora - timedelta(days=8),
                data_hora_fim=agora - timedelta(days=8) + timedelta(hours=6),
                status_etapa="Executada",
                evidencia_atendimento_foto_path=foto_os3,
                valor_etapa=Decimal("1200.00"),
                google_event_id_central="mock_evt_central_000000003_1",
                google_event_id_consultor="mock_evt_consultor_000000003_1",
                flag_aviso_24h_enviado=True,
                flag_aviso_2h_enviado=True,
            ),
            AgendamentoEtapa(
                chave_unica="000000004",
                numero_etapa=1,
                data_hora_inicio=agora - timedelta(days=20),
                data_hora_fim=agora - timedelta(days=20) + timedelta(hours=8),
                status_etapa="Executada",
                evidencia_atendimento_foto_path=foto_os4,
                valor_etapa=Decimal("1500.00"),
                google_event_id_central="mock_evt_central_000000004_1",
                google_event_id_consultor="mock_evt_consultor_000000004_1",
                flag_aviso_24h_enviado=True,
                flag_aviso_2h_enviado=True,
            ),
        ]
        session.add_all(etapas_seed)

        session.add(
            AnexoFiscalOS(
                chave_unica="000000004",
                identificador_pagamento_parcela="Parcela Única — 100%",
                numero_nf="NF-2026-1024",
                data_emissao_nf=hoje - timedelta(days=4),
                status_documento="Ativa",
                arquivo_nf_pdf_path=nf_pdf_os4,
                arquivo_nf_xml_path=nf_xml_os4,
                arquivos_complementares_path=None,
                enviado_por="fiscal@slcservicos.com.br",
                data_hora_upload=agora - timedelta(days=4),
            )
        )

        session.add(
            LogAuditoria(
                data_hora=datetime.now(),
                usuario_email="sistema@slcservicos.com.br",
                perfil_usuario="Sistema",
                tabela_afetada="ordens_servico",
                chave_registro="SEED_INICIAL",
                operacao="CREATE",
                resumo_alteracao=f"Inicialização do banco ({DB_BACKEND_LABEL}) com 5 usuários, 3 instituições e 4 OSs demo.",
            )
        )

        session.commit()
