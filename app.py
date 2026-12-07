"""
app.py — Interface Web Completa Cloud-Ready (Streamlit Community Cloud + Neon PostgreSQL / SQLite Local)
Sistema Centralizado de Gestão de Ordens de Serviço (Multi-UF e Multi-Entidade)
SLC Comércio de Produtos e Serviços Ltda
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Optional

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from streamlit_option_menu import option_menu

from database import (
    DB_BACKEND_LABEL,
    IS_SQLITE,
    OPERACOES_AUDITORIA,
    PERFIS_ACESSO,
    STATUS_OS_FLOW,
    STATUS_OS_VALIDOS,
    UFS_BRASIL,
    SessionLocal,
    UsuarioSistema,
    init_and_seed_db,
)
from scheduler_bots import (
    executar_varredura_expiracao_5_dias,
    executar_varredura_lembretes_etapas,
    iniciar_scheduler_bots,
    obter_status_scheduler,
)
from services import (
    BusinessRuleError,
    GoogleCalendarAdapter,
    SandboxNotificationStore,
    StorageVaultService,
    adicionar_anexo_fiscal,
    atualizar_dados_gerais_os,
    atualizar_parametros_notificacao,
    autenticar_usuario,
    calcular_metricas_dashboard,
    cancelar_anexo_fiscal,
    criar_etapa,
    criar_ordem_servico,
    exportar_relatorio_xlsx,
    finalizar_ou_atualizar_etapa,
    listar_instituicoes,
    listar_logs_auditoria,
    listar_ordens_servico,
    listar_usuarios,
    mascarar_cpf,
    obter_os_por_chave,
    obter_parametro_notificacao,
    obter_pendencias_diarias,
    pode_administrar_sistema,
    pode_criar_ou_editar_os,
    pode_executar_etapa,
    pode_gerenciar_cofre_fiscal,
    pode_gerenciar_etapas,
    pode_ver_financeiro_completo,
    pode_ver_valores_totais_os,
    reagendar_etapa,
    salvar_instituicao,
    salvar_usuario,
    transicionar_status_os,
)

# =============================================================================
# CONFIGURAÇÃO DA PÁGINA E BOOTSTRAP ÚNICO
# =============================================================================
st.set_page_config(
    page_title="SLC — Sistema Centralizado de Ordens de Serviço",
    page_icon="📋",
    layout="wide",
    initial_sidebar_state="expanded",
)


@st.cache_resource
def bootstrap_sistema() -> bool:
    """Inicializa o banco (Neon ou SQLite) com seed e sobe o APScheduler em thread única."""
    init_and_seed_db()
    iniciar_scheduler_bots()
    return True


bootstrap_sistema()

st.markdown(
    """
    <style>
    .slc-header {
        padding: 0.75rem 1rem;
        border-radius: 8px;
        background: linear-gradient(90deg, #1F4E78 0%, #2C6E9B 100%);
        color: #FFFFFF;
        margin-bottom: 1rem;
    }
    .slc-stepper {
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
        margin: 0.75rem 0 1rem 0;
    }
    .slc-step {
        padding: 6px 10px;
        border-radius: 6px;
        font-size: 0.80rem;
        font-weight: 600;
        border: 1px solid #CBD5E1;
        background-color: #F8FAFC;
        color: #475569;
    }
    .slc-step-done {
        background-color: #DCFCE7;
        border-color: #16A34A;
        color: #166534;
    }
    .slc-step-active {
        background-color: #1F4E78;
        border-color: #1F4E78;
        color: #FFFFFF;
    }
    .slc-step-cancelled {
        background-color: #FEE2E2;
        border-color: #DC2626;
        color: #991B1B;
    }
    .pendencia-atrasada {
        background-color: #FEE2E2;
        border-left: 6px solid #DC2626;
        color: #991B1B;
        padding: 12px 14px;
        border-radius: 6px;
        margin-bottom: 8px;
    }
    .pendencia-em-dia {
        background-color: #F8FAFC;
        border-left: 6px solid #1F4E78;
        color: #1E293B;
        padding: 12px 14px;
        border-radius: 6px;
        margin-bottom: 8px;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


# =============================================================================
# CONTROLE DE SESSÃO (AUTENTICAÇÃO & QUICK-SWITCH)
# =============================================================================
def obter_usuario_logado() -> Optional[UsuarioSistema]:
    email = st.session_state.get("usuario_email")
    if not email:
        return None
    with SessionLocal() as session:
        user = session.get(UsuarioSistema, email)
        if user and user.ativo:
            return user
    st.session_state.pop("usuario_email", None)
    return None


def definir_usuario_logado(email: str) -> None:
    st.session_state["usuario_email"] = email


def render_stepper_os(status_atual: str) -> None:
    if status_atual == "Cancelada":
        st.markdown(
            '<div class="slc-stepper"><span class="slc-step slc-step-cancelled">✖ OS CANCELADA</span></div>',
            unsafe_allow_html=True,
        )
        return

    idx_atual = STATUS_OS_FLOW.index(status_atual) if status_atual in STATUS_OS_FLOW else 0
    blocos = []
    for idx, fase in enumerate(STATUS_OS_FLOW):
        if idx < idx_atual:
            cls = "slc-step slc-step-done"
            prefixo = "✓ "
        elif idx == idx_atual:
            cls = "slc-step slc-step-active"
            prefixo = "● "
        else:
            cls = "slc-step"
            prefixo = f"{idx + 1}. "
        blocos.append(f'<span class="{cls}">{prefixo}{fase}</span>')
    st.markdown(f'<div class="slc-stepper">{"".join(blocos)}</div>', unsafe_allow_html=True)


# =============================================================================
# TELA 1: LOGIN & QUICK-SWITCH DEMO
# =============================================================================
def tela_login_quick_switch(usuario_atual: Optional[UsuarioSistema]) -> None:
    st.markdown(
        '<div class="slc-header"><h3>🔐 Acesso ao Sistema — SLC Comércio de Produtos e Serviços Ltda</h3>'
        '<span>Autenticação por perfil RBAC ou troca rápida (Quick-Switch Demo)</span></div>',
        unsafe_allow_html=True,
    )

    col_login, col_demo = st.columns([1, 1.3], gap="large")

    with col_login:
        st.subheader("Login Tradicional")
        with st.form("form_login"):
            email_in = st.text_input("E-mail de Login", placeholder="gestor@slcservicos.com.br")
            senha_in = st.text_input("Senha", type="password", placeholder="Senha padrão demo: slc123")
            submit = st.form_submit_button("Entrar", type="primary", use_container_width=True)
            if submit:
                with SessionLocal() as session:
                    user = autenticar_usuario(session, email_in, senha_in)
                if user:
                    definir_usuario_logado(user.email_login)
                    st.success(f"Bem-vindo(a), {user.nome_completo}!")
                    st.rerun()
                else:
                    st.error("Credenciais inválidas ou usuário inativo.")

        if usuario_atual:
            st.info(f"Sessão ativa: **{usuario_atual.nome_completo}** (`{usuario_atual.perfil_acesso}`)")
            if st.button("Sair da Sessão", use_container_width=True):
                st.session_state.pop("usuario_email", None)
                st.rerun()

    with col_demo:
        st.subheader("Quick-Switch Demo (5 Perfis RBAC)")
        st.caption("Clique em qualquer perfil abaixo para testar instantaneamente as regras de acesso, RLS e LGPD:")
        perfis_demo = [
            ("Gestor Geral", "gestor@slcservicos.com.br", "Acesso irrestrito, CPF sem máscara, financeiro completo, logs e Bots."),
            ("Cadastrador", "cadastrador@slcservicos.com.br", "Abertura/edição de OSs e pendências; CPF mascarado após criação."),
            ("Agendador", "agendador@slcservicos.com.br", "Gestão de etapas (máx. 10), trava de 5 dias e Dual Sync Calendar."),
            ("Emissor de Notas Fiscais", "fiscal@slcservicos.com.br", "Cofre Fiscal (paridade PDF + XML) e transição financeira."),
            ("Consultor Independente", "consultor@slcservicos.com.br", "Row-Level Security (apenas suas OSs), evidência fotográfica; sem valores totais/CPF."),
        ]
        for perfil, email_demo, desc in perfis_demo:
            ativo_mark = " ✅ (Ativo)" if usuario_atual and usuario_atual.email_login == email_demo else ""
            if st.button(f"Entrar como {perfil}{ativo_mark}", key=f"qs_{email_demo}", use_container_width=True):
                definir_usuario_logado(email_demo)
                st.rerun()
            st.caption(f"↳ `{email_demo}` — {desc}")


# =============================================================================
# TELA 2: DASHBOARD GERENCIAL (KPI 1 E KPI 2)
# =============================================================================
def tela_dashboard_gerencial(usuario: UsuarioSistema) -> None:
    st.markdown(
        '<div class="slc-header"><h3>📊 Dashboard Gerencial</h3>'
        '<span>Filtros dinâmicos globais por período — Produtividade (Horas) e Composição Financeira</span></div>',
        unsafe_allow_html=True,
    )

    hoje = date.today()
    c1, c2 = st.columns(2)
    with c1:
        data_inicio = st.date_input("Data_Inicio", value=hoje - timedelta(days=30), format="DD/MM/YYYY")
    with c2:
        data_fim = st.date_input("Data_Fim", value=hoje + timedelta(days=60), format="DD/MM/YYYY")

    if data_fim < data_inicio:
        st.error("A 'Data_Fim' deve ser maior ou igual à 'Data_Inicio'.")
        return

    with SessionLocal() as session:
        metricas = calcular_metricas_dashboard(session, usuario, data_inicio, data_fim)

    col_m1, col_m2, col_m3, col_m4 = st.columns(4)
    col_m1.metric("OSs Visíveis (RBAC)", f"{metricas['total_oss_visiveis']}")
    col_m2.metric("KPI 1 — Horas Programadas Global", f"{metricas['horas_global']:.2f} h")

    if pode_ver_valores_totais_os(usuario.perfil_acesso):
        col_m3.metric(
            "KPI 2A — Previsão Pós-Finalização",
            f"R$ {metricas['previsao_pos_finalizacao']:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
        )
        col_m4.metric(
            "KPI 2B — Parcelas em Andamento",
            f"R$ {metricas['parcelas_em_andamento']:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."),
        )
    else:
        col_m3.metric("KPI 2A — Previsão Pós-Finalização", "Restrito (RBAC)")
        col_m4.metric("KPI 2B — Parcelas em Andamento", "Restrito (RBAC)")

    st.subheader("KPI 1 — Produtividade: Horas Programadas por Consultor")
    if metricas["horas_por_consultor"]:
        df_horas = pd.DataFrame(
            [
                {"Consultor": "TOTAL GLOBAL", "Horas Programadas": metricas["horas_global"], "Tipo": "Global"},
                *[
                    {"Consultor": nome, "Horas Programadas": hrs, "Tipo": "Consultor"}
                    for nome, hrs in metricas["horas_por_consultor"].items()
                ],
            ]
        )
        fig_horas = px.bar(
            df_horas,
            x="Consultor",
            y="Horas Programadas",
            color="Tipo",
            text_auto=".1f",
            color_discrete_map={"Global": "#1F4E78", "Consultor": "#3B82F6"},
            title="Horas Programadas no Período (Global vs. Consultor)",
        )
        fig_horas.update_layout(height=380, xaxis_title="", yaxis_title="Horas")
        st.plotly_chart(fig_horas, use_container_width=True)
    else:
        st.info("Nenhuma etapa programada encontrada dentro do período selecionado.")

    st.subheader("KPI 2 — Composição Financeira (Previsão Pós-Finalização vs. Parcelas em Andamento)")
    if not pode_ver_valores_totais_os(usuario.perfil_acesso):
        st.warning(
            "Conforme a matriz RBAC, a composição financeira consolidada está disponível apenas para "
            "'Gestor Geral' e 'Emissor de Notas Fiscais'."
        )
        return

    serie = metricas["serie_financeira_mensal"]
    if serie:
        meses = list(serie.keys())
        pos_fin = [serie[m]["Previsão Pós-Finalização"] for m in meses]
        em_and = [serie[m]["Parcelas em Andamento"] for m in meses]

        fig_fin = go.Figure(
            data=[
                go.Bar(name="Previsão Pós-Finalização (OSs Finalizadas)", x=meses, y=pos_fin, marker_color="#1F4E78"),
                go.Bar(name="Parcelas em Andamento (Etapas Ativas)", x=meses, y=em_and, marker_color="#38BDF8"),
            ]
        )
        fig_fin.update_layout(
            barmode="stack",
            height=400,
            title="Valor Planejado para Recebimento no Período (R$)",
            xaxis_title="Mês de Referência",
            yaxis_title="Valor (R$)",
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1),
        )
        st.plotly_chart(fig_fin, use_container_width=True)
    else:
        st.info("Não há movimentações financeiras previstas no período filtrado.")


