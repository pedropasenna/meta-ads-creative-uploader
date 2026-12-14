"""Atualização automática do PC pela VPS.

O PC pergunta a versão à VPS a cada 5 min (`GET /v1/versao`, ver versao.py). Diferente da dele:

  1. baixa o pacote (`GET /v1/pacote`), confere o sha256 e que o conteúdo dá a versão anunciada;
  2. abre numa pasta à parte e testa: compila tudo e importa o serviço num processo separado;
  3. drena: o serviço para de pegar arquivo novo e termina os que estão no meio (teto: 30 min). Só os
     que estão baixando/enviando: vídeo que a Meta ainda processa não segura a troca (19/11/2026), ele
     volta da VPS só para conferir quando o serviço religa (Fila.soltar);
  4. troca `src/upload_meta` (a versão de agora fica guardada em `atualizacao/anterior`) e sai;
     o NSSM religa o serviço em 10 s, pelo lançador (deploy/windows/lancador.py).

Qual versão compara: a `versao_pc` da VPS (só o código que o PC roda, versao.py), quando ela manda. Deploy
que só mexe no código da VPS não faz o PC drenar. VPS antiga (sem `versao_pc`): a versão do pacote inteiro.

Se a versão nova não ficar no ar (não importa, cai ao iniciar), quem desfaz é o lançador, que fica
FORA do código trocado: na 3ª partida sem confirmação ele devolve a versão anterior e anota a que
falhou, e essa não é tentada de novo (só outra versão). A confirmação é este módulo que dá, com o
serviço 2 min no ar. O que está combinado com o lançador é o `atualizacao/estado.json`.

Só liga quando o serviço roda pelo lançador (`UPLOAD_LANCADOR=1`): rodando à mão, num clone do
repositório, nada troca o código de ninguém. `UPLOAD_ATUALIZAR=0` no local.env desliga.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Callable

import httpx

from .versao import DESCONHECIDA, MAX_PACOTE, NA_RAIZ, PACOTE, PacoteInvalido, extrair, impressao, impressao_do_pc

log = logging.getLogger(__name__)

PASTA = "atualizacao"
CONFERIR_S = 5 * 60
CONFIRMAR_S = 2 * 60
DRENO_MAX_S = 30 * 60
PASSO_S = 15
TIMEOUT = httpx.Timeout(30.0, read=120.0)
IMPORTAR = "import upload_meta.local, upload_meta.atualizacao, upload_meta.andamento"


class ErroDeAtualizacao(Exception):
    pass


def ler_estado(raiz: Path) -> dict:
    try:
        estado = json.loads((Path(raiz) / PASTA / "estado.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return estado if isinstance(estado, dict) else {}


def gravar_estado(raiz: Path, estado: dict) -> None:
    pasta = Path(raiz) / PASTA
    pasta.mkdir(parents=True, exist_ok=True)
    temporario = pasta / "estado.tmp"
    temporario.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(temporario, pasta / "estado.json")


def _texto(p: Path) -> bytes:
    return p.read_bytes().replace(b"\r\n", b"\n")


class Atualizador:
    def __init__(self, http: httpx.Client, vps_url: str, token: str, raiz: Path, versao: str, *,
                 segurados: Callable[[], list], drenar: Callable[[bool], None], sair: Callable[[], None],
                 relogio: Callable[[], float] = time.time, esperar: Callable[[float], bool] | None = None,
                 python: str = sys.executable, importar: bool = True, conferir_s: float = CONFERIR_S,
                 confirmar_s: float = CONFIRMAR_S, dreno_max_s: float = DRENO_MAX_S, versao_pc: str | None = None):
        self._http = http
        self._url = vps_url.rstrip("/")
        self._cab = {"Authorization": f"Bearer {token}"}
        self.raiz = Path(raiz)
        self.pasta = self.raiz / PASTA
        self.versao = versao
        self.versao_pc = versao_pc  # None: compara só o pacote inteiro (como antes)
        self._segurados, self._drenar, self._sair = segurados, drenar, sair
        self._agora = relogio
        # espera `s` segundos e diz se o serviço está parando (o `parar.wait` do serviço)
        self._esperar = esperar or (lambda s: time.sleep(s) or False)
        self._python, self._importar = python, importar
        self.conferir_s, self.confirmar_s, self.dreno_max_s = conferir_s, confirmar_s, dreno_max_s
        self.no_ar_desde = relogio()
        self._proxima = 0.0
        self._estado = ler_estado(self.raiz)
        self.situacao, self.alvo, self.detalhe = "iniciando", None, None
        self.conferido_em: float | None = None

    # --- para o painel -------------------------------------------------------------------

    def resumo(self) -> dict:
        desfeita = self._estado.get("alvo") if self._estado.get("situacao") == "revertida" else None
        return {"versao": self.versao_pc or self.versao, "automatica": True, "situacao": self.situacao, "alvo": self.alvo,
                "detalhe": self.detalhe, "conferido_em": self.conferido_em, "desfeita": desfeita,
                "desfeita_motivo": self._estado.get("motivo") if desfeita else None}

    def _marcar(self, situacao: str, alvo: str | None = None, detalhe: str | None = None) -> None:
        if (situacao, alvo, detalhe) != (self.situacao, self.alvo, self.detalhe):
            log.log(logging.WARNING if situacao in ("erro", "bloqueada") else logging.INFO,
                    "atualização: %s%s%s", situacao, f" (versão {alvo})" if alvo else "",
                    f": {detalhe}" if detalhe else "")
        self.situacao, self.alvo, self.detalhe = situacao, alvo, detalhe

    # --- o laço --------------------------------------------------------------------------

    def rodar(self, parar) -> None:
        self._esperar = parar.wait
        while not parar.wait(PASSO_S):
            try:
                self.passo()
            except Exception:  # noqa: BLE001 - a atualização nunca derruba o serviço
                log.exception("atualização: falha inesperada")

    def passo(self) -> None:
        self._confirmar()
        if self._agora() < self._proxima:
            return
        self._proxima = self._agora() + self.conferir_s
        try:
            self.conferir()
        except (ErroDeAtualizacao, PacoteInvalido) as e:
            self._marcar("erro", self.alvo, str(e))
        except httpx.TransportError as e:
            self._marcar("sem_conexao", self.alvo, f"sem conexão com a VPS: {e}")
        except OSError as e:
            self._marcar("erro", self.alvo, f"{type(e).__name__}: {e}")

    def _confirmar(self) -> None:
        """A versão recém-trocada ficou 2 min no ar: vale. Sem isso, o lançador a desfaz na 3ª partida."""
        if self._estado.get("situacao") != "aplicada" or self._agora() - self.no_ar_desde < self.confirmar_s:
            return
        self._estado = {**self._estado, "situacao": "confirmada", "confirmada_em": self._agora()}
        gravar_estado(self.raiz, self._estado)
        log.info("atualização: versão %s confirmada (era %s)", self.versao, self._estado.get("anterior"))

    # --- uma conferência -----------------------------------------------------------------

    def conferir(self) -> None:
        if self.versao == DESCONHECIDA:
            return self._marcar("erro", None, "não sei a minha própria versão (instalação incompleta)")
        r = self._http.get(f"{self._url}/v1/versao", headers=self._cab, timeout=TIMEOUT)
        if r.status_code == 404:
            return self._marcar("sem_pacote", None, "a VPS ainda não oferece atualização")
        if r.status_code != 200:
            raise ErroDeAtualizacao(f"/v1/versao: a VPS respondeu {r.status_code}")
        info = r.json()
        do_pacote, sha = str(info.get("versao") or ""), str(info.get("sha256") or "")
        do_pc = str(info.get("versao_pc") or "") if self.versao_pc and self.versao_pc != DESCONHECIDA else ""
        alvo, minha = (do_pc, self.versao_pc) if do_pc else (do_pacote, self.versao)
        self.conferido_em = self._agora()
        if not alvo or alvo == minha:
            return self._marcar("em_dia")
        if alvo in (self._estado.get("falharam") or []):
            return self._marcar("bloqueada", alvo, "esta versão não ficou no ar e foi desfeita; esperando outra")
        if self._estado.get("alvo") == alvo and self._estado.get("situacao") in ("aplicada", "confirmada"):
            # Sem isto, uma instalação que não converge ficaria drenando e reiniciando a cada 5 min.
            return self._marcar("erro", alvo, "já troquei para esta versão e o código continua diferente;"
                                              " rode o instalar.ps1")

        self._marcar("baixando", alvo)
        r = self._http.get(f"{self._url}/v1/pacote", headers=self._cab, timeout=TIMEOUT)
        if r.status_code != 200:
            raise ErroDeAtualizacao(f"/v1/pacote: a VPS respondeu {r.status_code}")
        dados = r.content
        if len(dados) > MAX_PACOTE:
            raise ErroDeAtualizacao("o pacote é grande demais")
        if hashlib.sha256(dados).hexdigest() != sha:
            raise ErroDeAtualizacao("o pacote chegou corrompido (sha256 não bate)")
        novo = self.pasta / "novo"
        shutil.rmtree(novo, ignore_errors=True)
        extrair(dados, novo)
        if impressao(novo) != do_pacote or (do_pc and impressao_do_pc(novo) != do_pc):
            raise ErroDeAtualizacao("o conteúdo do pacote não é a versão anunciada")
        dependencias = any(_texto(novo / n) != _texto(self.raiz / n) for n in NA_RAIZ)
        self._testar(novo, dependencias)

        self._marcar("drenando", alvo, "esperando os arquivos em andamento terminarem")
        self._drenar(True)
        try:
            prazo = self._agora() + self.dreno_max_s
            while self._segurados():
                if self._agora() >= prazo:
                    log.warning("atualização: %d arquivo(s) ainda no meio depois de %d min; voltam para a fila",
                                len(self._segurados()), self.dreno_max_s // 60)
                    break
                if self._esperar(5):  # o serviço está parando por outro motivo: fica para a próxima partida
                    self._drenar(False)
                    return
            self._trocar(novo, alvo, dependencias)
        except BaseException:
            self._drenar(False)
            raise
        self._marcar("reiniciando", alvo)
        self._sair()

    def _testar(self, novo: Path, dependencias: bool) -> None:
        for p in sorted((novo / "src").rglob("*.py")):
            try:
                compile(p.read_bytes(), str(p), "exec")
            except (SyntaxError, ValueError) as e:
                raise ErroDeAtualizacao(f"a versão nova não compila ({p.name}: {e})") from e
        if not self._importar or dependencias:  # com dependência nova, só importa depois do `uv sync` do lançador
            return
        ambiente = {**os.environ, "PYTHONPATH": str(novo / "src"), "PYTHONDONTWRITEBYTECODE": "1"}
        try:
            r = subprocess.run([self._python, "-c", IMPORTAR], cwd=novo, env=ambiente, capture_output=True,
                               text=True, errors="replace", timeout=120,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except (OSError, subprocess.TimeoutExpired) as e:
            raise ErroDeAtualizacao(f"não deu para testar a versão nova: {e}") from e
        if r.returncode != 0:
            fim = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or ["sem mensagem"]
            raise ErroDeAtualizacao(f"a versão nova não importa: {fim[0][:300]}")

    def _trocar(self, novo: Path, alvo: str, dependencias: bool) -> None:
        """Guarda a versão de agora em `anterior/` e põe a nova no lugar. Falhou no meio: desfaz."""
        atual = self.raiz / PACOTE
        anterior = self.pasta / "anterior"
        guardado = anterior / PACOTE
        shutil.rmtree(anterior, ignore_errors=True)
        guardado.parent.mkdir(parents=True)
        for n in NA_RAIZ:
            shutil.copy2(self.raiz / n, anterior / n)
        antes = dict(self._estado)
        base = {"alvo": alvo, "anterior": self.versao_pc or self.versao, "inicios": 0, "dependencias": dependencias,
                "sincronizado": False, "em": self._agora(), "falharam": list(antes.get("falharam") or [])}
        gravar_estado(self.raiz, {**base, "situacao": "aplicando"})
        try:
            self._mover(atual, guardado)
            self._mover(novo / PACOTE, atual)
            for n in NA_RAIZ:
                shutil.copy2(novo / n, self.raiz / n)
        except OSError as e:
            if guardado.exists():
                shutil.rmtree(atual, ignore_errors=True)
                self._mover(guardado, atual)
            for n in NA_RAIZ:
                shutil.copy2(anterior / n, self.raiz / n)
            gravar_estado(self.raiz, antes)
            raise ErroDeAtualizacao(f"não deu para trocar o código ({type(e).__name__}: {e})") from e
        self._estado = {**base, "situacao": "aplicada"}
        gravar_estado(self.raiz, self._estado)
        shutil.rmtree(novo, ignore_errors=True)

    def _mover(self, de: Path, para: Path) -> None:
        for tentativa in range(4):  # antivírus segurando um arquivo por um instante
            try:
                os.replace(de, para)
                return
            except PermissionError:
                if tentativa == 3:
                    raise
                time.sleep(1.5)
