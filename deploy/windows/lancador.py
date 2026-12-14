"""Lançador do serviço do PC: é este arquivo que o NSSM chama (C:\\upload-meta\\lancador.py).

    .venv\\Scripts\\python.exe lancador.py --env C:\\upload-meta\\local.env

Liga o `upload_meta.local` e é a rede de segurança da atualização automática (src/upload_meta/
atualizacao.py). A atualização troca `src\\upload_meta`; este arquivo fica FORA dali e nunca é
trocado por ela, então consegue desfazer uma versão que não liga. Por isso: só a biblioteca padrão,
nada importado do `upload_meta`, e mudar aqui exige rodar o instalar.ps1 no PC.

A cada partida lê `atualizacao\\estado.json`:

  * `aplicando`  a troca foi cortada no meio (PC desligou): põe de volta a versão guardada;
  * `aplicada`   versão nova ainda sem confirmação (o serviço confirma com 2 min no ar):
                 - mudou dependência (pyproject/uv.lock): roda o `uv sync` antes de ligar;
                 - 3ª partida sem confirmar, ou o serviço cai com erro ao ligar: devolve a versão
                   anterior e anota a que falhou (a atualização não tenta essa de novo);
  * o resto      só liga.

O que aconteceu fica em `atualizacao\\lancador.log`.
"""

from __future__ import annotations

import json
import os
import runpy
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

PACOTE = Path("src", "upload_meta")
NA_RAIZ = ("pyproject.toml", "uv.lock")
MAX_INICIOS = 2  # partidas sem confirmação que a versão nova tem; na seguinte, volta a anterior
MAX_LOG = 512 * 1024
MODULO = "upload_meta.local"