# =============================================================================
# TELA 3: RELATÓRIO DIÁRIO DE PENDÊNCIAS (PULL SOB DEMANDA)
# =============================================================================
def tela_pendencias_diarias(usuario: UsuarioSistema) -> None:
    st.markdown(
        '<div class="slc-header"><h3>🔔 Relatório Diário de Pendências (Pull sob Demanda)</h3>'
        '<span>Visão exclusiva em tela filtrada pelo usuário logado — prazos vencidos (&lt; agora) em VERMELHO</span></div>',
        unsafe_allow_html=True,
    )

    col_btn, col_info = st.columns([1, 3])
    with col_btn:
        carregar = st.button("🔄 Consultar Pendências Agora", type="primary", use_container_width=True)
    with col_info:
        st.caption(f"Usuário: **{usuario.nome_completo}** | Perfil: **{usuario.perfil_acesso}** | Modo Pull (sem envio de e-mail)")

    if carregar or st.session_state.get("pendencias_carregadas"):
        st.session_state["pendencias_carregadas"] = True
        with SessionLocal() as session:
            pendencias = obter_pendencias_diarias(session, usuario)

        total = len(pendencias)
        atrasadas = sum(1 for p in pendencias if p["atrasada"])
        m1, m2 = st.columns(2)
        m1.metric("Total de Pendências", total)
        m2.metric("Pendências Vencidas (Atrasadas)", atrasadas)

        if not pendencias:
            st.success("Nenhuma pendência aberta sob sua responsabilidade no momento.")
            return

        for item in pendencias:
            prazo_str = item["prazo"].strftime("%d/%m/%Y %H:%M")
            if item["atrasada"]:
                st.markdown(
                    f"""
                    <div class="pendencia-atrasada">
                        <strong>🔴 ATRASADA — OS {item['chave_unica']} ({item['uf']}) | {item['tipo']}</strong><br/>
                        {item['descricao']}<br/>
                        <small><strong>Prazo vencido:</strong> {prazo_str} | <strong>Responsável:</strong> {item['responsavel']}</small>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
            else:
                st.markdown(
                    f"""
                    <div class="pendencia-em-dia">
                        <strong>🟦 OS {item['chave_unica']} ({item['uf']}) | {item['tipo']}</strong><br/>
                        {item['descricao']}<br/>
                        <small><strong>Prazo previsto:</strong> {prazo_str} | <strong>Responsável:</strong> {item['responsavel']}</small>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )
    else:
        st.info("Clique em **Consultar Pendências Agora** para carregar sua lista de pendências sob demanda.")


