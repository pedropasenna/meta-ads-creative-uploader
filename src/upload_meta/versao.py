"""Versão do código e o pacote que a VPS entrega ao PC (atualização automática, ver atualizacao.py).

A versão é a impressão digital do próprio código: `src/upload_meta` + `pyproject.toml` + `uv.lock`.
A VPS calcula a dela, o PC a dele; diferente = o PC baixa o pacote da VPS e troca. Não existe número
para lembrar de subir: fez deploy na VPS, o PC converge para o mesmo código (e volta junto num rollback).

Fim de linha não conta (CRLF de um clone no Windows e LF da VPS dão a mesma versão).

Duas impressões (19/11/2026): `versao` (o pacote inteiro, o que vai no zip) e `versao_pc` (só o que o PC
roda: DO_PC + painel_web + pyproject/uv.lock). O PC compara a `versao_pc`: deploy que só mexe na VPS
(coordenador, anúncios, compliance...) não faz o PC parar de subir para se atualizar. Arquivo novo que o
PC passe a importar tem de entrar em DO_PC (o teste test_do_pc_cobre_o_que_o_servico_importa confere).
"""

from __future__ import annotations

import hashlib
import io
import os
import zipfile
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path, PurePosixPath

PACOTE = "src/upload_meta"
NA_RAIZ = ("pyproject.toml", "uv.lock")
_TEXTO = frozenset({".py", ".toml", ".lock", ".html", ".js", ".css", ".json", ".md", ".txt", ".svg"})
_FORA = frozenset({"__pycache__"})
MAX_PACOTE = 50 * 1024 * 1024
DESCONHECIDA = "desconhecida"
# Módulos que o serviço do PC importa (upload_meta.local e o que ele puxa) e a tela do painel.
DO_PC = frozenset({"__init__.py", "andamento.py", "atualizacao.py", "config.py", "drive.py", "local.py", "meta.py",
                   "preferencias.py", "rede.py", "versao.py"})
PASTAS_DO_PC = frozenset({"painel_web"})


class PacoteInvalido(Exception):
    pass


@dataclass(frozen=True)
class Pacote:
    versao: str
    dados: bytes
    sha256: str
    versao_pc: str = ""


def _e_raiz(p: Path) -> bool:
    return (p / PACOTE / "__init__.py").is_file() and all((p / n).is_file() for n in NA_RAIZ)


def raiz_do_codigo(env: dict | None = None) -> Path | None:
    """A pasta que tem `src/upload_meta`, `pyproject.toml` e `uv.lock`: `UPLOAD_RAIZ`, a do próprio
    código (PC e desenvolvimento) ou a pasta atual (VPS: /app, com o pacote instalado em site-packages)."""
    env = os.environ if env is None else env
    candidatos = [Path(env["UPLOAD_RAIZ"])] if env.get("UPLOAD_RAIZ") else []
    candidatos += [Path(__file__).resolve().parents[2], Path.cwd()]
    for c in candidatos:
        if _e_raiz(c):
            return c
    return None


def arquivos(raiz: Path) -> list[tuple[str, Path]]:
    """(nome relativo com barras, caminho), em ordem. Fora: __pycache__ e bytecode."""
    raiz = Path(raiz)
    saida = [(n, raiz / n) for n in NA_RAIZ]
    for p in (raiz / PACOTE).rglob("*"):
        if not p.is_file() or p.suffix in (".pyc", ".pyo") or _FORA & set(p.relative_to(raiz).parts):
            continue
        saida.append((p.relative_to(raiz).as_posix(), p))
    return sorted(saida)


def _conteudo(p: Path) -> bytes:
    dados = p.read_bytes()
    return dados.replace(b"\r\n", b"\n") if p.suffix.lower() in _TEXTO else dados


def _e_do_pc(nome: str) -> bool:
    """`nome` como em `arquivos` (src/upload_meta/x.py, pyproject.toml...)."""
    if nome in NA_RAIZ:
        return True
    partes = PurePosixPath(nome).parts[2:]  # sem src/upload_meta
    return (len(partes) == 1 and partes[0] in DO_PC) or (len(partes) > 1 and partes[0] in PASTAS_DO_PC)


def impressao(raiz: Path, *, so_do_pc: bool = False) -> str:
    h = hashlib.sha256()
    for nome, p in arquivos(raiz):
        if so_do_pc and not _e_do_pc(nome):
            continue
        dados = _conteudo(p)
        h.update(nome.encode() + b"\0" + str(len(dados)).encode() + b"\0" + dados)
    return h.hexdigest()[:12]


def impressao_do_pc(raiz: Path) -> str:
    return impressao(raiz, so_do_pc=True)


def montar_pacote(raiz: Path) -> Pacote:
    saida = io.BytesIO()
    with zipfile.ZipFile(saida, "w", zipfile.ZIP_DEFLATED) as z:
        for nome, p in arquivos(raiz):
            z.writestr(nome, p.read_bytes())
    dados = saida.getvalue()
    return Pacote(impressao(raiz), dados, hashlib.sha256(dados).hexdigest(), impressao_do_pc(raiz))


def extrair(dados: bytes, destino: Path) -> None:
    """Abre o pacote em `destino`. Só entra o que é do pacote: nome fora de `src/upload_meta/` (ou dos
    dois arquivos da raiz), caminho absoluto ou com `..` recusa o pacote inteiro."""
    destino = Path(destino)
    try:
        z = zipfile.ZipFile(io.BytesIO(dados))
    except zipfile.BadZipFile as e:
        raise PacoteInvalido("o pacote não é um zip") from e
    with z:
        nomes = [i.filename for i in z.infolist() if not i.is_dir()]
        for nome in nomes:
            partes = PurePosixPath(nome).parts
            dentro = nome in NA_RAIZ or nome.startswith(PACOTE + "/")
            if not dentro or "\\" in nome or ":" in nome or ".." in partes or nome.startswith("/"):
                raise PacoteInvalido(f"o pacote tem um arquivo fora do lugar: {nome!r}")
        if sum(i.file_size for i in z.infolist()) > 4 * MAX_PACOTE:
            raise PacoteInvalido("o pacote é grande demais")
        for nome in nomes:
            alvo = destino.joinpath(*PurePosixPath(nome).parts)
            alvo.parent.mkdir(parents=True, exist_ok=True)
            alvo.write_bytes(z.read(nome))
    if not _e_raiz(destino):
        raise PacoteInvalido("o pacote veio incompleto")


@lru_cache(maxsize=1)
def versao_atual() -> str:
    raiz = raiz_do_codigo()
    try:
        return impressao(raiz) if raiz else DESCONHECIDA
    except OSError:
        return DESCONHECIDA


@lru_cache(maxsize=1)
def versao_do_pc_atual() -> str:
    raiz = raiz_do_codigo()
    try:
        return impressao_do_pc(raiz) if raiz else DESCONHECIDA
    except OSError:
        return DESCONHECIDA


@lru_cache(maxsize=1)
def pacote_local() -> Pacote | None:
    """O pacote do código que está rodando (a VPS serve o dela). None se a raiz não estiver completa."""
    raiz = raiz_do_codigo()
    try:
        return montar_pacote(raiz) if raiz else None
    except OSError:
        return None
