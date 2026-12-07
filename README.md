# Sistema Centralizado de Gestão de Ordens de Serviço — SLC Serviços (Cloud-Ready)

Pronto para rodar **localmente (SQLite)** para testes e correção de bugs, e na **nuvem (Streamlit Community Cloud + Neon PostgreSQL + GitHub Actions)** automaticamente ao configurar o secret `DATABASE_URL`.

## O que mudou na versão Cloud-Ready
1. **Conexão Dual Automática (`database.py`):** Usa **Neon PostgreSQL** (`psycopg3` + `pool_pre_ping=True`) quando `DATABASE_URL` está definido em *Secrets* ou variável de ambiente, e usa **SQLite local** quando você testa no seu computador.
2. **Cofre Persistente (`StorageVaultService`):** Salva PDFs, XMLs e fotos na tabela `arquivos_cofre` no Neon (com botão de download direto na tela), evitando perda de arquivos no disco efêmero do Streamlit Cloud — e preparado para migração futura ao Google Drive sem alterar telas.
3. **Bots na Nuvem (`run_bots.py` + `.github/workflows/bots_cron.yml`):** Permite agendamento horário pelo GitHub Actions mesmo quando o app hibernar.
4. **Proteção de Segredos (`.gitignore`):** Impede que senhas, `.venv` ou bancos locais sejam enviados ao GitHub.