# =============================================================================
# TELA 4: ORDENS DE SERVIÇO (LISTAGEM, ABERTURA, STEPPER E 4 ABAS)
# =============================================================================
def _render_form_nova_os(usuario: UsuarioSistema) -> None:
    st.subheader("Nova Ordem de Serviço")
    with SessionLocal() as session:
        instituicoes = listar_instituicoes(session, apenas_ativas=True)
        consultores = listar_usuarios(session, apenas_ativos=True, perfil="Consultor Independente")

    inst_map = {f"{i.nome_instituicao_padrao} ({i.uf_sede})": i.id_instituicao for i in instituicoes}
    cons_map = {f"{c.nome_completo} ({c.email_login})": c.email_login for c in consultores}

    with st.form("form_nova_os", clear_on_submit=True):
        registro_legado = st.checkbox(
            "Registro Legado (dispensa obrigatoriedade retroativa de documento de entrada e campos completos)",
            value=False,
        )
        c1, c2, c3 = st.columns(3)
        uf = c1.selectbox("UF*", options=list(UFS_BRASIL), index=UFS_BRASIL.index("SP"))
        cidade = c2.text_input("Cidade*")
        codigo_sgf = c3.text_input("Código SGF / Contratação (opcional)")

        c4, c5 = st.columns(2)
        inst_livre = c4.text_input("Instituição Demandante (Texto Livre)*")
        inst_label = c5.selectbox("Instituição Padrão*", options=[""] + list(inst_map.keys()))

        c6, c7, c8 = st.columns(3)
        cons_label = c6.selectbox("Consultor Responsável*", options=[""] + list(cons_map.keys()))
        data_venc = c7.date_input("Data de Vencimento da OS*", value=date.today() + timedelta(days=30), format="DD/MM/YYYY")
        tempo_total = c8.number_input("Tempo Total da Consultoria (horas)*", min_value=0.0, value=16.0, step=1.0)

        c9, c10 = st.columns(2)
        valor_fixo = c9.number_input("Valor Fixo da OS (R$)*", min_value=0.0, value=3000.0, step=100.0)
        usar_prev_pgto = c10.checkbox("Informar Data Previsão de Pagamento")
        data_prev_pgto = (
            st.date_input("Data Previsão de Pagamento", value=date.today() + timedelta(days=45), format="DD/MM/YYYY")
            if usar_prev_pgto
            else None
        )

        st.markdown("**Dados do Cliente Final (LGPD)**")
        cl1, cl2, cl3 = st.columns(3)
        cli_nome = cl1.text_input("Nome Completo do Cliente*")
        cli_email = cl2.text_input("E-mail do Cliente*")
        cli_tel = cl3.text_input("Telefone do Cliente*")

        cl4, cl5 = st.columns([2, 1])
        cli_end = cl4.text_input("Endereço Completo do Cliente*")
        cli_cpf = cl5.text_input("CPF do Cliente*", placeholder="000.000.000-00")

        doc_entrada = st.file_uploader(
            "Documento de Entrada (OS / Contrato — máx. 5 MB, salvo no Cofre Persistente)*",
            type=["pdf", "docx", "png", "jpg", "jpeg"],
        )
        obs = st.text_area("Observações Gerais (opcional)")

        enviar = st.form_submit_button("Cadastrar Ordem de Serviço", type="primary", use_container_width=True)
        if enviar:
            dados = {
                "registro_legado": registro_legado,
                "uf": uf,
                "cidade": cidade,
                "instituicao_demandante_livre": inst_livre,
                "id_instituicao_padrao": inst_map.get(inst_label),
                "codigo_sgf_contratacao": codigo_sgf,
                "consultor_email": cons_map.get(cons_label),
                "data_vencimento_os": data_venc,
                "tempo_total_os_horas": tempo_total,
                "data_previsao_pagamento": data_prev_pgto,
                "valor_fixo_os": Decimal(str(valor_fixo)),
                "cliente_nome_completo": cli_nome,
                "cliente_email": cli_email,
                "cliente_telefone": cli_tel,
                "cliente_endereco_completo": cli_end,
                "cliente_cpf": cli_cpf,
                "observacoes": obs,
            }
            try:
                with SessionLocal() as session:
                    os_criada = criar_ordem_servico(
                        session=session,
                        ator=usuario,
                        dados=dados,
                        documento_entrada_bytes=doc_entrada.getvalue() if doc_entrada else None,
                        documento_entrada_filename=doc_entrada.name if doc_entrada else None,
                    )
                st.success(f"OS **{os_criada.chave_unica}** cadastrada com sucesso! Chave única gerada atomicamente.")
                st.session_state["os_selecionada"] = os_criada.chave_unica
                st.rerun()
            except BusinessRuleError as exc:
                st.error(str(exc))


