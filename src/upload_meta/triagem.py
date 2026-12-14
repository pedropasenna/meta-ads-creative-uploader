"""Triagem obrigatória antes da subida (V1 da nova forma de testes, 30/11/2026).

Todo arquivo que vai subir é comparado com o histórico de reprovados: se algum criativo com o MESMO
CORPO (corpo.py: idioma + título, sem lead/pré-gancho/estilo/editor/data) já foi reprovado, o arquivo
não sobe. Ele vira pendência na aba "Upload Meta" (/agentes do clickup e /upload-meta da dash) com o
reprovado que bateu no motivo; escolher a conta lá é a liberação (o arquivo decidido não passa de novo
pela triagem).

Histórico (montado numa thread própria a cada TRIAGEM_INTERVALO_S, padrão 30 min; o upload só lê o
último índice pronto, nunca espera a Meta):
  - meta_disapproved_ads (Supabase da dash): todo anúncio DISAPPROVED visto desde 21/11/2026 nas contas
    espelhadas (USD 01, 02, 03), aberto ou não;
  - a Meta direto: anúncios hoje DISAPPROVED em todas as contas de META_CONTAS (cobre a USD 04 e o que o
    espelho perdeu);
  - a Central de Reprovados (reprovados_funil): os arquivos das pastas 1, 4 e _Originais.
Só reprovação de verdade (DISAPPROVED) conta; "com problemas" (WITH_ISSUES) não.

"disc": a versão com disclaimer existe justamente para subir de novo o que reprovou sem ele, então um
arquivo com "disc" só é barrado por um reprovado que TAMBÉM tinha "disc".

TRIAGEM_MODO: 'bloquear' (padrão), 'avisar' (sobe e só avisa) ou 'desligada'.
Índice nunca montado (Supabase e Meta fora): o arquivo sobe e a resposta diz que a triagem não rodou.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable
from zoneinfo import ZoneInfo

from .corpo import Corpo, chaves, corpo, pessoas_do_ambiente
from .meta import ErroDaMeta, LimiteDaMeta
from .reprovados import tem_disc

log = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")
MODOS = ("bloquear", "avisar", "desligada")
ESTAGIOS_REPROVADOS = frozenset({"falta_disc", "reprovado_disc", "original_com_disc"})
ATRASO_INICIAL_S = 5


@dataclass(frozen=True)
class Reprovado:
    nome: str
    conta: str | None
    quando: str | None     # ISO
    fonte: str             # 'meta' | 'central'
    corpo: Corpo

    @property
    def disc(self) -> bool:
        return tem_disc(self.nome)

    def descricao(self) -> str:
        partes = [self.nome]
        if self.conta:
            partes.append(self.conta)
        if self.quando:
            try:
                partes.append(datetime.fromisoformat(self.quando.replace("Z", "+00:00")).astimezone(BRT)
                              .strftime("%d/%m"))
            except ValueError:
                pass
        if self.fonte == "central":
            partes.append("Central de Reprovados")
        return ", ".join(partes)


@dataclass(frozen=True)
class Bloqueio:
    corpo: Corpo
    reprovado: Reprovado
    total: int             # quantos reprovados com esse corpo

    def motivo(self, conta: str | None = None) -> str:
        extra = f" (e mais {self.total - 1})" if self.total > 1 else ""
        liberar = f"escolha a conta ({conta} pela regra do idioma)" if conta else "escolha a conta"
        return (f"Triagem: o corpo '{self.corpo}' já foi reprovado: {self.reprovado.descricao()}{extra}. "
                f"Para liberar, {liberar}; para descartar, 'não subir'.")


class Indice:
    def __init__(self, reprovados: list[Reprovado], montado_em: datetime, fontes: dict[str, int]):
        self.montado_em, self.fontes = montado_em, fontes
        self.total = len(reprovados)
        self._por_chave: dict[str, list[Reprovado]] = {}
        for r in reprovados:
            for k in chaves(r.corpo):
                self._por_chave.setdefault(k, []).append(r)

    def procurar(self, c: Corpo, *, disc: bool) -> Bloqueio | None:
        vistos: dict[str, Reprovado] = {}
        for k in chaves(c):
            for r in self._por_chave.get(k, []):
                if disc and not r.disc:
                    continue
                vistos.setdefault(r.nome, r)
        if not vistos:
            return None
        mais_recente = max(vistos.values(), key=lambda r: r.quando or "")
        return Bloqueio(c, mais_recente, len(vistos))


class Triagem:
    """O índice e a decisão. `fontes`: funções que devolvem [(nome, conta, quando, fonte)]."""

    def __init__(self, fontes: dict[str, Callable[[], list[tuple[str, str | None, str | None, str]]]], *,
                 modo: str = "bloquear", intervalo_s: float = 1800, pessoas: frozenset[str] | None = None,
                 relogio: Callable[[], float] = time.monotonic,
                 agora: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        if modo not in MODOS:
            raise ValueError(f"TRIAGEM_MODO tem de ser um de {MODOS}")
        self.fontes, self.modo, self.intervalo_s = fontes, modo, intervalo_s
        self.pessoas = pessoas or pessoas_do_ambiente(None)
        self._relogio, self._agora = relogio, agora
        self._indice: Indice | None = None
        self._trava = threading.Lock()
        self._proxima = relogio() + ATRASO_INICIAL_S

    @property
    def ligada(self) -> bool:
        return self.modo != "desligada"

    @property
    def bloqueia(self) -> bool:
        return self.modo == "bloquear"

    @property
    def indice(self) -> Indice | None:
        with self._trava:
            return self._indice

    def montar(self) -> Indice:
        reprovados: list[Reprovado] = []
        contagem: dict[str, int] = {}
        falhas: list[str] = []
        for nome_fonte, ler in self.fontes.items():
            try:
                linhas = ler()
            except Exception as e:  # noqa: BLE001 - uma fonte fora não derruba as outras
                falhas.append(f"{nome_fonte}: {type(e).__name__}: {e}")
                continue
            n = 0
            for nome, conta, quando, fonte in linhas:
                c = corpo(nome, pessoas=self.pessoas)
                if c is not None:
                    reprovados.append(Reprovado(nome, conta, quando, fonte, c))
                    n += 1
            contagem[nome_fonte] = n
        if not contagem:
            raise RuntimeError("triagem: nenhuma fonte de reprovados respondeu: " + "; ".join(falhas))
        for f in falhas:
            log.warning("triagem: fonte fora nesta volta: %s", f)
        indice = Indice(reprovados, self._agora(), contagem)
        anterior = self.indice
        if falhas and anterior is not None and indice.total < anterior.total:
            log.warning("triagem: mantenho o índice anterior (%d) porque faltou fonte", anterior.total)
            return anterior
        with self._trava:
            self._indice = indice
        log.info("triagem: índice com %d reprovados (%s)", indice.total,
                 ", ".join(f"{k}: {v}" for k, v in contagem.items()))
        return indice

    def rodar_se_for_hora(self) -> bool:
        if not self.ligada or self._relogio() < self._proxima:
            return False
        self._proxima = self._relogio() + self.intervalo_s
        try:
            self.montar()
        except Exception:  # noqa: BLE001 - a triagem nunca derruba o upload
            log.exception("triagem: não montei o índice")
        return True

    def verificar(self, nome: str, idioma: str | None = None) -> Bloqueio | None:
        """O reprovado que barra este arquivo, ou None. Levanta TriagemIndisponivel sem índice."""
        indice = self.indice
        if indice is None:
            raise TriagemIndisponivel("o histórico de reprovados ainda não foi carregado")
        c = corpo(nome, idioma=idioma, pessoas=self.pessoas)
        if c is None:
            return None
        return indice.procurar(c, disc=tem_disc(nome))


class TriagemIndisponivel(Exception):
    pass


# ── Fontes ────────────────────────────────────────────────────────────────────────────────────────

def fonte_espelho(painel) -> Callable[[], list[tuple]]:
    def ler():
        linhas = painel._todas("meta_disapproved_ads", {
            "select": "ad_name,account_name,first_seen_at", "effective_status": "eq.DISAPPROVED", "order": "ad_id"})
        return [(r.get("ad_name") or "", r.get("account_name"), r.get("first_seen_at"), "meta") for r in linhas]
    return ler


def fonte_central(painel) -> Callable[[], list[tuple]]:
    def ler():
        linhas = painel._todas("reprovados_funil", {"select": "nome,estagio,entrou_em", "order": "drive_id"})
        return [(r.get("nome") or "", None, r.get("entrou_em"), "central") for r in linhas
                if r.get("estagio") in ESTAGIOS_REPROVADOS]
    return ler


def fonte_meta(meta, contas: dict[str, str]) -> Callable[[], list[tuple]]:
    def ler():
        saida: list[tuple] = []
        lidas = 0
        for nome_conta, act in sorted(contas.items()):
            try:
                for ad in meta.anuncios_reprovados(act):
                    saida.append((ad.get("name") or "", nome_conta, ad.get("updated_time") or ad.get("created_time"),
                                  "meta"))
                lidas += 1
            except (LimiteDaMeta, ErroDaMeta) as e:
                log.warning("triagem: reprovados da %s na Meta ficaram para a próxima: %s", nome_conta, e)
        if not lidas:
            raise RuntimeError("nenhuma conta respondeu")
        return saida
    return ler


# ── Montagem ──────────────────────────────────────────────────────────────────────────────────────

def montar(cfg, env: dict[str, str], http) -> Triagem | None:
    from .meta import Meta
    from .reprovados import Painel

    def limpo(nome: str) -> str:
        v = (env.get(nome) or "").strip()
        return v[1:-1].strip() if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"" else v

    modo = (limpo("TRIAGEM_MODO") or "bloquear").lower()
    if modo not in MODOS:
        log.error("triagem: TRIAGEM_MODO=%r inválido (use %s); fica 'bloquear'", modo, ", ".join(MODOS))
        modo = "bloquear"
    if modo == "desligada":
        log.info("triagem: desligada (TRIAGEM_MODO=desligada)")
        return None
    try:
        intervalo = max(60, int(limpo("TRIAGEM_INTERVALO_S") or 1800))
    except ValueError:
        intervalo = 1800
    fontes: dict[str, Callable] = {"meta": fonte_meta(Meta(http, cfg.meta_token, versao=cfg.meta_versao),
                                                      cfg.contas.por_nome)}
    url, chave_ = limpo("PAINEL_SUPABASE_URL").rstrip("/"), limpo("PAINEL_SUPABASE_SERVICE_ROLE_KEY")
    if url and chave_:
        painel = Painel(http, url, chave_)
        fontes = {"espelho": fonte_espelho(painel), "central": fonte_central(painel), **fontes}
    else:
        log.warning("triagem: sem PAINEL_SUPABASE_*: só os reprovados de hoje na Meta")
    t = Triagem(fontes, modo=modo, intervalo_s=intervalo, pessoas=pessoas_do_ambiente(limpo("TRIAGEM_NOMES_EXTRAS")))
    log.info("triagem: ligada (%s), índice a cada %d s", modo, intervalo)
    return t


def main(argv: list[str] | None = None) -> int:
    """python -m upload_meta.triagem "<nome do arquivo>" [...]: monta o índice e diz o que bloquearia."""
    import os
    import sys

    import httpx

    from .config import Config

    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    cfg = Config.do_ambiente()
    with httpx.Client() as http:
        t = montar(cfg, dict(os.environ), http)
        if t is None:
            return 2
        t.montar()
        for nome in argv:
            b = t.verificar(nome)
            c = corpo(nome, pessoas=t.pessoas)
            print(json.dumps({"nome": nome, "corpo": str(c) if c else None,
                              "bloqueio": b.motivo() if b else None}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
