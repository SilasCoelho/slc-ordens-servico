"""
run_bots.py — Executor CLI dos Bots para GitHub Actions (Cron na Nuvem)
Garante execução pontual dos alertas de 5 dias, 24h e 2h mesmo se o Streamlit Cloud hibernar.

Uso:
  python run_bots.py --job all
  python run_bots.py --job expiracao
  python run_bots.py --job lembretes
"""

from __future__ import annotations

import argparse
import json

from database import DB_BACKEND_LABEL, init_and_seed_db
from scheduler_bots import executar_varredura_expiracao_5_dias, executar_varredura_lembretes_etapas


def main() -> None:
    parser = argparse.ArgumentParser(description="Executa os bots de alerta da SLC contra o banco configurado.")
    parser.add_argument("--job", choices=["all", "expiracao", "lembretes"], default="all")
    args = parser.parse_args()

    init_and_seed_db()
    resultado = {"backend": DB_BACKEND_LABEL}

    if args.job in ("all", "expiracao"):
        resultado["expiracao_5d"] = executar_varredura_expiracao_5_dias()
    if args.job in ("all", "lembretes"):
        resultado["lembretes_24h_2h"] = executar_varredura_lembretes_etapas()

    print(json.dumps(resultado, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