def tela_ordens_servico(usuario: UsuarioSistema) -> None:
    st.markdown(
        '<div class="slc-header"><h3>📋 Gestão de Ordens de Serviço</h3>'
        '<span>Listagem com RBAC/RLS, abertura com Cofre Persistente, Máquina de Estados, Etapas/Agenda e Cofre Fiscal PDF+XML</span></div>',
        unsafe_allow_html=True,
    )

    modo = st.radio(
        "Modo de Operação",
        options=["Consultar & Gerenciar OSs", "+ Abrir Nova OS"] if pode_criar_ou_editar_os(usuario.perfil_acesso) else ["Consultar & Gerenciar OSs"],
        horizontal=True,
    )

    if modo == "+ Abrir Nova OS":
        _render_form_nova_os(usuario)
        return

    with SessionLocal() as session:
        ordens = listar_ordens_servico(session, usuario)

    if not ordens:
        st.info("Nenhuma Ordem de Serviço disponível para o seu perfil.")
        return

    linhas_resumo = []
    for o in ordens:
        row = {
            "Chave Única": o.chave_unica,
            "UF": o.uf,
            "Cidade": o.cidade or "—",
            "Instituição": o.instituicao_padrao.nome_instituicao_padrao if o.instituicao_padrao else (o.instituicao_demandante_livre or "—"),
            "Status": o.status_os,
            "Vencimento": o.data_vencimento_os.strftime("%d/%m/%Y"),
            "Consultor": o.consultor.nome_completo if o.consultor else "—",
            "Etapas": len(o.etapas),
            "CPF Cliente (LGPD)": mascarar_cpf(o.cliente_cpf, usuario.perfil_acesso),
        }
        if pode_ver_financeiro_completo(usuario.perfil_acesso):
            row["Valor Previsto (R$)"] = float(o.valor_total_previsto_os)
        linhas_resumo.append(row)

    st.dataframe(pd.DataFrame(linhas_resumo), use_container_width=True, hide_index=True)

    chaves = [o.chave_unica for o in ordens]
    chave_default = st.session_state.get("os_selecionada")
    idx_default = chaves.index(chave_default) if chave_default in chaves else 0
    chave_escolhida = st.selectbox("Selecione uma OS para detalhamento e ações:", options=chaves, index=idx_default)
    st.session_state["os_selecionada"] = chave_escolhida

    with SessionLocal() as session:
        os_obj = obter_os_por_chave(session, usuario, chave_escolhida)
        logs_os = listar_logs_auditoria(session, chave_registro=chave_escolhida, limite=100)

    if not os_obj:
        st.error("OS não encontrada ou acesso negado.")
        return

    st.markdown(f"### OS `{os_obj.chave_unica}` — {os_obj.uf}/{os_obj.cidade or 'N/A'}")
    render_stepper_os(os_obj.status_os)

    col_st1, col_st2 = st.columns([2, 1])
    with col_st1:
        novo_status = st.selectbox(
            "Transicionar Status da OS (Máquina de Estados):",
            options=list(STATUS_OS_VALIDOS),
            index=STATUS_OS_VALIDOS.index(os_obj.status_os),
            key=f"sel_status_{os_obj.chave_unica}",
        )
    with col_st2:
        st.write("")
        st.write("")
        if st.button("Aplicar Transição de Status", type="primary", use_container_width=True):
            try:
                with SessionLocal() as session:
                    transicionar_status_os(session, usuario, os_obj.chave_unica, novo_status)
                st.success(f"Status atualizado para **{novo_status}**.")
                st.rerun()
            except BusinessRuleError as exc:
                st.error(str(exc))

    tab_geral, tab_etapas, tab_fiscal, tab_logs = st.tabs(
        ["📄 Dados Gerais", "📅 Etapas / Agenda", "🧾 Cofre Fiscal (PDF + XML)", "🛡️ Logs da OS"]
    )

    with tab_geral:
        k1, k2, k3, k4 = st.columns(4)
        k1.metric("Chave Única (Read-Only)", os_obj.chave_unica)
        k2.metric("Última Fase", os_obj.ultima_fase)
        k3.metric("Próxima Fase", os_obj.proxima_fase)
        k4.metric("Vencimento", os_obj.data_vencimento_os.strftime("%d/%m/%Y"))

        if pode_ver_financeiro_completo(usuario.perfil_acesso):
            f1, f2, f3 = st.columns(3)
            f1.metric("Valor Fixo OS", f"R$ {float(os_obj.valor_fixo_os):,.2f}")
            f2.metric("Soma Etapas Executadas (Virtual)", f"R$ {float(os_obj.soma_valores_etapas):,.2f}")
            f3.metric("Valor Total Previsto (Virtual)", f"R$ {float(os_obj.valor_total_previsto_os):,.2f}")
        else:
            st.info("Valores financeiros totais ocultos para o perfil 'Consultor Independente' (RBAC).")

        st.markdown("**Dados do Cliente Final (Proteção LGPD)**")
        c_lgpd1, c_lgpd2, c_lgpd3 = st.columns(3)
        c_lgpd1.write(f"**Cliente:** {os_obj.cliente_nome_completo or '—'}")
        c_lgpd2.write(f"**CPF:** `{mascarar_cpf(os_obj.cliente_cpf, usuario.perfil_acesso)}`")
        c_lgpd3.write(f"**Telefone:** {os_obj.cliente_telefone or '—'}")
        st.write(f"**E-mail:** {os_obj.cliente_email or '—'} | **Endereço:** {os_obj.cliente_endereco_completo or '—'}")

        arq_entrada = StorageVaultService.ler_arquivo(os_obj.documento_entrada_path)
        if arq_entrada:
            nome_arq, bytes_arq = arq_entrada
            st.download_button(
                label=f"⬇️ Baixar Documento de Entrada ({nome_arq})",
                data=bytes_arq,
                file_name=nome_arq,
                key=f"dl_doc_{os_obj.chave_unica}",
            )
        else:
            st.write(f"**Documento de Entrada:** `{os_obj.documento_entrada_path or 'Não anexado (Legado)'}`")

        if pode_criar_ou_editar_os(usuario.perfil_acesso):
            with st.expander("✏️ Editar Dados Gerais da OS"):
                with st.form(f"edit_os_{os_obj.chave_unica}"):
                    ec1, ec2 = st.columns(2)
                    ed_cidade = ec1.text_input("Cidade", value=os_obj.cidade or "")
                    ed_venc = ec2.date_input("Data Vencimento", value=os_obj.data_vencimento_os, format="DD/MM/YYYY")
                    ec3, ec4 = st.columns(2)
                    ed_horas = ec3.number_input("Tempo Total (h)", min_value=0.0, value=float(os_obj.tempo_total_os_horas))
                    ed_valor = ec4.number_input("Valor Fixo (R$)", min_value=0.0, value=float(os_obj.valor_fixo_os))
                    ed_prev = st.date_input(
                        "Data Previsão Pagamento",
                        value=os_obj.data_previsao_pagamento or (date.today() + timedelta(days=30)),
                        format="DD/MM/YYYY",
                    )
                    ed_obs = st.text_area("Observações", value=os_obj.observacoes or "")
                    if st.form_submit_button("Salvar Alterações", type="primary"):
                        try:
                            with SessionLocal() as session:
                                atualizar_dados_gerais_os(
                                    session,
                                    usuario,
                                    os_obj.chave_unica,
                                    {
                                        "cidade": ed_cidade,
                                        "data_vencimento_os": ed_venc,
                                        "tempo_total_os_horas": ed_horas,
                                        "valor_fixo_os": Decimal(str(ed_valor)),
                                        "data_previsao_pagamento": ed_prev,
                                        "observacoes": ed_obs,
                                    },
                                )
                            st.success("Dados da OS atualizados com auditoria LGPD.")
                            st.rerun()
                        except BusinessRuleError as exc:
                            st.error(str(exc))

    with tab_etapas:
        st.caption(
            f"Etapas cadastradas: **{len(os_obj.etapas)} / 10** | "
            f"Modo Google Calendar Dual Sync: `{GoogleCalendarAdapter.modo_operacao()}`"
        )

        if os_obj.etapas:
            df_etapas = pd.DataFrame(
                [
                    {
                        "ID": e.id_etapa,
                        "Nº": e.numero_etapa,
                        "Início": e.data_hora_inicio.strftime("%d/%m/%Y %H:%M"),
                        "Fim": e.data_hora_fim.strftime("%d/%m/%Y %H:%M"),
                        "Horas": e.horas_programadas_etapa,
                        "Status": e.status_etapa,
                        "Valor Etapa (R$)": float(e.valor_etapa),
                        "Evidência Foto": Path(e.evidencia_atendimento_foto_path).name if e.evidencia_atendimento_foto_path else "Pendente",
                        "Aviso 24h": "✅" if e.flag_aviso_24h_enviado else "⏳",
                        "Aviso 2h": "✅" if e.flag_aviso_2h_enviado else "⏳",
                        "Event ID Central": e.google_event_id_central or "—",
                        "Event ID Consultor": e.google_event_id_consultor or "—",
                    }
                    for e in os_obj.etapas
                ]
            )
            st.dataframe(df_etapas, use_container_width=True, hide_index=True)
        else:
            st.info("Nenhuma etapa agendada para esta OS.")

        col_act1, col_act2 = st.columns(2)

        with col_act1:
            if pode_gerenciar_etapas(usuario.perfil_acesso):
                with st.expander("➕ Agendar Nova Etapa (Dual Sync Google Calendar)", expanded=True):
                    with st.form(f"nova_etapa_{os_obj.chave_unica}"):
                        dt_dia = st.date_input("Data da Etapa", value=date.today() + timedelta(days=2), format="DD/MM/YYYY")
                        t_ini = st.time_input("Hora Início", value=time(9, 0))
                        t_fim = st.time_input("Hora Término", value=time(12, 0))
                        val_et = st.number_input("Valor da Etapa (R$)", min_value=0.0, value=750.0, step=50.0)
                        if st.form_submit_button("Agendar Etapa", type="primary", use_container_width=True):
                            dt_inicio = datetime.combine(dt_dia, t_ini)
                            dt_fim = datetime.combine(dt_dia, t_fim)
                            try:
                                with SessionLocal() as session:
                                    criar_etapa(session, usuario, os_obj.chave_unica, dt_inicio, dt_fim, Decimal(str(val_et)))
                                st.success("Etapa agendada e sincronizada em Dual Sync!")
                                st.rerun()
                            except BusinessRuleError as exc:
                                st.error(str(exc))

        with col_act2:
            if os_obj.etapas and pode_executar_etapa(usuario.perfil_acesso):
                etapa_opts = {
                    f"Etapa {e.numero_etapa} ({e.status_etapa}) — {e.data_hora_inicio.strftime('%d/%m %H:%M')}": e.id_etapa
                    for e in os_obj.etapas
                }
                etapa_sel_label = st.selectbox("Selecione uma Etapa para Ação:", options=list(etapa_opts.keys()))
                id_etapa_sel = etapa_opts[etapa_sel_label]

                with st.expander("📸 Finalizar Etapa (Executada / No Show — Foto Obrigatória)", expanded=True):
                    with st.form(f"exec_etapa_{id_etapa_sel}"):
                        st_final = st.selectbox("Novo Status", options=["Executada", "No Show"])
                        foto_up = st.file_uploader("Foto de Evidência de Atendimento / No Show* (máx. 5 MB)", type=["jpg", "jpeg", "png", "pdf"])
                        if st.form_submit_button("Confirmar Finalização da Etapa", type="primary", use_container_width=True):
                            try:
                                with SessionLocal() as session:
                                    finalizar_ou_atualizar_etapa(
                                        session,
                                        usuario,
                                        id_etapa_sel,
                                        st_final,
                                        foto_bytes=foto_up.getvalue() if foto_up else None,
                                        foto_filename=foto_up.name if foto_up else None,
                                    )
                                st.success(f"Etapa atualizada para **{st_final}** com evidência salva no cofre.")
                                st.rerun()
                            except BusinessRuleError as exc:
                                st.error(str(exc))

                if pode_gerenciar_etapas(usuario.perfil_acesso):
                    with st.expander("🔄 Reagendar Etapa (Reseta Flags 24h/2h + Atualiza Agenda)"):
                        with st.form(f"reag_etapa_{id_etapa_sel}"):
                            nd_dia = st.date_input("Nova Data", value=date.today() + timedelta(days=3), format="DD/MM/YYYY")
                            nt_ini = st.time_input("Nova Hora Início", value=time(14, 0))
                            nt_fim = st.time_input("Nova Hora Término", value=time(17, 0))
                            if st.form_submit_button("Confirmar Reagendamento", use_container_width=True):
                                try:
                                    with SessionLocal() as session:
                                        reagendar_etapa(
                                            session,
                                            usuario,
                                            id_etapa_sel,
                                            datetime.combine(nd_dia, nt_ini),
                                            datetime.combine(nd_dia, nt_fim),
                                        )
                                    st.success("Etapa reagendada, flags 24h/2h resetadas e agendas atualizadas sem duplicação.")
                                    st.rerun()
                                except BusinessRuleError as exc:
                                    st.error(str(exc))

    with tab_fiscal:
        st.caption("O sistema não emite NF. Para conclusão fiscal exige-se ao menos 1 anexo 'Ativa' com o par obrigatório (PDF + XML).")
        if os_obj.anexos_fiscais:
            df_fis = pd.DataFrame(
                [
                    {
                        "ID": a.id_anexo,
                        "Parcela": a.identificador_pagamento_parcela,
                        "Nº NF": a.numero_nf,
                        "Emissão": a.data_emissao_nf.strftime("%d/%m/%Y"),
                        "Status": a.status_documento,
                        "Arquivo PDF": Path(a.arquivo_nf_pdf_path).name,
                        "Arquivo XML": Path(a.arquivo_nf_xml_path).name,
                        "Enviado Por": a.enviado_por,
                        "Upload": a.data_hora_upload.strftime("%d/%m/%Y %H:%M"),
                    }
                    for a in os_obj.anexos_fiscais
                ]
            )
            st.dataframe(df_fis, use_container_width=True, hide_index=True)

            # Botões de download dos anexos salvos no cofre persistente
            for a in os_obj.anexos_fiscais:
                dc1, dc2 = st.columns(2)
                pdf_data = StorageVaultService.ler_arquivo(a.arquivo_nf_pdf_path)
                xml_data = StorageVaultService.ler_arquivo(a.arquivo_nf_xml_path)
                if pdf_data:
                    dc1.download_button(
                        f"⬇️ NF {a.numero_nf} (PDF)",
                        data=pdf_data[1],
                        file_name=pdf_data[0],
                        key=f"dl_pdf_{a.id_anexo}",
                    )
                if xml_data:
                    dc2.download_button(
                        f"⬇️ NF {a.numero_nf} (XML)",
                        data=xml_data[1],
                        file_name=xml_data[0],
                        key=f"dl_xml_{a.id_anexo}",
                    )

            if pode_gerenciar_cofre_fiscal(usuario.perfil_acesso):
                ativos = [a for a in os_obj.anexos_fiscais if a.status_documento == "Ativa"]
                if ativos:
                    anexo_canc = st.selectbox(
                        "Cancelar NF existente (mantém histórico para reemissão):",
                        options=ativos,
                        format_func=lambda a: f"NF {a.numero_nf} — {a.identificador_pagamento_parcela}",
                    )
                    if st.button("Marcar NF como Cancelada"):
                        try:
                            with SessionLocal() as session:
                                cancelar_anexo_fiscal(session, usuario, anexo_canc.id_anexo)
                            st.warning(f"NF {anexo_canc.numero_nf} marcada como Cancelada.")
                            st.rerun()
                        except BusinessRuleError as exc:
                            st.error(str(exc))
        else:
            st.info("Nenhum documento fiscal anexado a esta OS.")

        if pode_gerenciar_cofre_fiscal(usuario.perfil_acesso):
            with st.expander("➕ Anexar Par Fiscal (PDF + XML Obrigatórios)", expanded=True):
                with st.form(f"form_fiscal_{os_obj.chave_unica}", clear_on_submit=True):
                    fc1, fc2, fc3 = st.columns(3)
                    parc = fc1.text_input("Identificador Pagamento / Parcela*", placeholder="Parcela 1/1")
                    num_nf = fc2.text_input("Número da NF*", placeholder="NF-2026-0001")
                    dt_em = fc3.date_input("Data de Emissão*", value=date.today(), format="DD/MM/YYYY")

                    up_pdf = st.file_uploader("Arquivo NF PDF (Obrigatório, máx. 5 MB)*", type=["pdf"])
                    up_xml = st.file_uploader("Arquivo NF XML (Obrigatório, máx. 5 MB)*", type=["xml"])
                    up_comp = st.file_uploader("Arquivo Complementar (Opcional, máx. 5 MB)", type=["pdf", "zip", "png", "jpg"])

                    if st.form_submit_button("Salvar no Cofre Fiscal", type="primary", use_container_width=True):
                        try:
                            with SessionLocal() as session:
                                adicionar_anexo_fiscal(
                                    session=session,
                                    ator=usuario,
                                    chave_unica=os_obj.chave_unica,
                                    identificador_pagamento_parcela=parc,
                                    numero_nf=num_nf,
                                    data_emissao_nf=dt_em,
                                    pdf_bytes=up_pdf.getvalue() if up_pdf else None,
                                    pdf_filename=up_pdf.name if up_pdf else None,
                                    xml_bytes=up_xml.getvalue() if up_xml else None,
                                    xml_filename=up_xml.name if up_xml else None,
                                    comp_bytes=up_comp.getvalue() if up_comp else None,
                                    comp_filename=up_comp.name if up_comp else None,
                                )
                            st.success(f"Par fiscal PDF + XML da NF {num_nf} salvo no cofre com sucesso!")
                            st.rerun()
                        except BusinessRuleError as exc:
                            st.error(str(exc))

    with tab_logs:
        if logs_os:
            df_l = pd.DataFrame(
                [
                    {
                        "Data/Hora": lg.data_hora.strftime("%d/%m/%Y %H:%M:%S"),
                        "Usuário": lg.usuario_email,
                        "Perfil": lg.perfil_usuario,
                        "Tabela": lg.tabela_afetada,
                        "Chave": lg.chave_registro,
                        "Operação": lg.operacao,
                        "Resumo": lg.resumo_alteracao,
                    }
                    for lg in logs_os
                ]
            )
            st.dataframe(df_l, use_container_width=True, hide_index=True)
        else:
            st.info("Sem registros de auditoria específicos para esta OS.")


