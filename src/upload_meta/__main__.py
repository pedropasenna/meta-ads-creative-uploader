"""Roda um pedido na mão, com o texto da mensagem, e imprime a resposta que iria para o grupo.

    uv run python -m upload_meta "/criativos USD 01 https://drive.google.com/drive/folders/…"
    uv run python -m upload_meta "/criativos erros"

Enquanto o webhook do clickup não grava os pedidos, é por aqui que se usa.
"""

from __future__ import annotations

import argparse
import logging
import sys

import httpx

from .config import Config, ConfigInvalida
from .processador import Processador


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="upload_meta", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("mensagem", help="texto da mensagem, como seria mandado no grupo")
    p.add_argument("--mensagem-id", help="id da mensagem no WhatsApp, para rastrear o erro")
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # O httpx loga a URL inteira, e a da Meta leva o access_token (no paging.next também).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = Config.do_ambiente()
    except ConfigInvalida as e:
        print(f"configuração: {e}", file=sys.stderr)
        return 2
    with httpx.Client() as http:
        proc = Processador.montar(cfg, http)
        try:
            resposta = proc.responder(args.mensagem, mensagem_id=args.mensagem_id)
        finally:
            proc.banco.fechar()
    if resposta is None:
        print("a mensagem não tem link do Drive nem /criativos", file=sys.stderr)
        return 1
    print(resposta)
    return 0


if __name__ == "__main__":
    sys.exit(main())
