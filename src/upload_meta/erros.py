"""Consulta os erros gravados no SQLite. Na VPS:

    docker exec -it $(docker ps -qf name=upload_meta) python -m upload_meta.erros
    ... python -m upload_meta.erros --todos --limite 100

Só precisa de UPLOAD_DB (nenhuma credencial).
"""

from __future__ import annotations

import argparse
import os
import sys

from .banco import Banco


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="upload_meta.erros", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--todos", action="store_true", help="inclui os já resolvidos")
    p.add_argument("--limite", type=int, default=50)
    p.add_argument("--banco", default=os.environ.get("UPLOAD_DB") or "upload_meta.sqlite")
    args = p.parse_args(argv)
    if not os.path.exists(args.banco):
        print(f"banco não encontrado: {args.banco}", file=sys.stderr)
        return 2
    banco = Banco(args.banco)
    try:
        linhas = banco.erros(abertos=not args.todos, limite=args.limite)
    finally:
        banco.fechar()
    if not linhas:
        print("nenhum erro" + ("" if args.todos else " em aberto"))
        return 0
    for e in linhas:
        estado = f"resolvido {e['resolvido_em']}" if e["resolvido_em"] else "ABERTO"
        print(f"#{e['id']} {e['criado_em']} UTC · {estado} · {e['conta'] or '?'} · etapa {e['etapa']}")
        print(f"   arquivo: {e['arquivo_nome'] or '(pedido inteiro)'}")
        print(f"   link:    {e['arquivo_link'] or e['link_pasta']}")
        if e["arquivo_link"]:
            print(f"   pasta:   {e['link_pasta']}")
        print(f"   detalhe: {e['detalhe']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