# =============================================================================
# TELA 5: EXPORTAÇÃO DE RELATÓRIOS (.XLSX) — 6 COLUNAS CANÔNICAS
# =============================================================================
def tela_exportacao_xlsx(usuario: UsuarioSistema) -> None:
    st.markdown(
        '<div class="slc-header"><h3>📥 Exportação de Relatórios (.xlsx)</h3>'
        '<span>Geração padronizada com exatamente as 6 colunas canônicas e trilha de auditoria LGPD</span></div>',
        unsafe_allow_html=True,
    )

    hoje = date.today()
    c1, c2 = st.columns(2)
    dt_ini = c1.date_input("Abertura — De:", value=hoje - timedelta(days=90), format="DD/MM/YYYY")
    dt_fim = c2.date_input("Abertura — Até:", value=hoje + timedelta(days=1), format="DD/MM/YYYY")

    c3, c4 = st.columns(2)
    ufs_sel = c3.multiselect("Filtrar por UF (vazio = todas):", options=list(UFS_BRASIL))
    status_sel = c4.multiselect("Filtrar por Status (vazio = todos):", options=list(STATUS_OS_VALIDOS))

    if st.button("⚙️ Gerar Relatório Excel (.xlsx)", type="primary"):
        with SessionLocal() as session:
            xlsx_bytes, total_linhas = exportar_relatorio_xlsx(
                session=session,
                ator=usuario,
                data_inicio=dt_ini,
                data_fim=dt_fim,
                ufs=ufs_sel or None,
                status_list=status_sel or None,
            )
        st.session_state["ultimo_xlsx_bytes"] = xlsx_bytes
        st.session_state["ultimo_xlsx_count"] = total_linhas
        st.success(f"Relatório gerado com **{total_linhas}** OS(s) e registrado em `logs_auditoria` (`EXPORT_REPORT`).")

    if st.session_state.get("ultimo_xlsx_bytes"):
        nome_arq = f"Relatorio_OS_SLC_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"
        st.download_button(
            label=f"⬇️ Baixar {nome_arq} ({st.session_state.get('ultimo_xlsx_count', 0)} registros)",
            data=st.session_state["ultimo_xlsx_bytes"],
            file_name=nome_arq,
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            use_container_width=True,
        )