class Lancador:
    def __init__(self, raiz: Path, *, sincronizar=None, relogio=time.time):
        self.raiz = Path(raiz)
        self.pasta = self.raiz / "atualizacao"
        self._sincronizar = sincronizar or self._uv_sync
        self._agora = relogio

    # --- estado e registro -------------------------------------------------------------

    def ler(self) -> dict:
        try:
            estado = json.loads((self.pasta / "estado.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return estado if isinstance(estado, dict) else {}

    def gravar(self, estado: dict) -> None:
        self.pasta.mkdir(parents=True, exist_ok=True)
        temporario = self.pasta / "estado.tmp"
        temporario.write_text(json.dumps(estado, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporario, self.pasta / "estado.json")

    def registrar(self, texto: str) -> None:
        linha = f"{time.strftime('%Y-%m-%d %H:%M:%S')} lançador: {texto}"
        print(linha, flush=True)
        try:
            self.pasta.mkdir(parents=True, exist_ok=True)
            arquivo = self.pasta / "lancador.log"
            if arquivo.exists() and arquivo.stat().st_size > MAX_LOG:
                os.replace(arquivo, self.pasta / "lancador.log.1")
            with open(arquivo, "a", encoding="utf-8") as f:
                f.write(linha + "\n")
        except OSError:
            pass

    # --- desfazer ------------------------------------------------------------------------

    @staticmethod
    def _mover(de: Path, para: Path) -> None:
        para.parent.mkdir(parents=True, exist_ok=True)
        for tentativa in range(4):  # antivírus segurando um arquivo por um instante
            try:
                os.replace(de, para)
                return
            except PermissionError:
                if tentativa == 3:
                    raise
                time.sleep(1.5)

    def _voltar_codigo(self) -> bool:
        """Põe `atualizacao/anterior` de volta no lugar. False se não há o que voltar."""
        anterior = self.pasta / "anterior"
        guardado = anterior / PACOTE
        atual = self.raiz / PACOTE
        if not (guardado / "__init__.py").is_file():
            return False
        quebrada = self.pasta / "quebrada"  # fica para olhar depois o que deu errado
        shutil.rmtree(quebrada, ignore_errors=True)
        if atual.exists():
            self._mover(atual, quebrada / PACOTE)
        self._mover(guardado, atual)
        for nome in NA_RAIZ:
            if (anterior / nome).is_file():
                shutil.copy2(anterior / nome, self.raiz / nome)
        return True

    def desfazer(self, estado: dict, motivo: str) -> dict:
        alvo = estado.get("alvo")
        try:
            voltou = self._voltar_codigo()
        except OSError as e:
            self.registrar(f"NÃO consegui devolver a versão anterior ({type(e).__name__}: {e}); rode o instalar.ps1")
            return estado
        if not voltou:
            self.registrar(f"versão {alvo} com problema ({motivo}) e sem versão anterior guardada; rode o instalar.ps1")
            novo = {**estado, "situacao": "sem_volta", "motivo": motivo, "em": self._agora()}
            self.gravar(novo)
            return novo
        falharam = [v for v in estado.get("falharam") or [] if v != alvo] + ([alvo] if alvo else [])
        novo = {"situacao": "revertida", "alvo": alvo, "anterior": estado.get("anterior"), "motivo": motivo,
                "falharam": falharam[-20:], "em": self._agora()}
        self.gravar(novo)
        self.registrar(f"versão {alvo} desfeita ({motivo}); de volta à {estado.get('anterior')}")
        if estado.get("dependencias") and estado.get("sincronizado"):
            if not self._sincronizar():  # as dependências da versão anterior
                self.registrar("uv sync da versão anterior falhou; se o serviço não ligar, rode o instalar.ps1")
        return novo

    # --- dependências ----------------------------------------------------------------------

    def _uv_sync(self) -> bool:
        uv = self.raiz / "bin" / "uv.exe"
        if not uv.is_file():
            self.registrar(f"não achei {uv}")
            return False
        ambiente = {**os.environ, "UV_PYTHON_INSTALL_DIR": str(self.raiz / "python"),
                    "UV_CACHE_DIR": str(self.raiz / ".uv-cache")}
        try:
            r = subprocess.run([str(uv), "sync", "--frozen", "--no-dev", "--python", "3.12",
                                "--python-preference", "only-managed"], cwd=self.raiz, env=ambiente,
                               capture_output=True, text=True, errors="replace", timeout=900)
        except (OSError, subprocess.TimeoutExpired) as e:
            self.registrar(f"uv sync: {type(e).__name__}: {e}")
            return False
        if r.returncode != 0:
            self.registrar("uv sync falhou: " + " | ".join((r.stderr or r.stdout or "").strip().splitlines()[-3:]))
        return r.returncode == 0

    # --- antes de ligar ------------------------------------------------------------------

    def preparar(self) -> dict:
        estado = self.ler()
        situacao = estado.get("situacao")
        if situacao == "aplicando":
            # A troca não terminou: a versão nova não tem culpa, então não entra em `falharam`.
            try:
                voltou = self._voltar_codigo()
            except OSError as e:
                self.registrar(f"troca interrompida e não consegui desfazer ({type(e).__name__}: {e})")
                return estado
            estado = {"situacao": "interrompida", "alvo": estado.get("alvo"), "anterior": estado.get("anterior"),
                      "falharam": list(estado.get("falharam") or []), "em": self._agora()}
            self.gravar(estado)
            self.registrar("a troca de versão foi interrompida no meio; " +
                           ("voltei a versão anterior" if voltou else "o código não chegou a ser mexido"))
        elif situacao == "aplicada":
            inicios = int(estado.get("inicios") or 0) + 1
            if inicios > MAX_INICIOS:
                return self.desfazer(estado, f"não ficou no ar em {MAX_INICIOS} partidas")
            estado = {**estado, "inicios": inicios}
            self.gravar(estado)
            self.registrar(f"ligando a versão nova {estado.get('alvo')} (partida {inicios} de {MAX_INICIOS})")
            if estado.get("dependencias") and not estado.get("sincronizado"):
                self.registrar("as dependências mudaram: uv sync")
                if not self._sincronizar():
                    return self.desfazer({**estado, "sincronizado": True}, "uv sync falhou")
                estado = {**estado, "sincronizado": True}
                self.gravar(estado)
        return estado

    def caiu_ao_ligar(self, motivo: str) -> bool:
        """O serviço saiu com erro. Se a versão nova ainda não foi confirmada, desfaz. True se desfez."""
        estado = self.ler()
        if estado.get("situacao") != "aplicada":
            return False
        return self.desfazer(estado, motivo).get("situacao") == "revertida"


def main() -> int:
    raiz = Path(__file__).resolve().parent
    lancador = Lancador(raiz)
    try:
        lancador.preparar()
    except Exception:  # noqa: BLE001 - o lançador nunca impede o serviço de ligar
        lancador.registrar("erro ao preparar: " + traceback.format_exc(limit=3))
    os.environ["UPLOAD_LANCADOR"] = "1"
    os.environ["UPLOAD_RAIZ"] = str(raiz)
    sys.path.insert(0, str(raiz / "src"))
    sys.argv = [MODULO, *sys.argv[1:]]
    try:
        runpy.run_module(MODULO, run_name="__main__", alter_sys=True)
    except SystemExit as e:
        codigo = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
        if codigo != 0 and lancador.caiu_ao_ligar(f"o serviço saiu com o código {codigo} ao ligar"):
            return 1
        return codigo
    except KeyboardInterrupt:  # parado na mão, no terminal: não é defeito da versão
        return 0
    except BaseException as e:  # noqa: BLE001
        traceback.print_exc()
        lancador.caiu_ao_ligar(f"o serviço caiu ao ligar: {type(e).__name__}: {str(e)[:200]}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
