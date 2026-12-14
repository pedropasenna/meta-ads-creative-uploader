"""Gera o refresh token com escopo `drive` (escrita) para o funil de reprovados (reprovados.py).

O cliente OAuth do upload é do tipo "Aplicativo da Web" e só tem cadastrado o redirecionamento do OAuth
Playground (clickup: docs/autorizar-drive.md, parte 4.5). Redirecionar para 127.0.0.1 dá
`Error 400: redirect_uri_mismatch` (23/11/2026). Por isso o fluxo usa o Playground como destino, em dois
passos, e o refresh token vai para um ARQUIVO (nunca para a tela):

 1. `--link`: mostra o link de autorização. Abra, escolha automation-drive@example.com, aceite.
    O Google volta para developers.google.com/oauthplayground com `?code=…` na barra de endereço (a página
    do Playground pode mostrar erro: não importa). Copie a URL inteira da barra.
 2. `--trocar "<a URL copiada>"`: troca o código (vale ~10 min, uma vez só) e grava o refresh token em
    `--saida`. Depois o conteúdo vai para GOOGLE_DRIVE_ESCRITA_REFRESH_TOKEN no
    /opt/upload-meta/upload.env da VPS, e o arquivo é apagado.

    GOOGLE_OAUTH_CLIENT_ID=… GOOGLE_OAUTH_CLIENT_SECRET=… uv run python deploy/autorizar_drive_escrita.py --link
    GOOGLE_OAUTH_CLIENT_ID=… GOOGLE_OAUTH_CLIENT_SECRET=… uv run python deploy/autorizar_drive_escrita.py \\
        --trocar "https://developers.google.com/oauthplayground/?code=…" --saida C:/fora/do/git/token.txt
"""

from __future__ import annotations

import argparse
import os
import sys
import urllib.parse
from pathlib import Path

import httpx

ESCOPO = "https://www.googleapis.com/auth/drive"
CONTA = "automation-drive@example.com"
REDIRECT = "https://developers.google.com/oauthplayground"


def link(cid: str, conta: str) -> str:
    # select_account: o navegador logado em outra conta mostra a escolha em vez de entrar direto nela.
    return "https://accounts.google.com/o/oauth2/v2/auth?" + urllib.parse.urlencode({
        "client_id": cid, "redirect_uri": REDIRECT, "response_type": "code", "scope": ESCOPO,
        "access_type": "offline", "prompt": "select_account consent", "login_hint": conta})


def codigo_de(colado: str) -> str:
    """Aceita a URL inteira da barra de endereço ou só o código."""
    colado = colado.strip()
    if "code=" in colado:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(colado).query)
        if "code" in q:
            return q["code"][0]
    return urllib.parse.unquote(colado)


def trocar(cid: str, segredo: str, colado: str, saida: Path, conta: str) -> int:
    r = httpx.post("https://oauth2.googleapis.com/token", data={
        "client_id": cid, "client_secret": segredo, "code": codigo_de(colado), "redirect_uri": REDIRECT,
        "grant_type": "authorization_code"}, timeout=30)
    if r.status_code >= 400:
        print(f"troca do código falhou ({r.status_code}): {r.text[:300]}", file=sys.stderr)
        return 1
    corpo = r.json()
    if ESCOPO not in (corpo.get("scope") or "").split():
        print(f"o token veio sem o escopo drive (veio: {corpo.get('scope')})", file=sys.stderr)
        return 1
    if not corpo.get("refresh_token"):
        print("o Google não devolveu refresh token (revogue o acesso do app na conta e tente de novo)", file=sys.stderr)
        return 1
    # Confere a conta sem mostrar o token.
    sobre = httpx.get("https://www.googleapis.com/drive/v3/about", params={"fields": "user(emailAddress)"},
                      headers={"Authorization": f"Bearer {corpo['access_token']}"}, timeout=30).json()
    email = ((sobre or {}).get("user") or {}).get("emailAddress")
    if email and email.lower() != conta.lower():
        print(f"ATENÇÃO: a conta autorizada foi {email}, não {conta}. Nada foi gravado.", file=sys.stderr)
        return 3
    saida.parent.mkdir(parents=True, exist_ok=True)
    saida.write_text(corpo["refresh_token"], encoding="utf-8")
    print(f"ok: token com escopo drive da conta {email} gravado em {saida}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    modo = ap.add_mutually_exclusive_group(required=True)
    modo.add_argument("--link", action="store_true", help="mostra o link de autorização")
    modo.add_argument("--trocar", metavar="URL_OU_CODIGO", help="a URL do Playground com ?code=… (ou só o código)")
    ap.add_argument("--saida", help="arquivo onde gravar o refresh token (fora do git); exigido com --trocar")
    ap.add_argument("--conta", default=CONTA)
    args = ap.parse_args()

    cid, segredo = os.environ.get("GOOGLE_OAUTH_CLIENT_ID", "").strip(), os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
    if not cid or not segredo:
        print("faltam GOOGLE_OAUTH_CLIENT_ID e GOOGLE_OAUTH_CLIENT_SECRET no ambiente", file=sys.stderr)
        return 2
    if args.link:
        print(link(cid, args.conta))
        return 0
    if not args.saida:
        print("--trocar exige --saida", file=sys.stderr)
        return 2
    return trocar(cid, segredo, args.trocar, Path(args.saida), args.conta)


if __name__ == "__main__":
    sys.exit(main())