# =============================================================================
# TELA 6: ADMINISTRAÇÃO & BOTS (APENAS GESTOR GERAL)
# =============================================================================
def tela_administracao_bots(usuario: UsuarioSistema) -> None:
    if not pode_administrar_sistema(usuario.perfil_acesso):
        st.error("Acesso restrito: apenas o perfil 'Gestor Geral' pode acessar Administração & Bots.")
        return

    st.markdown(
        '<div class="slc-header"><h3>⚙️ Administração, LGPD & Bots em Background</h3>'
        '<span>CRUD de Usuários e Instituições, Parâmetros de Notificação, Logs LGPD e Gatilhos Manuais de Bots</span></div>',
        unsafe_allow_html=True,
    )

    tab_u, tab_i, tab_p, tab_b, tab_lgpd = st.tabs(
        ["👥 Usuários", "🏢 Instituições Padrão", "📧 Parâmetros de Notificação", "🤖 Bots & Sandbox Logs", "🛡️ Logs LGPD"]
    )

    with tab_u:
        with SessionLocal() as session:
            usuarios = listar_usuarios(session)
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "E-mail Login": u.email_login,
                        "Nome": u.nome_completo,
                        "Perfil": u.perfil_acesso,
                        "Telefone": u.telefone or "—",
                        "Calendar ID": u.google_calendar_id or "—",
                        "Ativo": "✅" if u.ativo else "❌",
                    }
                    for u in usuarios
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
        with st.form("form_crud_usuario", clear_on_submit=True):
            st.markdown("**Criar ou Atualizar Usuário**")
            uc1, uc2, uc3 = st.columns(3)
            u_email = uc1.text_input("E-mail Login*")
            u_nome = uc2.text_input("Nome Completo*")
            u_perfil = uc3.selectbox("Perfil de Acesso*", options=list(PERFIS_ACESSO))
            uc4, uc5, uc6 = st.columns(3)
            u_tel = uc4.text_input("Telefone (obrigatório p/ Consultor)")
            u_cal = uc5.text_input("Google Calendar ID (opcional)")
            u_senha = uc6.text_input("Senha (vazio mantém atual ou 'slc123')", type="password")
            u_ativo = st.checkbox("Usuário Ativo", value=True)
            if st.form_submit_button("Salvar Usuário", type="primary"):
                try:
                    with SessionLocal() as session:
                        salvar_usuario(session, usuario, u_email, u_nome, u_perfil, u_tel, u_cal, u_ativo, u_senha or None)
                    st.success(f"Usuário `{u_email}` salvo com sucesso.")
                    st.rerun()
                except BusinessRuleError as exc:
                    st.error(str(exc))

    with tab_i:
        with SessionLocal() as session:
            instituicoes = listar_instituicoes(session)
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "ID": i.id_instituicao,
                        "Instituição Padrão": i.nome_instituicao_padrao,
                        "UF Sede": i.uf_sede,
                        "Ativa": "✅" if i.ativo else "❌",
                    }
                    for i in instituicoes
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )
        with st.form("form_crud_inst", clear_on_submit=True):
            st.markdown("**Cadastrar Nova Instituição Padrão**")
            ic1, ic2 = st.columns([3, 1])
            i_nome = ic1.text_input("Nome da Instituição Padrão*")
            i_uf = ic2.selectbox("UF Sede*", options=list(UFS_BRASIL), index=UFS_BRASIL.index("SP"))
            if st.form_submit_button("Salvar Instituição", type="primary"):
                try:
                    with SessionLocal() as session:
                        salvar_instituicao(session, usuario, i_nome, i_uf, ativo=True)
                    st.success("Instituição padrão salva com sucesso.")
                    st.rerun()
                except BusinessRuleError as exc:
                    st.error(str(exc))

    with tab_p:
        with SessionLocal() as session:
            param = obter_parametro_notificacao(session)
        with st.form("form_param_notif"):
            emails_csv = st.text_area(
                "E-mails Adicionais (separados por vírgula — recebem alertas e bloqueios de 5 dias):",
                value=param.emails_adicionais_csv or "",
            )
            antecedencia = st.number_input("Antecedência de Expiração (dias):", min_value=1, max_value=90, value=param.antecedencia_dias)
            if st.form_submit_button("Atualizar Parâmetros", type="primary"):
                try:
                    with SessionLocal() as session:
                        atualizar_parametros_notificacao(session, usuario, emails_csv, int(antecedencia))
                    st.success("Parâmetros de notificação atualizados.")
                    st.rerun()
                except BusinessRuleError as exc:
                    st.error(str(exc))

    with tab_b:
        st.markdown("**Jobs Ativos no APScheduler (Local) / GitHub Actions (`run_bots.py` na Nuvem)**")
        jobs = obter_status_scheduler()
        if jobs:
            st.dataframe(pd.DataFrame(jobs), use_container_width=True, hide_index=True)

        st.markdown("**Gatilhos Manuais para Teste Imediato dos Bots**")
        b1, b2 = st.columns(2)
        if b1.button("🚨 Executar Bot de Expiração (<= 5 dias) Agora", type="primary", use_container_width=True):
            res_5d = executar_varredura_expiracao_5_dias()
            st.success(f"Varredura concluída ({res_5d['executado_em']}): {res_5d['alertas_disparados']} alerta(s) disparado(s) — OSs: {res_5d['chaves_notificadas']}")
        if b2.button("⏰ Executar Bot de Lembretes (24h e 2h) Agora", type="primary", use_container_width=True):
            res_lemb = executar_varredura_lembretes_etapas()
            st.success(
                f"Varredura concluída ({res_lemb['executado_em']}): "
                f"24h = {res_lemb['enviados_24h']} ({res_lemb['etapas_24h']}) | "
                f"2h = {res_lemb['enviados_2h']} ({res_lemb['etapas_2h']})"
            )

        st.markdown("**Histórico Persistente de Notificações e Sincronizações (Sandbox/Mock & API)**")
        logs_sandbox = SandboxNotificationStore.listar(limite=50)
        if logs_sandbox:
            st.dataframe(
                pd.DataFrame(
                    [
                        {
                            "Timestamp": x["timestamp"],
                            "Canal": x["canal"],
                            "Ação": x["acao"],
                            "Destinatários": ", ".join(x["destinatarios"]),
                            "Assunto": x["assunto"],
                        }
                        for x in logs_sandbox
                    ]
                ),
                use_container_width=True,
                hide_index=True,
            )
        else:
            st.info("Nenhuma notificação registrada ainda. Dispare um Bot acima ou crie/reagende uma etapa.")

    with tab_lgpd:
        op_filtro = st.multiselect("Filtrar por Operação:", options=list(OPERACOES_AUDITORIA))
        with SessionLocal() as session:
            logs_all = listar_logs_auditoria(session, limite=300)
        if op_filtro:
            logs_all = [l for l in logs_all if l.operacao in op_filtro]
        st.dataframe(
            pd.DataFrame(
                [
                    {
                        "ID": l.id_log,
                        "Data/Hora": l.data_hora.strftime("%d/%m/%Y %H:%M:%S"),
                        "Usuário": l.usuario_email,
                        "Perfil": l.perfil_usuario,
                        "Tabela": l.tabela_afetada,
                        "Chave": l.chave_registro,
                        "Operação": l.operacao,
                        "Resumo": l.resumo_alteracao,
                    }
                    for l in logs_all
                ]
            ),
            use_container_width=True,
            hide_index=True,
        )


# =============================================================================
# NAVEGAÇÃO PRINCIPAL (MENU LATERAL)
# =============================================================================
def main() -> None:
    usuario = obter_usuario_logado()

    with st.sidebar:
        st.markdown("### 🏢 SLC Serviços — Gestão de OS")
        icone_db = "💻" if IS_SQLITE else "☁️"
        st.caption(f"Banco ativo: {icone_db} **{DB_BACKEND_LABEL}**")

        if usuario:
            st.success(f"**{usuario.nome_completo}**\n\nPerfil: `{usuario.perfil_acesso}`")
        else:
            st.warning("Nenhum usuário autenticado.")

        opcoes = ["Login & Quick-Switch Demo"]
        icones = ["person-badge"]
        if usuario:
            opcoes.extend(
                [
                    "Dashboard Gerencial",
                    "Relatório Diário de Pendências",
                    "Ordens de Serviço",
                    "Exportação de Relatórios (.xlsx)",
                ]
            )
            icones.extend(["bar-chart-line", "bell", "clipboard-check", "file-earmark-excel"])
            if pode_administrar_sistema(usuario.perfil_acesso):
                opcoes.append("Administração & Bots")
                icones.append("gear")

        escolha = option_menu(
            menu_title="Menu Principal",
            options=opcoes,
            icons=icones,
            menu_icon="cast",
            default_index=1 if usuario and len(opcoes) > 1 else 0,
        )

    if escolha == "Login & Quick-Switch Demo" or usuario is None:
        tela_login_quick_switch(usuario)
    elif escolha == "Dashboard Gerencial":
        tela_dashboard_gerencial(usuario)
    elif escolha == "Relatório Diário de Pendências":
        tela_pendencias_diarias(usuario)
    elif escolha == "Ordens de Serviço":
        tela_ordens_servico(usuario)
    elif escolha == "Exportação de Relatórios (.xlsx)":
        tela_exportacao_xlsx(usuario)
    elif escolha == "Administração & Bots":
        tela_administracao_bots(usuario)


if __name__ == "__main__":
    main()
