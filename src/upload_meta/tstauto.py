"""Automação dos testes "tstauto" (V1 da nova forma de testes, pedido do Carlos, 30/11/2026).

O gestor sobe cada teste numa campanha CBO com "tstauto" no nome, UM conjunto por criativo e gasto mínimo
diário (`daily_min_spend_target`) de US$ 20 no conjunto: a "trava". A automação olha essas campanhas em
todas as contas de META_CONTAS e, pela idade de cada conjunto (desde a criação ou o início agendado, o
que vier depois) e pelas compras do pixel desde então (insights da própria Meta, vida inteira do conjunto):

    24h a 48h, sem venda, com trava      -> tira a trava                       (acao 'tirar_trava_24h')
    48h ou mais, sem venda, ativo         -> pausa o conjunto                   (acao 'pausar_48h')
    48h ou mais, com venda, com trava     -> tira a trava                       (acao 'tirar_trava_48h')
    72h+, conjunto ativo com ROAS < 0,75  -> PROPÕE pausar o conjunto           (tstauto_pausas, aprovação manual)
    72h+ -> 120h+, campanha tstauto       -> grava foto de gasto/valor ao bater 72h; em 120h+, se o ROAS
                                             acumulado pós-72h ficar < 0,80, PROPÕE pausar a campanha toda
                                             (tstauto_pausas, aprovação manual)
    anúncio com 6+ vendas e ROAS >= 1,0   -> PROPÕE copiar só esse anúncio para os conjuntos de bid
                                             da mesma conta e idioma; só copia depois que alguém aceita
                                             na dash (/testes-auto). Se cair abaixo do crivo (ou o anúncio
                                             for pausado/reprovado) enquanto estiver aguardando, a proposta
                                             sai automaticamente da fila (e volta se bater o crivo de novo).
                                             A cópia mantém o nome do anúncio
                                             original, altera o fim do texto principal (apagando o último
                                             ponto ou adicionando ".", "!", "!!", "…" para não duplicar)
                                             e, se a campanha de bid destino trouxer uma URL no nome
                                             (Bids de inglês), troca o link de destino por essa URL.
                                             Quando sobe para o bid, renomeia o conjunto original na
                                             Meta com o sufixo ` BYD` (sem duplicar).
    7+ dias na bid sem vendas (tstauto)   -> PROPÕE aposentar o anúncio da bid (tstauto_aposentados,
                                             aprovação manual): cria 1 única cópia do criativo na campanha
                                             de Aposentados do idioma (abrindo novo conjunto ao atingir 50
                                             anúncios ativos) e, só depois de confirmar lá, deleta da bid.
    3+ vendas e ROAS >= 1                 -> só entra na lista do relatório.

Cada ação acontece uma vez só por conjunto (tstauto_acoes no Supabase da dash). Teto de
TSTAUTO_MAX_ACOES por rodada; o que passar fica para a próxima. A análise roda a cada TSTAUTO_INTERVALO_S
(padrão 1 h) e também às 9 h de Brasília, quando sai o relatório do dia no grupo (TSTAUTO_GRUPO, padrão
"Tráfego"). As propostas aceitas são executadas em até 1 min.

TSTAUTO_SIMULAR=1 (o padrão): nada muda na Meta. As ações ficam registradas como simuladas, as propostas de
bid aparecem na dash (podem ser aceitas, mas só são copiadas quando a escrita for ligada) e o relatório sai
com "SIMULAÇÃO" no título.

    python -m upload_meta.tstauto            # uma análise com a configuração do ambiente (sem relatório)
    python -m upload_meta.tstauto --simular  # idem, forçando simulação
"""

from __future__ import annotations

import copy
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from .idioma import idiomas_do_nome
from .meta import ErroDaMeta, LimiteDaMeta
from .supabase import ErroDoSupabase

log = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")
FEEDER = "tstauto"
TAG_PADRAO = "tstauto"
GRUPO_PADRAO = "990000000000000018@g.us"  # "Tráfego"
HORA_DO_RELATORIO = 9
LINK_DA_TELA = "https://app.example.com/testes-auto"
ROAS_BID = 1.0
VENDAS_BID = 6
VENDAS_LISTA = 3
HORAS_PAUSA_CONJUNTO = 72.0
ROAS_PAUSA_CONJUNTO = 0.75
HORAS_INICIO_SOMA_CAMPANHA = 72.0
HORAS_PAUSA_CAMPANHA = 120.0
ROAS_PAUSA_CAMPANHA = 0.80
DIAS_APOSENTAR_BID = 7
HORAS_APOSENTAR_BID = DIAS_APOSENTAR_BID * 24.0
LIMITE_ANUNCIOS_APOSENTADOS = 50
STATUS_CONTAM_LIMITE_APOSENTADOS = frozenset({
    "ACTIVE", "PENDING_REVIEW", "IN_PROCESS", "PREAPPROVED", "WITH_ISSUES",
})
_RE_SUFIXO_TSTAUTO_CONJUNTO = re.compile(r"\s*[—–-]\s*tstauto\s*#?\d+$", re.IGNORECASE)
ATRASO_INICIAL_S = 60
EXECUCAO_S = 60
LOTE_IDS = 50
# Ordem de preferência da compra nos insights (não somar: são a mesma compra vista de jeitos diferentes).
TIPOS_DE_COMPRA = ("purchase", "omni_purchase", "offsite_conversion.fb_pixel_purchase")
TIPOS_DE_CHECKOUT = ("omni_initiated_checkout", "initiate_checkout", "offsite_conversion.fb_pixel_initiate_checkout")
# Todos os effective_status aceitos em /{act}/ads (a Meta v26 recusa DELETED com 100/1815001).
STATUS_ADS_BID = (
    "ACTIVE", "PAUSED", "PENDING_REVIEW", "DISAPPROVED", "PREAPPROVED",
    "PENDING_BILLING_INFO", "CAMPAIGN_PAUSED", "ARCHIVED", "ADSET_PAUSED", "IN_PROCESS", "WITH_ISSUES",
)
STATUS_INSIGHTS_BID = (*STATUS_ADS_BID, "DELETED")
CAMPOS_INSIGHTS_BID = (
    "ad_id,date_start,spend,impressions,clicks,inline_link_clicks,actions,action_values,video_thruplay_watched_actions"
)
DIAS_JANELA_RECENTE_BID = 10   # cobre atribuição de 7d da Meta + fuso das contas + hoje
DIAS_ATRASO_MAXIMO_BID = 8     # se ficou >= 8 dias sem medir, relê a vida inteira para não perder dias
DIAS_INATIVO_BID = 14          # pausa/reprovação antiga sem mudança recente não relê insights toda hora
STATUS_INATIVOS_BID = frozenset({"PAUSED", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "DISAPPROVED", "ARCHIVED", "DELETED"})
# Variações no fim do texto principal (primary text) para cada cópia no bid nunca repetir o original
# nem outra cópia do mesmo anúncio (pedido do gestor em 01/12/2026: apagar o último ponto ou pôr ".", "!", …).
VARIACOES_TEXTO: tuple[tuple[str, str], ...] = (
    ("sem_ponto", "sem ponto"),
    ("ponto", "."),
    ("exclamacao", "!"),
    ("exclamacao2", "!!"),
    ("reticencias", "..."),
    ("ponto_exclamacao", ".!"),
    ("exclamacao3", "!!!"),
    ("reticencias4", "...."),
    ("ponto_jogo", ".#"),
    ("jogo", "#"),
)
_RE_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+", re.IGNORECASE)
SUFIXO_CONJUNTO_BID = " BYD"
_RE_SUFIXO_BYD = re.compile(r"(?:^|[_\-\s])BYD$", re.IGNORECASE)
_RE_TEM_BID_NO_SUFIXO = re.compile(r"[_\-\s]+BID(?:[_\-\s]+(?:BID|BYD))*$", re.IGNORECASE)
_RE_SUFIXO_BID_OU_BYD = re.compile(r"(?:[_\-\s]+(?:BID|BYD))+$", re.IGNORECASE)

# Conjuntos de entrada do bid por conta e idioma (lidos da Meta em 30/11–01/12/2026). TSTAUTO_BIDS (mesmo
# formato, JSON) substitui: {"USD 01": {"ESP": [["VOLUME", "<adset_id>"], ["VALOR", "<adset_id>"]]}}.
# 10/12/2026: a USD 01 foi bloqueada. Os conjuntos de ESP/FRA passaram para as cópias das mesmas campanhas
# (sufixo USD05/USD04 no nome): ESP na USD 05 e FRA na USD 04. Na USD 01 eram ESP VOLUME 990000000000000005,
# ESP VALOR 990000000000000004, FRA VOLUME 990000000000000003 e FRA VALOR 990000000000000001.
BIDS_PADRAO: dict[str, dict[str, list[tuple[str, str]]]] = {
    "USD 05": {
        "ESP": [("VOLUME", "99000000000023"), ("VALOR", "99000000000021")],
    },
    "USD 04": {
        "FRA": [("VOLUME", "990000000000000009"), ("VALOR", "990000000000000010")],
    },
    "USD 02": {
        "ING": [
            ("WW VOLUME", "990000000000000015"),
            ("WW VALOR", "990000000000000008"),
            ("USA VALOR", "990000000000000014"),
            ("PH-ZA", "990000000000000013"),
            ("INDIA", "990000000000000017"),
        ],
    },
}

# Campanhas de Aposentados por conta e idioma (lidas da Meta em 07/12/2026). TSTAUTO_APOSENTADOS
# (mesmo formato, JSON) substitui: {"USD 01": {"ESP": "<campaign_id>", "FRA": "<campaign_id>"}}.
# 10/12/2026: sem a USD 01 (bloqueada; lá eram ESP 990000000000000002 e FRA 990000000000000006).
APOSENTADOS_PADRAO: dict[str, dict[str, str]] = {
    "USD 05": {
        "ESP": "99000000000022",  # *******Esp-Mundo-Aposentados-MAE-Adv+MaxConv-Sidney-20.08.2026 ... USD05
    },
    "USD 04": {
        "FRA": "990000000000000011",  # *******Fra-Mundo-Aposentados-MAE-Adv+MaxConv-Sidney-15.11.2026 USD04
    },
    "USD 02": {
        "ING": "990000000000000016",  # *******WW-Ing-Mundo-Aposentados-MAE-Adv+MaxValor-Sidney-15.11.2026
    },
}

# Link WW de fallback quando o anúncio original de teste não existe mais e a cópia sai de uma bid
# com URL regional (ex.: USA VALOR, PH-ZA, INDIA) para a campanha WW de Aposentados.
LINK_FALLBACK_APOSENTADOS: dict[tuple[str, str], str] = {
    ("USD 05", "ESP"): "https://start.example.com/offer-esp",
    ("USD 04", "FRA"): "https://start.example.com/offer-fra",
    ("USD 02", "ING"): "https://start.example.com/offer-ing",
}


# ── Regras puras ──────────────────────────────────────────────────────────────────────────────────

def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def primeira_acao(acoes: list[dict] | None, tipos: tuple[str, ...]) -> float:
    por_tipo = {a.get("action_type"): _num(a.get("value")) for a in acoes or []}
    for tipo in tipos:
        if tipo in por_tipo:
            return por_tipo[tipo]
    return 0.0


def compras(acoes: list[dict] | None) -> float:
    return primeira_acao(acoes, TIPOS_DE_COMPRA)


def checkouts(acoes: list[dict] | None) -> float:
    return primeira_acao(acoes, TIPOS_DE_CHECKOUT)


def views_3s(acoes: list[dict] | None) -> float:
    return primeira_acao(acoes, ("video_view",))


def thru_plays(acoes: list[dict] | None) -> float:
    return primeira_acao(acoes, ("video_view",))


def linha_diaria_do_bid(row: dict, agora: datetime) -> dict | None:
    """Converte um insight diário de anúncio da Meta em linha para `tstauto_bids_diario`."""
    ad_id = str(row.get("ad_id") or "").strip()
    dia = str(row.get("date_start") or "").strip()
    if not ad_id or len(dia) != 10:
        return None
    acoes = row.get("actions")
    return {
        "ad_id": ad_id,
        "dia": dia,
        "gasto": round(_num(row.get("spend")), 2),
        "impressoes": int(round(_num(row.get("impressions")))),
        "cliques": int(round(_num(row.get("clicks")))),
        "cliques_link": int(round(_num(row.get("inline_link_clicks")))),
        "views_3s": int(round(views_3s(acoes))),
        "thru_plays": int(round(thru_plays(row.get("video_thruplay_watched_actions")))),
        "checkouts": int(round(checkouts(acoes))),
        "vendas": compras(acoes),
        "valor": round(compras(row.get("action_values")), 2),
        "visto_em": agora.isoformat(),
    }


def _modo_leitura_bid(bid: dict, efetivo_atual: str, agora: datetime) -> str | None:
    """Decide se o anúncio copiado lê histórico inteiro ('maximum'), janela recente ('recente') ou nada."""
    visto = ler_data(bid.get("bid_visto_em"))
    if visto is None or (agora - visto) >= timedelta(days=DIAS_ATRASO_MAXIMO_BID):
        return "maximum"
    if efetivo_atual in STATUS_INATIVOS_BID:
        antes_ativo = bid.get("bid_efetivo") not in STATUS_INATIVOS_BID
        executado = ler_data(bid.get("executado_em"))
        recente = executado is not None and (agora - executado) <= timedelta(days=DIAS_INATIVO_BID)
        return "recente" if (antes_ativo or recente) else None
    return "recente"


def _erro_falta_migration_bids(err: Exception) -> bool:
    msg = str(err)
    return any(tok in msg for tok in ("tstauto_bids_diario", "bid_status", "bid_efetivo", "bid_visto_em")) and any(
        tok in msg for tok in ("42P01", "42703", "PGRST204", "PGRST205", "does not exist", "Could not find")
    )


def _erro_falta_migration_pausas(err: Exception) -> bool:
    msg = str(err)
    return any(tok in msg for tok in ("tstauto_campanhas", "tstauto_pausas")) and any(
        tok in msg for tok in ("42P01", "42703", "PGRST204", "PGRST205", "does not exist", "Could not find")
    )


def _erro_falta_migration_aposentados(err: Exception) -> bool:
    msg = str(err)
    return "tstauto_aposentados" in msg and any(
        tok in msg for tok in ("42P01", "42703", "PGRST204", "PGRST205", "does not exist", "Could not find")
    )


def proximo_nome_conjunto_aposentados(nome_modelo: str, existentes: list[str]) -> str:
    """Gera o nome do próximo conjunto aberto automaticamente na campanha de Aposentados."""
    base = _RE_SUFIXO_TSTAUTO_CONJUNTO.sub("", (nome_modelo or "").strip()).strip() or "Aposentados"
    usados = {n.strip().casefold() for n in existentes if n}
    n = 1
    while True:
        candidato = f"{base} — tstauto #{n}"
        if candidato.casefold() not in usados:
            return candidato
        n += 1


def _bid_ativo_na_meta(status: str | None, efetivo: str | None) -> bool:
    """Só considera ativo na bid o anúncio ligado e fora dos estados inativos/reprovados/deletados."""
    return (status or "") == "ACTIVE" and (efetivo or "") not in STATUS_INATIVOS_BID


def ler_data(s: str | None) -> datetime | None:
    """'2026-11-30T15:15:36-0300' (Meta) ou ISO -> datetime com fuso."""
    if not s:
        return None
    t = s.strip().replace("Z", "+00:00")
    if len(t) >= 5 and t[-5] in "+-" and t[-3] != ":":
        t = t[:-2] + ":" + t[-2:]
    try:
        d = datetime.fromisoformat(t)
    except ValueError:
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def inicio_do_conjunto(s: dict) -> datetime | None:
    """De quando conta a idade do conjunto: o que vier depois entre a criação e o início agendado
    (`start_time`). O gestor cria à tarde com início às 9h do dia seguinte (01/12/2026): contar da criação
    tirava a trava com só ~8 h de veiculação."""
    criado, inicio = ler_data(s.get("created_time")), ler_data(s.get("start_time"))
    if criado is None:
        return None
    return max(criado, inicio) if inicio else criado


@dataclass
class Anuncio:
    ad_id: str
    nome: str
    status: str               # o que o gestor ligou (ACTIVE/PAUSED)
    efetivo: str              # effective_status
    vendas: float = 0.0
    valor: float = 0.0
    gasto: float = 0.0

    @property
    def roas(self) -> float | None:
        return self.valor / self.gasto if self.gasto > 0 else None

    @property
    def ativo(self) -> bool:
        """Só o que o gestor deixou ligado e não foi reprovado/apagado."""
        return self.status == "ACTIVE" and self.efetivo not in ("DELETED", "ARCHIVED", "DISAPPROVED")

    @property
    def bom_para_bid(self) -> bool:
        """6+ vendas e ROAS >= 1,0 no próprio anúncio (venda sem gasto registrado também conta)."""
        return self.vendas >= VENDAS_BID and (self.roas is None or self.roas >= ROAS_BID)


@dataclass
class Conjunto:
    adset_id: str
    nome: str
    conta: str
    campanha_id: str
    campanha_nome: str
    idioma: str | None
    criado_em: datetime
    status: str               # o que o gestor ligou (ACTIVE/PAUSED)
    efetivo: str              # effective_status
    trava_centavos: int
    vendas: float = 0.0
    valor: float = 0.0
    gasto: float = 0.0
    anuncios: list[Anuncio] = field(default_factory=list)

    def idade_h(self, agora: datetime) -> float:
        return (agora - self.criado_em).total_seconds() / 3600

    @property
    def roas(self) -> float | None:
        return self.valor / self.gasto if self.gasto > 0 else None

    @property
    def ativo(self) -> bool:
        return self.status == "ACTIVE" and self.efetivo not in ("PAUSED", "CAMPAIGN_PAUSED", "DELETED", "ARCHIVED")

    @property
    def trava(self) -> bool:
        return self.trava_centavos > 0

    def fase(self, agora: datetime) -> str:
        h = self.idade_h(agora)
        return "ate_24h" if h < 24 else "24_48h" if h < 48 else "48h_mais"

    @property
    def bom_para_bid(self) -> bool:
        """6+ vendas e ROAS >= 1,0 (venda sem gasto registrado também conta)."""
        return self.vendas >= VENDAS_BID and (self.roas is None or self.roas >= ROAS_BID)

    @property
    def na_lista(self) -> bool:
        return self.vendas >= VENDAS_LISTA and (self.roas is None or self.roas >= ROAS_BID)

    @property
    def anuncios_para_bid(self) -> list[Anuncio]:
        """Apenas os anúncios ativos do conjunto com 6+ vendas e ROAS >= 1,0."""
        return [a for a in self.anuncios if a.ativo and a.bom_para_bid]

    def precisa_pausa_72h(self, agora: datetime) -> bool:
        """72h+ ativo com ROAS abaixo de 0,75 -> recomenda pausar o conjunto manualmente."""
        return (
            self.ativo
            and self.idade_h(agora) >= HORAS_PAUSA_CONJUNTO
            and self.roas is not None
            and self.roas < ROAS_PAUSA_CONJUNTO
        )


@dataclass
class Campanha:
    campanha_id: str
    nome: str
    conta: str
    idioma: str | None
    inicio_em: datetime
    status: str
    efetivo: str
    conjuntos_total: int = 0
    conjuntos_ativos: int = 0
    vendas_total: float = 0.0
    valor_total: float = 0.0
    gasto_total: float = 0.0
    base_72h_em: datetime | None = None
    base_72h_vendas: float | None = None
    base_72h_valor: float | None = None
    base_72h_gasto: float | None = None

    def idade_h(self, agora: datetime) -> float:
        return (agora - self.inicio_em).total_seconds() / 3600

    @property
    def ativa(self) -> bool:
        return self.status == "ACTIVE" and self.efetivo not in ("PAUSED", "DELETED", "ARCHIVED")

    @property
    def roas_total(self) -> float | None:
        return self.valor_total / self.gasto_total if self.gasto_total > 0 else None

    @property
    def vendas_pos_72h(self) -> float | None:
        if self.base_72h_em is None or self.base_72h_vendas is None:
            return None
        return max(0.0, self.vendas_total - self.base_72h_vendas)

    @property
    def valor_pos_72h(self) -> float | None:
        if self.base_72h_em is None or self.base_72h_valor is None:
            return None
        return max(0.0, self.valor_total - self.base_72h_valor)

    @property
    def gasto_pos_72h(self) -> float | None:
        if self.base_72h_em is None or self.base_72h_gasto is None:
            return None
        return max(0.0, self.gasto_total - self.base_72h_gasto)

    @property
    def roas_pos_72h(self) -> float | None:
        g = self.gasto_pos_72h
        v = self.valor_pos_72h
        if g is None or v is None or g <= 0:
            return None
        return v / g

    def precisa_pausa_120h(self, agora: datetime) -> bool:
        """Após 72h soma o ROAS da campanha; em 120h+, se ROAS pós-72h < 0,80 -> recomenda pausar tudo."""
        return (
            self.ativa
            and self.idade_h(agora) >= HORAS_PAUSA_CAMPANHA
            and self.base_72h_em is not None
            and self.roas_pos_72h is not None
            and self.roas_pos_72h < ROAS_PAUSA_CAMPANHA
        )


def acao_do_conjunto(c: Conjunto, agora: datetime) -> str | None:
    h = c.idade_h(agora)
    if h < 24:
        return None
    if h < 48:
        return "tirar_trava_24h" if c.vendas < 1 and c.trava and c.ativo else None
    if c.vendas < 1:
        return "pausar_48h" if c.ativo else None
    return "tirar_trava_48h" if c.trava else None


def extrair_link_da_campanha(nome: str | None) -> str | None:
    """Extrai a URL de destino quando o nome da campanha de bid traz o link (ex.: Bids em inglês)."""
    if not nome:
        return None
    m = _RE_URL.search(nome)
    return m.group(0).rstrip(".,;:") if m else None


def aplicar_variacao_texto(texto: str, codigo: str) -> str:
    """Altera o fim de um texto principal para gerar um dark post distinto sem sujar o nome do anúncio."""
    base = texto.rstrip()
    if not base:
        return texto
    sem_ponto = base[:-1] if base.endswith(".") and not base.endswith("..") else base
    if codigo == "sem_ponto":
        return sem_ponto
    if codigo == "ponto":
        return base + "."
    mapa = {"exclamacao": "!", "exclamacao2": "!!", "reticencias": "...", "ponto_exclamacao": ".!",
            "exclamacao3": "!!!", "reticencias4": "....", "ponto_jogo": ".#", "jogo": "#"}
    if codigo in mapa:
        return sem_ponto + mapa[codigo]
    if codigo.startswith("extra:"):
        return sem_ponto + "." * int(codigo.split(":", 1)[1])
    return base + codigo


def escolher_variacao_texto(textos_originais: list[str], usados: set[str],
                            variacoes_usadas: set[str]) -> tuple[str, str, list[str]]:
    """Escolhe a primeira variação que muda o 1º texto principal e não colide com cópias anteriores."""
    orig_primeiro = textos_originais[0].rstrip() if textos_originais else ""
    usados_norm = {u.rstrip() for u in usados if u} | {orig_primeiro}
    for codigo, rotulo in VARIACOES_TEXTO:
        if rotulo in variacoes_usadas or codigo in variacoes_usadas:
            continue
        novos = [aplicar_variacao_texto(t, codigo) for t in textos_originais]
        primeiro = novos[0].rstrip() if novos else ""
        if primeiro and primeiro != orig_primeiro and primeiro not in usados_norm:
            return codigo, rotulo, novos
    n = 5
    while True:
        codigo, rotulo = f"extra:{n}", "." * n
        novos = [aplicar_variacao_texto(t, codigo) for t in textos_originais]
        primeiro = novos[0].rstrip() if novos else ""
        if rotulo not in variacoes_usadas and primeiro not in usados_norm:
            return codigo, rotulo, novos
        n += 1


def _substituir_link_no_criativo(oss: dict, afs: dict | None, link: str) -> None:
    vd = oss.get("video_data")
    if isinstance(vd, dict):
        cta = vd.get("call_to_action")
        if isinstance(cta, dict) and isinstance(cta.get("value"), dict):
            cta["value"]["link"] = link
    ld = oss.get("link_data")
    if isinstance(ld, dict):
        if "link" in ld:
            ld["link"] = link
        cta = ld.get("call_to_action")
        if isinstance(cta, dict) and isinstance(cta.get("value"), dict):
            cta["value"]["link"] = link
        for att in ld.get("child_attachments") or []:
            if isinstance(att, dict):
                if "link" in att:
                    att["link"] = link
                acta = att.get("call_to_action")
                if isinstance(acta, dict) and isinstance(acta.get("value"), dict):
                    acta["value"]["link"] = link
    if isinstance(afs, dict):
        for item in afs.get("link_urls") or []:
            if isinstance(item, dict) and "website_url" in item:
                item["website_url"] = link


def montar_criativo_para_bid(criativo: dict, *, nome_anuncio: str, textos_usados: set[str],
                             variacoes_usadas: set[str], link_destino: str | None = None) -> tuple[dict, str]:
    """Monta o payload de `/{act}/adcreatives` com texto principal variado e (opcionalmente) novo link."""
    oss_orig = criativo.get("object_story_spec")
    if not isinstance(oss_orig, dict) or not oss_orig:
        raise ErroDaMeta("Meta: o criativo original não tem object_story_spec editável")
    oss = copy.deepcopy(oss_orig)
    afs = copy.deepcopy(criativo.get("asset_feed_spec")) if isinstance(criativo.get("asset_feed_spec"), dict) else None

    # A Meta recusa criar video_data com image_hash e image_url juntos (ou link_data com image_hash e picture).
    vd = oss.get("video_data")
    if isinstance(vd, dict) and vd.get("image_hash"):
        vd.pop("image_url", None)
    ld = oss.get("link_data")
    if isinstance(ld, dict) and ld.get("image_hash"):
        ld.pop("picture", None)

    bodies = (afs.get("bodies") if isinstance(afs, dict) else None) or []
    if bodies and all(isinstance(b, dict) for b in bodies):
        originais = [str(b.get("text") or "") for b in bodies]
        codigo, rotulo, novos = escolher_variacao_texto(originais, textos_usados, variacoes_usadas)
        for b, novo_txt in zip(bodies, novos):
            b["text"] = novo_txt
        if isinstance(vd, dict) and vd.get("message"):
            vd["message"] = aplicar_variacao_texto(str(vd["message"]), codigo)
        if isinstance(ld, dict) and ld.get("message"):
            ld["message"] = aplicar_variacao_texto(str(ld["message"]), codigo)
    else:
        alvo = vd if isinstance(vd, dict) else ld if isinstance(ld, dict) else None
        msg = (alvo.get("message") if alvo else None) or criativo.get("body") or ""
        if not msg or alvo is None:
            raise ErroDaMeta("Meta: o criativo original não tem texto principal editável")
        _, rotulo, novos = escolher_variacao_texto([str(msg)], textos_usados, variacoes_usadas)
        alvo["message"] = novos[0]

    if link_destino:
        _substituir_link_no_criativo(oss, afs, link_destino)

    payload: dict = {"name": f"{nome_anuncio} ({rotulo})", "object_story_spec": oss}
    if afs:
        payload["asset_feed_spec"] = afs
    for campo in ("degrees_of_freedom_spec", "url_tags", "contextual_multi_ads", "applink_treatment",
                  "branded_content_sponsor_page_id", "authorization_category", "use_page_actor_override"):
        if criativo.get(campo) is not None:
            payload[campo] = copy.deepcopy(criativo[campo])
    if criativo.get("link_url") is not None:
        payload["link_url"] = link_destino or criativo["link_url"]
    return payload, rotulo


def _filtrar_tracking_specs(specs: list[dict] | None) -> list[dict]:
    """Remove referências ao dark post do anúncio original; a Meta recria o tracking do post novo."""
    if not specs:
        return []
    return [s for s in specs if isinstance(s, dict) and "post" not in s and "post.wall" not in s]


def _extrair_variacao_do_detalhe(detalhe: str | None) -> str | None:
    if not detalhe or not detalhe.startswith("texto: "):
        return None
    return detalhe[len("texto: "):].split(" · ", 1)[0].strip() or None


def nome_conjunto_com_bid(nome: str | None) -> str:
    """Devolve o nome do conjunto original com ` BYD` no fim, sem duplicar (e corrigindo `_BID` legado)."""
    base = (nome or "").strip()
    if not base:
        return ""
    if _RE_TEM_BID_NO_SUFIXO.search(base):
        limpo = _RE_SUFIXO_BID_OU_BYD.sub("", base).strip()
        if limpo:
            return f"{limpo}{SUFIXO_CONJUNTO_BID}"
    if _RE_SUFIXO_BYD.search(base):
        return base
    return f"{base}{SUFIXO_CONJUNTO_BID}"


def _usd(v: float) -> str:
    return f"US$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _roas_num(v: float | None) -> str:
    return "sem gasto" if v is None else f"ROAS {v:.2f}".replace(".", ",")


def _roas(item: Conjunto | Anuncio) -> str:
    return _roas_num(item.roas)


ROTULO_ACAO = {"tirar_trava_24h": "Trava de US$ 20 tirada (24h sem venda)",
               "pausar_48h": "Pausados (48h sem venda)",
               "tirar_trava_48h": "Trava tirada (48h, com venda)"}


def texto_do_relatorio(agora: datetime, conjuntos: list[Conjunto], acoes_24h: list[dict], bids: list[dict], *,
                       simular: bool, sem_destino: list[tuple[Conjunto, Anuncio]],
                       executar_bids: bool | None = None, pausas: list[dict] | None = None,
                       aposentados: list[dict] | None = None,
                       limite: int = 3800) -> str:
    bid_ativo = (not simular) if executar_bids is None else executar_bids
    local = agora.astimezone(BRT)
    titulo = f"*Testes tstauto · {local:%d/%m}*"
    if simular and bid_ativo:
        titulo += "\n_SIMULAÇÃO nas travas/pausas; cópia de bids aprovados ativa._"
    elif simular:
        titulo += "\n_SIMULAÇÃO: nada foi alterado na Meta; mostra o que a automação faria._"
    linhas = [titulo]
    ativos = [c for c in conjuntos if c.ativo]
    if not conjuntos:
        linhas.append("Nenhuma campanha ativa com \"tstauto\" no nome.")
    else:
        fases = {f: sum(1 for c in ativos if c.fase(agora) == f) for f in ("ate_24h", "24_48h", "48h_mais")}
        linhas.append(f"Conjuntos ativos: {len(ativos)} (até 24h: {fases['ate_24h']} · 24-48h: {fases['24_48h']}"
                      f" · 48h+: {fases['48h_mais']})")
    if acoes_24h:
        linhas.append("\n*Últimas 24h*")
        for acao, rotulo in ROTULO_ACAO.items():
            do_tipo = [a for a in acoes_24h if a.get("acao") == acao]
            if do_tipo:
                linhas.append(f"{rotulo}: {len(do_tipo)}")
                linhas += [f"• {a.get('adset_nome')}" + (" (erro)" if a.get("erro") else "") for a in do_tipo]
    aguardando = [b for b in bids if b.get("status") == "aguardando"]
    aceitos = [b for b in bids if b.get("status") in ("aceito", "executando")]
    copiados = [b for b in bids if b.get("status") == "copiado"
                and (ler_data(b.get("executado_em")) or agora) >= agora - timedelta(hours=24)]
    if aguardando or aceitos or copiados or sem_destino:
        linhas.append(f"\n*Bid ({VENDAS_BID}+ vendas, ROAS ≥ 1,0)* · aprovar em {LINK_DA_TELA}")
        if aguardando:
            por_anuncio: dict[str, list[dict]] = {}
            for b in aguardando:
                por_anuncio.setdefault(b.get("origem_ad_id") or "", []).append(b)
            linhas.append(f"Aguardando aprovação: {len(por_anuncio)} anúncio(s)")
            for lista in por_anuncio.values():
                b = lista[0]
                destinos = " e ".join(sorted({x.get("destino_rotulo") or "?" for x in lista}))
                roas = b.get("roas")
                roas_txt = "sem gasto" if roas is None else f"ROAS {float(roas):.2f}".replace(".", ",")
                linhas.append(f"• {b.get('origem_ad_nome')} · {_vendas(b.get('vendas'))} · {roas_txt} · {destinos}")
        if aceitos:
            linhas.append(f"Aceitos, esperando a cópia: {len(aceitos)}" + ("" if bid_ativo else " (simulação ligada)"))
        if copiados:
            linhas.append(f"Copiados para o bid nas últimas 24h: {len(copiados)}")
            linhas += [f"• {b.get('novo_nome')} -> {b.get('destino_rotulo')}"
                       + (f" ({b.get('detalhe')})" if b.get("detalhe") else "") for b in copiados]
        if sem_destino:
            linhas.append(f"{VENDAS_BID}+ vendas e ROAS ≥ 1,0 sem conjunto de bid configurado para a conta/idioma (só relato):")
            linhas += [f"• {ad.nome} · {c.conta} · {c.idioma or 'sem idioma'} · {_vendas(ad.vendas)} · {_roas(ad)}"
                       for c, ad in sem_destino]
    pausas_lista = pausas or []
    p_aguardando = [p for p in pausas_lista if p.get("status") == "aguardando"]
    p_aceitas = [p for p in pausas_lista if p.get("status") in ("aceito", "executando")]
    p_feitas = [p for p in pausas_lista if p.get("status") == "pausado"
                and (ler_data(p.get("executado_em")) or agora) >= agora - timedelta(hours=24)]
    if p_aguardando or p_aceitas or p_feitas:
        linhas.append(f"\n*Pausas recomendadas (manual)* · decidir em {LINK_DA_TELA}")
        p_camps = [p for p in p_aguardando if p.get("tipo") == "pausar_campanha_120h"]
        p_conjs = [p for p in p_aguardando if p.get("tipo") == "pausar_conjunto_72h"]
        if p_camps:
            linhas.append(f"Campanhas 120h+ (ROAS pós-72h < 0,80): {len(p_camps)}")
            for p in p_camps:
                roas_txt = _roas_num(None if p.get("roas") is None else float(p["roas"]))
                linhas.append(f"• {p.get('alvo_nome')} · {int(round(_num(p.get('idade_h'))))}h · {roas_txt} pós-72h · gasto {_usd(_num(p.get('gasto')))}")
        if p_conjs:
            linhas.append(f"Conjuntos 72h+ (ROAS < 0,75): {len(p_conjs)}")
            for p in p_conjs:
                roas_txt = _roas_num(None if p.get("roas") is None else float(p["roas"]))
                linhas.append(f"• {p.get('alvo_nome')} · {int(round(_num(p.get('idade_h'))))}h · {roas_txt} · gasto {_usd(_num(p.get('gasto')))}")
        if p_aceitas:
            linhas.append(f"Aceitas, esperando pausa: {len(p_aceitas)}" + ("" if not simular else " (simulação ligada)"))
        if p_feitas:
            linhas.append(f"Pausados manualmente nas últimas 24h: {len(p_feitas)}")
            linhas += [f"• {p.get('alvo_nome')} ({'campanha 120h' if p.get('tipo') == 'pausar_campanha_120h' else 'conjunto 72h'})"
                       for p in p_feitas]
    apos_lista = aposentados or []
    a_aguardando = [a for a in apos_lista if a.get("status") == "aguardando"]
    a_aceitos = [a for a in apos_lista if a.get("status") in ("aceito", "executando")]
    a_feitos = [a for a in apos_lista if a.get("status") == "aposentado"
                and (ler_data(a.get("executado_em")) or agora) >= agora - timedelta(hours=24)]
    if a_aguardando or a_aceitos or a_feitos:
        linhas.append(f"\n*Aposentados da bid ({DIAS_APOSENTAR_BID}d sem venda · manual)* · decidir em {LINK_DA_TELA}")
        if a_aguardando:
            por_criativo: dict[str, list[dict]] = {}
            for a in a_aguardando:
                por_criativo.setdefault(a.get("origem_ad_id") or a.get("bid_ad_id") or "", []).append(a)
            linhas.append(f"Aguardando aprovação: {len(a_aguardando)} bid(s) ({len(por_criativo)} criativo(s))")
            for lista_c in por_criativo.values():
                a = lista_c[0]
                rotulos = ", ".join(sorted({str(x.get("bid_rotulo") or "?") for x in lista_c}))
                dias_max = max(_num(x.get("idade_bid_h")) for x in lista_c) / 24.0
                gasto_tot = sum(_num(x.get("gasto_bid")) for x in lista_c)
                linhas.append(f"• {a.get('origem_ad_nome')} · {dias_max:.0f}d sem venda · {rotulos} · gasto {_usd(gasto_tot)}")
        if a_aceitos:
            linhas.append(f"Aceitos, esperando envio p/ Aposentados: {len(a_aceitos)}" + ("" if not simular else " (simulação ligada)"))
        if a_feitos:
            linhas.append(f"Movidos para Aposentados nas últimas 24h: {len(a_feitos)}")
            linhas += [f"• {a.get('origem_ad_nome')} (saiu de {a.get('bid_rotulo')})" for a in a_feitos]
    lista = sorted((c for c in conjuntos if c.na_lista), key=lambda c: (-c.vendas, -(c.roas or 0)))
    if lista:
        linhas.append(f"\n*{VENDAS_LISTA}+ vendas com ROAS 1+*")
        linhas += [f"• {c.nome} · {c.conta} · {_vendas(c.vendas)} · {_roas(c)} · gasto {_usd(c.gasto)}" for c in lista]
    texto = "\n".join(linhas)
    if len(texto) > limite:
        texto = texto[:limite - 60].rsplit("\n", 1)[0] + f"\n… (lista completa em {LINK_DA_TELA})"
    return texto


def _vendas(v) -> str:
    n = _num(v)
    n_txt = str(int(n)) if n == int(n) else f"{n:.1f}"
    return f"{n_txt} venda" + ("" if n == 1 else "s")


# ── Meta ──────────────────────────────────────────────────────────────────────────────────────────

class MetaTestes:
    """O que a automação precisa da Graph API, por cima do cliente do upload (meta.Meta)."""

    def __init__(self, meta):
        self.meta = meta

    def _todas(self, caminho: str, params: dict) -> list[dict]:
        saida: list[dict] = []
        proxima = None
        while True:
            corpo = self.meta._pedir("GET", caminho, params=params, url_pronta=proxima)
            saida += corpo.get("data") or []
            proxima = (corpo.get("paging") or {}).get("next")
            if not proxima:
                return saida

    def campanhas(self, act: str, tag: str) -> list[dict]:
        linhas = self._todas(f"{act}/campaigns", {
            "fields": "id,name,status,effective_status", "limit": "200",
            "effective_status": json.dumps(["ACTIVE"]),
            "filtering": json.dumps([{"field": "name", "operator": "CONTAIN", "value": tag}])})
        return [c for c in linhas if tag.lower() in (c.get("name") or "").lower()]

    def _por_campanhas(self, act: str, borda: str, campos: str, ids: list[str], extra: dict | None = None) -> list[dict]:
        saida: list[dict] = []
        for i in range(0, len(ids), LOTE_IDS):
            filtro = [{"field": "campaign.id", "operator": "IN", "value": ids[i:i + LOTE_IDS]}]
            saida += self._todas(f"{act}/{borda}", {"fields": campos, "limit": "500",
                                                     "filtering": json.dumps(filtro), **(extra or {})})
        return saida

    def conjuntos(self, act: str, ids: list[str]) -> list[dict]:
        return self._por_campanhas(act, "adsets", "id,name,campaign_id,status,effective_status,created_time,"
                                                  "start_time,daily_min_spend_target", ids)

    def anuncios(self, act: str, ids: list[str]) -> list[dict]:
        return self._por_campanhas(act, "ads", "id,name,adset_id,status,effective_status", ids)

    def insights(self, act: str, ids: list[str]) -> list[dict]:
        return self._por_campanhas(act, "insights", "adset_id,spend,actions,action_values", ids,
                                   {"level": "adset", "date_preset": "maximum"})

    def insights_anuncios(self, act: str, ids: list[str]) -> list[dict]:
        return self._por_campanhas(act, "insights", "ad_id,adset_id,spend,actions,action_values", ids,
                                   {"level": "ad", "date_preset": "maximum"})

    def insights_campanhas(self, act: str, ids: list[str]) -> list[dict]:
        return self._por_campanhas(act, "insights", "campaign_id,spend,actions,action_values", ids,
                                   {"level": "campaign", "date_preset": "maximum"})

    def status_anuncios(self, act: str, ad_ids: list[str]) -> list[dict]:
        """Lê status e effective_status de uma lista de anúncios da conta (lotes de 50)."""
        conta = act if str(act).startswith("act_") else f"act_{act}"
        saida: list[dict] = []
        for i in range(0, len(ad_ids), LOTE_IDS):
            lote = ad_ids[i:i + LOTE_IDS]
            saida += self._todas(f"{conta}/ads", {
                "fields": "id,status,effective_status",
                "effective_status": json.dumps(list(STATUS_ADS_BID)),
                "filtering": json.dumps([{"field": "id", "operator": "IN", "value": lote}]),
                "limit": "500",
            })
        return saida

    def insights_diarios_anuncios(self, act: str, ad_ids: list[str], *,
                                  desde: str | None = None, ate: str | None = None) -> list[dict]:
        """Insights diários (time_increment=1) por ad_id, com métricas de vídeo, clique no link e vendas."""
        conta = act if str(act).startswith("act_") else f"act_{act}"
        saida: list[dict] = []
        for i in range(0, len(ad_ids), LOTE_IDS):
            lote = ad_ids[i:i + LOTE_IDS]
            params: dict[str, str] = {
                "level": "ad",
                "time_increment": "1",
                "fields": CAMPOS_INSIGHTS_BID,
                "filtering": json.dumps([
                    {"field": "ad.id", "operator": "IN", "value": lote},
                    {"field": "ad.effective_status", "operator": "IN", "value": list(STATUS_INSIGHTS_BID)},
                ]),
                "limit": "500",
            }
            if desde and ate:
                params["time_range"] = json.dumps({"since": desde, "until": ate})
            else:
                params["date_preset"] = "maximum"
            saida += self._todas(f"{conta}/insights", params)
        return saida

    def conjunto(self, adset_id: str) -> dict:
        return self.meta._pedir("GET", adset_id, params={
            "fields": "id,name,effective_status,daily_min_spend_target,campaign{name}"})

    def anuncio_completo(self, ad_id: str) -> dict:
        campos = (
            "id,name,account_id,conversion_domain,tracking_specs,"
            "creative{id,name,body,link_url,url_tags,object_story_spec,asset_feed_spec,"
            "degrees_of_freedom_spec,contextual_multi_ads,applink_treatment,"
            "branded_content_sponsor_page_id,authorization_category,use_page_actor_override}"
        )
        return self.meta._pedir("GET", ad_id, params={"fields": campos})

    def textos_no_conjunto(self, adset_id: str, nome: str) -> set[str]:
        """Textos principais dos anúncios com o mesmo nome já existentes no conjunto de destino."""
        campos = "name,creative{body,object_story_spec{video_data{message},link_data{message}},asset_feed_spec{bodies}}"
        try:
            ads = self._todas(f"{adset_id}/ads", {
                "fields": campos, "limit": "50",
                "filtering": json.dumps([{"field": "name", "operator": "EQUAL", "value": nome}]),
            })
        except ErroDaMeta:
            return set()
        textos: set[str] = set()
        for a in ads:
            cr = a.get("creative") or {}
            if cr.get("body"):
                textos.add(str(cr["body"]))
            oss = cr.get("object_story_spec") or {}
            for bloco in ("video_data", "link_data"):
                msg = (oss.get(bloco) or {}).get("message")
                if msg:
                    textos.add(str(msg))
            for b in (cr.get("asset_feed_spec") or {}).get("bodies") or []:
                if isinstance(b, dict) and b.get("text"):
                    textos.add(str(b["text"]))
        return textos

    def tirar_trava(self, adset_id: str) -> None:
        self.meta._pedir("POST", adset_id, data={"daily_min_spend_target": "0"})
        depois = self.meta._pedir("GET", adset_id, params={"fields": "daily_min_spend_target"})
        if int(_num(depois.get("daily_min_spend_target"))) > 0:
            raise ErroDaMeta(f"Meta: a trava continua em {depois.get('daily_min_spend_target')} centavos")

    def pausar(self, adset_id: str) -> None:
        self.meta._pedir("POST", adset_id, data={"status": "PAUSED"})

    def pausar_campanha(self, campaign_id: str) -> None:
        self.meta._pedir("POST", campaign_id, data={"status": "PAUSED"})

    def deletar_anuncio(self, ad_id: str) -> None:
        self.meta._pedir("POST", ad_id, data={"status": "DELETED"})

    def campanha(self, campaign_id: str) -> dict:
        return self.meta._pedir("GET", campaign_id, params={"fields": "id,name,status,effective_status"})

    def conjuntos_da_campanha(self, campaign_id: str) -> list[dict]:
        return self._todas(f"{campaign_id}/adsets", {
            "fields": "id,name,status,effective_status,created_time",
            "effective_status": json.dumps(["ACTIVE"]),
            "limit": "200",
        })

    def contar_anuncios_ativos_no_conjunto(self, adset_id: str) -> int:
        ads = self._todas(f"{adset_id}/ads", {
            "fields": "id",
            "effective_status": json.dumps(sorted(STATUS_CONTAM_LIMITE_APOSENTADOS)),
            "limit": "500",
        })
        return len(ads)

    def anuncio_existente_na_campanha(self, campaign_id: str, nome: str) -> dict | None:
        """Procura anúncio ativo/em análise com o mesmo nome na campanha (evita duplicar em Aposentados)."""
        try:
            ads = self._todas(f"{campaign_id}/ads", {
                "fields": "id,name,adset_id,adset{name},status,effective_status",
                "effective_status": json.dumps(sorted(STATUS_CONTAM_LIMITE_APOSENTADOS)),
                "filtering": json.dumps([{"field": "name", "operator": "EQUAL", "value": nome}]),
                "limit": "10",
            })
        except ErroDaMeta:
            return None
        if not ads:
            return None
        a = ads[0]
        return {
            "id": str(a["id"]),
            "adset_id": str(a.get("adset_id") or ""),
            "adset_name": (a.get("adset") or {}).get("name"),
        }

    def clonar_conjunto(self, adset_id: str, campaign_id: str, novo_nome: str) -> str:
        """Duplica a configuração de um conjunto (sem copiar anúncios) para abrir novo lote de 50."""
        rc = self.meta._pedir("POST", f"{adset_id}/copies", data={
            "campaign_id": campaign_id,
            "status_option": "ACTIVE",
            "deep_copy": "false",
        })
        novo_id = rc.get("copied_adset_id") or rc.get("id")
        if not novo_id:
            raise ErroDaMeta(f"Meta: a cópia do conjunto {adset_id} não devolveu id ({rc})")
        self.renomear_conjunto(str(novo_id), novo_nome)
        return str(novo_id)

    def renomear_conjunto(self, adset_id: str, nome: str) -> None:
        self.meta._pedir("POST", adset_id, data={"name": nome})

    def criar_anuncio_no_bid(self, account_id: str, destino: str, nome: str, payload_criativo: dict, *,
                             tracking_specs: list[dict] | None = None,
                             conversion_domain: str | None = None) -> str:
        act = account_id if str(account_id).startswith("act_") else f"act_{account_id}"
        dados_cr = {k: json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else (
                    "true" if v is True else "false" if v is False else str(v))
                    for k, v in payload_criativo.items() if v is not None}
        rc = self.meta._pedir("POST", f"{act}/adcreatives", data=dados_cr)
        creative_id = rc.get("id")
        if not creative_id:
            raise ErroDaMeta(f"Meta: a criação do criativo não devolveu id ({rc})")
        dados_ad: dict[str, str] = {
            "adset_id": destino,
            "name": nome,
            "creative": json.dumps({"creative_id": str(creative_id)}),
            "status": "ACTIVE",
        }
        tracking = _filtrar_tracking_specs(tracking_specs)
        if tracking:
            dados_ad["tracking_specs"] = json.dumps(tracking, ensure_ascii=False)
        if conversion_domain:
            dados_ad["conversion_domain"] = conversion_domain
        ra = self.meta._pedir("POST", f"{act}/ads", data=dados_ad)
        novo = ra.get("id")
        if not novo:
            raise ErroDaMeta(f"Meta: a criação do anúncio no bid não devolveu id ({ra})")
        return str(novo)


# ── A automação ───────────────────────────────────────────────────────────────────────────────────

@dataclass
class Rodada:
    conjuntos: list[Conjunto] = field(default_factory=list)
    campanhas: list[Campanha] = field(default_factory=list)
    contas_lidas: set[str] = field(default_factory=set)
    acoes: list[dict] = field(default_factory=list)
    propostas_novas: int = 0
    pausas_novas: int = 0
    aposentados_novos: int = 0
    sem_destino: list[tuple[Conjunto, Anuncio]] = field(default_factory=list)
    bids_medidos: int = 0
    adiadas: int = 0
    erros: list[str] = field(default_factory=list)

    def texto(self) -> str:
        medidos = f", {self.bids_medidos} bid(s) medido(s)" if self.bids_medidos else ""
        pausas = f", {self.pausas_novas} pausa(s) recomendada(s)" if self.pausas_novas else ""
        apos = f", {self.aposentados_novos} aposentadoria(s) recomendada(s)" if self.aposentados_novos else ""
        return (f"{len(self.conjuntos)} conjunto(s), {len(self.acoes)} ação(ões), {self.propostas_novas} proposta(s) "
                f"de bid nova(s){pausas}{apos}{medidos}, {self.adiadas} adiada(s) pelo teto, {len(self.erros)} erro(s)")


class AutomacaoTestes:
    def __init__(self, meta: MetaTestes, painel, clickup, contas: dict[str, str], *,
                 bids: dict[str, dict[str, list[tuple[str, str]]]] | None = None,
                 aposentados: dict[str, dict[str, str]] | None = None, tag: str = TAG_PADRAO,
                 simular: bool = True, executar_bids: bool | None = None, max_acoes: int = 30,
                 intervalo_s: float = 3600, grupo: str = GRUPO_PADRAO,
                 agora: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 relogio: Callable[[], float] = time.monotonic):
        self.meta, self.painel, self.clickup, self.contas = meta, painel, clickup, contas
        self.bids = BIDS_PADRAO if bids is None else bids
        self.aposentados = APOSENTADOS_PADRAO if aposentados is None else aposentados
        self.tag, self.simular = tag, simular
        self.executar_bids = (not simular) if executar_bids is None else executar_bids
        self.max_acoes, self.intervalo_s, self.grupo = max_acoes, intervalo_s, grupo
        self._agora, self._relogio = agora, relogio
        self._proxima_analise = relogio() + ATRASO_INICIAL_S
        self._proxima_execucao = relogio() + ATRASO_INICIAL_S
        self._ultima: Rodada | None = None

    ligada = True

    # --- leitura ---

    def ler_conjuntos(self, rodada: Rodada) -> list[Conjunto]:
        saida: list[Conjunto] = []
        for conta, act in sorted(self.contas.items()):
            try:
                campanhas = self.meta.campanhas(act, self.tag)
                if not campanhas:
                    rodada.contas_lidas.add(conta)
                    continue
                ids = [str(c["id"]) for c in campanhas]
                nomes = {str(c["id"]): c.get("name") or "" for c in campanhas}
                meta_camps = {str(c["id"]): c for c in campanhas}
                conjuntos = self.meta.conjuntos(act, ids)
                anuncios = self.meta.anuncios(act, ids)
                numeros = {str(i.get("adset_id")): i for i in self.meta.insights(act, ids)}
                numeros_ad = {str(i.get("ad_id")): i for i in self.meta.insights_anuncios(act, ids)}
                numeros_camp = {str(i.get("campaign_id")): i for i in self.meta.insights_campanhas(act, ids)}
            except (LimiteDaMeta, ErroDaMeta) as e:
                rodada.erros.append(f"{conta}: {e}")
                log.warning("tstauto: %s ficou para a próxima: %s", conta, e)
                continue
            rodada.contas_lidas.add(conta)
            por_conjunto: dict[str, list[dict]] = {}
            for a in anuncios:
                por_conjunto.setdefault(str(a.get("adset_id")), []).append(a)
            da_conta: list[Conjunto] = []
            for s in conjuntos:
                criado = inicio_do_conjunto(s)
                if criado is None or s.get("effective_status") in ("DELETED", "ARCHIVED"):
                    continue
                sid = str(s["id"])
                camp = nomes.get(str(s.get("campaign_id")), "")
                ads = por_conjunto.get(sid, [])
                idioma = _idioma(camp, s.get("name") or "", [a.get("name") or "" for a in ads])
                n = numeros.get(sid, {})
                ads_do_conjunto: list[Anuncio] = []
                for a in ads:
                    if a.get("effective_status") in ("DELETED", "ARCHIVED"):
                        continue
                    aid = str(a["id"])
                    na = numeros_ad.get(aid, {})
                    ads_do_conjunto.append(Anuncio(
                        ad_id=aid, nome=a.get("name") or aid, status=a.get("status") or "",
                        efetivo=a.get("effective_status") or "", vendas=compras(na.get("actions")),
                        valor=compras(na.get("action_values")), gasto=_num(na.get("spend")),
                    ))
                da_conta.append(Conjunto(
                    adset_id=sid, nome=s.get("name") or sid, conta=conta, campanha_id=str(s.get("campaign_id")),
                    campanha_nome=camp, idioma=idioma, criado_em=criado, status=s.get("status") or "",
                    efetivo=s.get("effective_status") or "", trava_centavos=int(_num(s.get("daily_min_spend_target"))),
                    vendas=compras(n.get("actions")), valor=compras(n.get("action_values")), gasto=_num(n.get("spend")),
                    anuncios=ads_do_conjunto))
            saida.extend(da_conta)
            por_campanha: dict[str, list[Conjunto]] = {}
            for c in da_conta:
                por_campanha.setdefault(c.campanha_id, []).append(c)
            for cid, lista_c in por_campanha.items():
                mc = meta_camps.get(cid, {})
                nc = numeros_camp.get(cid)
                if nc is not None:
                    v_tot = compras(nc.get("actions"))
                    val_tot = compras(nc.get("action_values"))
                    g_tot = _num(nc.get("spend"))
                else:
                    v_tot = sum(c.vendas for c in lista_c)
                    val_tot = sum(c.valor for c in lista_c)
                    g_tot = sum(c.gasto for c in lista_c)
                camp_nome = mc.get("name") or lista_c[0].campanha_nome
                idioma_c = _idioma(camp_nome, "", [c.nome for c in lista_c]) or next(
                    (c.idioma for c in lista_c if c.idioma), None
                )
                rodada.campanhas.append(Campanha(
                    campanha_id=cid,
                    nome=camp_nome,
                    conta=conta,
                    idioma=idioma_c,
                    inicio_em=min(c.criado_em for c in lista_c),
                    status=mc.get("status") or "ACTIVE",
                    efetivo=mc.get("effective_status") or "ACTIVE",
                    conjuntos_total=len(lista_c),
                    conjuntos_ativos=sum(1 for c in lista_c if c.ativo),
                    vendas_total=v_tot,
                    valor_total=val_tot,
                    gasto_total=g_tot,
                ))
        return saida

    # --- ações ---

    def _aplicar_acoes(self, conjuntos: list[Conjunto], agora: datetime, rodada: Rodada) -> None:
        feitas = self.painel.acoes_feitas(self.simular)
        for c in conjuntos:
            acao = acao_do_conjunto(c, agora)
            if not acao or (c.adset_id, acao) in feitas:
                continue
            if len(rodada.acoes) >= self.max_acoes:
                rodada.adiadas += 1
                continue
            erro = None
            if self.simular:
                log.info("tstauto: SIMULAÇÃO: %s em '%s' (%s, %.0fh, %s)", acao, c.nome, c.conta, c.idade_h(agora),
                         _vendas(c.vendas))
            else:
                try:
                    if acao == "pausar_48h":
                        self.meta.pausar(c.adset_id)
                        c.status = "PAUSED"
                    else:
                        self.meta.tirar_trava(c.adset_id)
                        c.trava_centavos = 0
                    log.info("tstauto: %s em '%s' (%s)", acao, c.nome, c.conta)
                except ErroDaMeta as e:
                    erro = str(e)[:500]
                    rodada.erros.append(f"{c.nome}: {erro}")
                    log.warning("tstauto: %s em '%s' falhou: %s", acao, c.nome, e)
            linha = {"adset_id": c.adset_id, "acao": acao, "simulado": self.simular, "conta": c.conta,
                     "campanha_nome": c.campanha_nome, "adset_nome": c.nome, "idade_h": round(c.idade_h(agora), 1),
                     "vendas": c.vendas, "valor": round(c.valor, 2), "gasto": round(c.gasto, 2),
                     "roas": None if c.roas is None else round(c.roas, 4), "erro": erro, "feito_em": agora.isoformat()}
            if erro is None:  # com erro, tenta de novo na próxima rodada (fica só no relatório desta)
                self.painel.gravar_acao(linha)
            rodada.acoes.append(linha)

    # --- bid ---

    def _destinos(self, c: Conjunto) -> list[tuple[str, str]]:
        return list((self.bids.get(c.conta) or {}).get((c.idioma or "").upper()) or [])

    def _propor_bids(self, conjuntos: list[Conjunto], agora: datetime, rodada: Rodada) -> None:
        # Atualiza as métricas dos anúncios aguardando aprovação; se cair abaixo do crivo (6+ vendas e ROAS >= 1,0)
        # ou o anúncio/campanha deixar de estar ativo, retira da fila sem mexer nas já decididas.
        aguardando_bids = self.painel.bids_aguardando()
        if aguardando_bids:
            ads_por_id = {ad.ad_id: ad for c in conjuntos for ad in c.anuncios}
            for ad_id, conta in aguardando_bids.items():
                if conta and conta not in rodada.contas_lidas:
                    continue
                ad = ads_por_id.get(ad_id)
                if ad is not None and ad.ativo and ad.bom_para_bid:
                    self.painel.atualizar_bids_aguardando(ad.ad_id, _numeros_do_anuncio(ad, agora))
                elif ad is not None or (conta and conta in rodada.contas_lidas):
                    self.painel.remover_bids_aguardando(ad_id)
                    if ad is not None:
                        log.info("tstauto: propostas aguardando removidas de '%s' (%s, %s, %s/%s)",
                                 ad.nome, _vendas(ad.vendas), _roas(ad), ad.status, ad.efetivo)
                    else:
                        log.info("tstauto: propostas aguardando removidas do anúncio %s (campanha/anúncio inativo)", ad_id)

        # Só os anúncios ativos que bateram 6+ vendas e ROAS >= 1,0 vão para o bid — nunca o conjunto inteiro.
        candidatos = [(c, ad) for c in conjuntos for ad in c.anuncios_para_bid]
        if not candidatos:
            return
        existentes = self.painel.bids_por_origem([ad.ad_id for _, ad in candidatos])
        info_destino: dict[str, dict] = {}
        novas: list[dict] = []
        for c, ad in candidatos:
            destinos = self._destinos(c)
            if not destinos:
                rodada.sem_destino.append((c, ad))
                continue
            numeros = _numeros_do_anuncio(ad, agora)
            for rotulo, destino in destinos:
                if (ad.ad_id, destino) in existentes:
                    continue
                if destino not in info_destino:
                    try:
                        info_destino[destino] = self.meta.conjunto(destino)
                    except ErroDaMeta as e:
                        info_destino[destino] = {"erro": str(e)}
                d = info_destino[destino]
                novas.append({**numeros, "conta": c.conta, "idioma": c.idioma, "origem_ad_id": ad.ad_id,
                              "origem_ad_nome": ad.nome, "origem_adset_id": c.adset_id,
                              "origem_adset_nome": c.nome, "origem_campanha_nome": c.campanha_nome,
                              "destino_rotulo": rotulo, "destino_adset_id": destino,
                              "destino_nome": d.get("name"),
                              "destino_campanha_nome": (d.get("campaign") or {}).get("name"),
                              "status": "aguardando", "criado_em": agora.isoformat()})
        if novas:
            self.painel.gravar_bids(novas)
            rodada.propostas_novas = len(novas)
            log.info("tstauto: %d proposta(s) de bid nova(s), esperando aprovação na dash", len(novas))

    def _marcar_conjunto_com_bid(self, adset_id: str | None, nome_fallback: str | None,
                                 ja_marcados: set[str]) -> str | None:
        """Acrescenta ` BYD` ao nome do conjunto original na Meta após subir um anúncio para o bid."""
        if not adset_id or adset_id in ja_marcados:
            return None
        try:
            info = self.meta.conjunto(adset_id)
            if info.get("effective_status") == "DELETED":
                ja_marcados.add(adset_id)
                return None
            nome_atual = (info.get("name") or nome_fallback or "").strip()
            novo_nome = nome_conjunto_com_bid(nome_atual)
            if not novo_nome or novo_nome == nome_atual:
                ja_marcados.add(adset_id)
                return None
            self.meta.renomear_conjunto(adset_id, novo_nome)
        except ErroDaMeta as e:
            log.warning("tstauto: anúncio subiu para o bid, mas não consegui renomear o conjunto original '%s' (%s): %s",
                        nome_fallback or adset_id, adset_id, e)
            return None
        ja_marcados.add(adset_id)
        log.info("tstauto: conjunto original '%s' renomeado para '%s' (%s)", nome_atual, novo_nome, adset_id)
        try:
            self.painel.atualizar_nome_conjunto(adset_id, novo_nome)
        except ErroDoSupabase as e:
            log.warning("tstauto: conjunto '%s' renomeado na Meta, mas falhou ao atualizar tstauto_conjuntos: %s",
                        adset_id, e)
        return novo_nome

    def executar_aceitos(self) -> int:
        """Cria no bid o que foi aceito na dash (texto principal variado + link da campanha). Na simulação, só log."""
        aceitos = self.painel.bids_aceitos()
        if not aceitos:
            return 0
        if not self.executar_bids:
            for b in aceitos:
                link = extrair_link_da_campanha(b.get("destino_campanha_nome"))
                log.info("tstauto: SIMULAÇÃO: copiaria '%s' para %s (%s)%s e renomearia o conjunto original para '%s'",
                         b.get("origem_ad_nome"), b.get("destino_rotulo"), b.get("destino_adset_id"),
                         f" com link {link}" if link else "", nome_conjunto_com_bid(b.get("origem_adset_nome")))
            return 0
        feitos = 0
        conjuntos_marcados: set[str] = set()
        for b in aceitos:
            if not self.painel.pegar_bid(b["id"]):
                continue  # outra instância pegou
            agora = self._agora()
            try:
                # Lê o conjunto destino ao vivo: se trocarem o link no nome da campanha na Meta, já pega o novo.
                try:
                    info_dest = self.meta.conjunto(b["destino_adset_id"])
                    campanha_destino = (info_dest.get("campaign") or {}).get("name") or b.get("destino_campanha_nome")
                except ErroDaMeta:
                    campanha_destino = b.get("destino_campanha_nome")
                link_destino = extrair_link_da_campanha(campanha_destino)

                ad_orig = self.meta.anuncio_completo(b["origem_ad_id"])
                nome = (b.get("origem_ad_nome") or ad_orig.get("name") or "").strip()
                account_id = ad_orig.get("account_id") or self.contas.get(b.get("conta") or "")
                if not account_id:
                    raise ErroDaMeta(f"Meta: não encontrei a conta do anúncio {b['origem_ad_id']}")
                textos_usados = self.meta.textos_no_conjunto(b["destino_adset_id"], nome)
                variacoes_usadas = self.painel.variacoes_ja_usadas(b["origem_ad_id"])
                payload_cr, rotulo = montar_criativo_para_bid(
                    ad_orig.get("creative") or {}, nome_anuncio=nome, textos_usados=textos_usados,
                    variacoes_usadas=variacoes_usadas, link_destino=link_destino,
                )
                dominio = (urlparse(link_destino).hostname if link_destino else None) or ad_orig.get("conversion_domain")
                novo = self.meta.criar_anuncio_no_bid(
                    str(account_id), b["destino_adset_id"], nome, payload_cr,
                    tracking_specs=ad_orig.get("tracking_specs"), conversion_domain=dominio,
                )
                detalhe = f"texto: {rotulo}" + (f" · link: {link_destino}" if link_destino else "")
                self.painel.fechar_bid(b["id"], {
                    "status": "copiado", "novo_ad_id": novo, "novo_nome": nome,
                    "destino_campanha_nome": campanha_destino,
                    "executado_em": agora.isoformat(), "detalhe": detalhe,
                })
                log.info("tstauto: '%s' criado em %s (%s · %s)", nome, b.get("destino_rotulo"), detalhe, novo)
                feitos += 1
                self._marcar_conjunto_com_bid(b.get("origem_adset_id"), b.get("origem_adset_nome"), conjuntos_marcados)
            except (ErroDaMeta, ErroDoSupabase) as e:
                log.warning("tstauto: cópia de '%s' para %s falhou: %s", b.get("origem_ad_nome"),
                            b.get("destino_rotulo"), e)
                self.painel.fechar_bid(b["id"], {"status": "erro", "detalhe": str(e)[:500],
                                                 "executado_em": agora.isoformat()})
        return feitos

    # --- campanhas 72h->120h e pausas manuais ---

    def _atualizar_campanhas(self, rodada: Rodada, agora: datetime) -> bool:
        """Persiste as campanhas tstauto e captura o marco de 72h uma única vez por campanha."""
        try:
            salvas = self.painel.campanhas_salvas()
        except ErroDoSupabase as e:
            if _erro_falta_migration_pausas(e):
                log.warning("tstauto: pausas 72h/120h ignoradas (migration 20261204150000 pendente): %s", e)
                return False
            raise
        por_id = {str(r["campanha_id"]): r for r in salvas}
        ativas_agora = {camp.campanha_id for camp in rodada.campanhas}

        for camp in rodada.campanhas:
            camp.conjuntos_ativos = sum(1 for c in rodada.conjuntos if c.campanha_id == camp.campanha_id and c.ativo)
            prev = por_id.get(camp.campanha_id)
            if prev and prev.get("base_72h_em"):
                camp.base_72h_em = ler_data(prev.get("base_72h_em"))
                camp.base_72h_vendas = _num(prev.get("base_72h_vendas"))
                camp.base_72h_valor = _num(prev.get("base_72h_valor"))
                camp.base_72h_gasto = _num(prev.get("base_72h_gasto"))
            elif camp.idade_h(agora) >= HORAS_INICIO_SOMA_CAMPANHA:
                camp.base_72h_em = agora
                camp.base_72h_vendas = camp.vendas_total
                camp.base_72h_valor = camp.valor_total
                camp.base_72h_gasto = camp.gasto_total
                log.info("tstauto: marco 72h registrado para '%s' (%s, %.1fh, gasto=%s, %s)",
                         camp.nome, camp.conta, camp.idade_h(agora), _usd(camp.gasto_total), _roas_num(camp.roas_total))

        try:
            if rodada.campanhas:
                self.painel.gravar_campanhas([_linha_da_campanha(camp, agora) for camp in rodada.campanhas])
            for cid, prev in por_id.items():
                if (cid not in ativas_agora
                        and prev.get("conta") in rodada.contas_lidas
                        and prev.get("status") == "ACTIVE"):
                    self.painel.marcar_campanha_inativa(cid, agora)
        except ErroDoSupabase as e:
            if _erro_falta_migration_pausas(e):
                log.warning("tstauto: gravação de campanhas 72h/120h ignorada (migration pendente): %s", e)
                return False
            raise
        return True

    def _propor_pausas(self, rodada: Rodada, agora: datetime) -> None:
        """Propõe pausas manuais (conjunto 72h+ ROAS < 0,75; campanha 120h+ ROAS pós-72h < 0,80) e limpa se recuperar."""
        try:
            aguardando = self.painel.pausas_aguardando()
        except ErroDoSupabase as e:
            if _erro_falta_migration_pausas(e):
                log.warning("tstauto: propostas de pausa ignoradas (migration pendente): %s", e)
                return
            raise

        conj_por_id = {c.adset_id: c for c in rodada.conjuntos}
        camp_por_id = {camp.campanha_id: camp for camp in rodada.campanhas}

        for p in aguardando:
            if p.get("conta") not in rodada.contas_lidas:
                continue
            tipo = p.get("tipo")
            alvo_id = str(p.get("alvo_id") or "")
            if tipo == "pausar_conjunto_72h":
                c = conj_por_id.get(alvo_id)
                if c is not None and c.precisa_pausa_72h(agora):
                    self.painel.atualizar_pausa_aguardando(p["id"], _numeros_pausa_conjunto(c, agora))
                else:
                    self.painel.remover_pausa_aguardando(p["id"])
                    log.info("tstauto: recomendação de pausa 72h removida do conjunto %s (%s)",
                             p.get("alvo_nome") or alvo_id,
                             "inativo/pausado" if c is None or not c.ativo else _roas(c))
            elif tipo == "pausar_campanha_120h":
                camp = camp_por_id.get(alvo_id)
                if camp is not None and camp.precisa_pausa_120h(agora):
                    self.painel.atualizar_pausa_aguardando(p["id"], _numeros_pausa_campanha(camp, agora))
                else:
                    self.painel.remover_pausa_aguardando(p["id"])
                    log.info("tstauto: recomendação de pausa 120h removida da campanha %s (%s)",
                             p.get("alvo_nome") or alvo_id,
                             "inativa/pausada" if camp is None or not camp.ativa else _roas_num(camp.roas_pos_72h))

        cand_conj = [c for c in rodada.conjuntos if c.precisa_pausa_72h(agora)]
        cand_camp = [camp for camp in rodada.campanhas if camp.precisa_pausa_120h(agora)]
        if not cand_conj and not cand_camp:
            return
        alvos = [c.adset_id for c in cand_conj] + [camp.campanha_id for camp in cand_camp]
        existentes = self.painel.pausas_existentes(alvos)
        novas: list[dict] = []
        for c in cand_conj:
            if ("pausar_conjunto_72h", c.adset_id) in existentes:
                continue
            novas.append({
                "tipo": "pausar_conjunto_72h",
                "alvo_id": c.adset_id,
                "conta": c.conta,
                "idioma": c.idioma,
                "campanha_id": c.campanha_id,
                "status": "aguardando",
                "criado_em": agora.isoformat(),
                **_numeros_pausa_conjunto(c, agora),
            })
        for camp in cand_camp:
            if ("pausar_campanha_120h", camp.campanha_id) in existentes:
                continue
            novas.append({
                "tipo": "pausar_campanha_120h",
                "alvo_id": camp.campanha_id,
                "conta": camp.conta,
                "idioma": camp.idioma,
                "campanha_id": camp.campanha_id,
                "status": "aguardando",
                "criado_em": agora.isoformat(),
                **_numeros_pausa_campanha(camp, agora),
            })
        if novas:
            self.painel.gravar_pausas(novas)
            rodada.pausas_novas = len(novas)
            log.info("tstauto: %d recomendação(ões) de pausa nova(s), esperando aprovação na dash", len(novas))

    def executar_pausas_aceitas(self) -> int:
        """Pausa na Meta os conjuntos 72h e campanhas 120h aprovados manualmente na dash."""
        try:
            aceitas = self.painel.pausas_aceitas()
        except ErroDoSupabase as e:
            if _erro_falta_migration_pausas(e):
                return 0
            raise
        if not aceitas:
            return 0
        if self.simular:
            for p in aceitas:
                log.info("tstauto: SIMULAÇÃO: pausaria %s '%s' (%s)",
                         p.get("tipo"), p.get("alvo_nome"), p.get("alvo_id"))
            return 0
        feitos = 0
        for p in aceitas:
            if not self.painel.pegar_pausa(p["id"]):
                continue
            agora = self._agora()
            tipo = p.get("tipo")
            alvo_id = str(p.get("alvo_id") or "")
            try:
                if tipo == "pausar_conjunto_72h":
                    self.meta.pausar(alvo_id)
                    detalhe = "Conjunto pausado na Meta"
                elif tipo == "pausar_campanha_120h":
                    self.meta.pausar_campanha(alvo_id)
                    detalhe = "Campanha tstauto pausada na Meta"
                else:
                    raise ErroDaMeta(f"Tipo de pausa desconhecido: {tipo}")
                self.painel.fechar_pausa(p["id"], {
                    "status": "pausado",
                    "executado_em": agora.isoformat(),
                    "detalhe": detalhe,
                })
                log.info("tstauto: %s executada em '%s' (%s)", tipo, p.get("alvo_nome"), alvo_id)
                feitos += 1
                try:
                    if tipo == "pausar_conjunto_72h":
                        self.painel.marcar_conjunto_pausado(alvo_id)
                    elif tipo == "pausar_campanha_120h":
                        self.painel.marcar_campanha_inativa(alvo_id, agora)
                        self.painel.marcar_conjuntos_campanha_pausada(alvo_id)
                        self.painel.remover_pausas_aguardando_da_campanha(alvo_id)
                except ErroDoSupabase as e:
                    log.warning("tstauto: pausa %s feita na Meta, mas falhou ao atualizar espelho local: %s", alvo_id, e)
            except (ErroDaMeta, ErroDoSupabase) as e:
                log.warning("tstauto: pausa %s em '%s' falhou: %s", tipo, p.get("alvo_nome"), e)
                self.painel.fechar_pausa(p["id"], {
                    "status": "erro",
                    "detalhe": str(e)[:500],
                    "executado_em": agora.isoformat(),
                })
        return feitos

    # --- relatório ---

    def _relatorio(self, rodada: Rodada, agora: datetime) -> None:
        local = agora.astimezone(BRT)
        if local.hour < HORA_DO_RELATORIO or self.painel.relatorio_enviado(local.date()):
            return
        desde = agora - timedelta(hours=24)
        try:
            pausas = self.painel.pausas_recentes(desde)
        except ErroDoSupabase as e:
            if _erro_falta_migration_pausas(e):
                pausas = []
            else:
                raise
        try:
            aposentados = self.painel.aposentados_recentes(desde)
        except ErroDoSupabase as e:
            if _erro_falta_migration_aposentados(e):
                aposentados = []
            else:
                raise
        texto = texto_do_relatorio(agora, rodada.conjuntos, self.painel.acoes_desde(desde, self.simular),
                                   self.painel.bids_recentes(desde), simular=self.simular,
                                   executar_bids=self.executar_bids, sem_destino=rodada.sem_destino,
                                   pausas=pausas, aposentados=aposentados)
        fila, erro = None, None
        try:
            fila = self.clickup.avisar_grupo(self.grupo, texto, f"tstauto-relatorio-{local.date().isoformat()}")
        except ErroDoSupabase as e:
            erro = str(e)[:500]
            log.warning("tstauto: relatório do dia não foi para o grupo: %s", e)
        self.painel.gravar_relatorio(local.date(), texto, fila, erro)
        if erro is None:
            log.info("tstauto: relatório do dia na fila do WhatsApp (%s)", fila)

    def _atualizar_metricas_bids(self, agora: datetime, rodada: Rodada) -> tuple[list[dict], dict[str, tuple[str, str]], set[str]]:
        """Lê na Meta o status atual e os insights diários dos anúncios já copiados para o bid."""
        try:
            copiados = self.painel.bids_copiados()
        except ErroDoSupabase as e:
            if _erro_falta_migration_bids(e):
                log.warning("tstauto: métricas das bids ignoradas (migration 20261202140000 pendente): %s", e)
                return [], {}, set()
            raise
        if not copiados:
            return [], {}, set()
        por_conta: dict[str, list[dict]] = {}
        for b in copiados:
            ad_id = str(b.get("novo_ad_id") or "").strip()
            conta = b.get("conta")
            if ad_id and conta in self.contas:
                por_conta.setdefault(conta, []).append(b)
        if not por_conta:
            return copiados, {}, set()

        desde = (agora - timedelta(days=DIAS_JANELA_RECENTE_BID)).date().isoformat()
        ate = (agora + timedelta(days=1)).date().isoformat()
        agora_iso = agora.isoformat()
        linhas_diarias: dict[tuple[str, str], dict] = {}
        atualizacoes_status: list[dict] = []
        status_global: dict[str, tuple[str, str]] = {}
        contas_lidas_bids: set[str] = set()

        for conta, lista in sorted(por_conta.items()):
            act = self.contas[conta]
            ad_ids = list(dict.fromkeys(str(b["novo_ad_id"]).strip() for b in lista))
            try:
                ads_meta = self.meta.status_anuncios(act, ad_ids)
                status_por_id = {
                    str(a["id"]): (a.get("status") or "", a.get("effective_status") or "")
                    for a in ads_meta if a.get("id")
                }
                ids_max: list[str] = []
                ids_rec: list[str] = []
                for b in lista:
                    ad_id = str(b["novo_ad_id"]).strip()
                    st, ef = status_por_id.get(ad_id, ("DELETED", "DELETED"))
                    modo = _modo_leitura_bid(b, ef, agora)
                    if modo == "maximum":
                        ids_max.append(ad_id)
                    elif modo == "recente":
                        ids_rec.append(ad_id)
                bruto: list[dict] = []
                if ids_max:
                    bruto += self.meta.insights_diarios_anuncios(act, list(dict.fromkeys(ids_max)))
                if ids_rec:
                    bruto += self.meta.insights_diarios_anuncios(
                        act, list(dict.fromkeys(ids_rec)), desde=desde, ate=ate,
                    )
            except (LimiteDaMeta, ErroDaMeta) as e:
                rodada.erros.append(f"{conta} (bids): {e}")
                log.warning("tstauto: métricas das bids em %s ficaram para a próxima: %s", conta, e)
                continue

            contas_lidas_bids.add(conta)
            for row in bruto:
                linha = linha_diaria_do_bid(row, agora)
                if linha:
                    linhas_diarias[(linha["ad_id"], linha["dia"])] = linha
            for ad_id in ad_ids:
                st, ef = status_por_id.get(ad_id, ("DELETED", "DELETED"))
                status_global[ad_id] = (st, ef)
                atualizacoes_status.append({
                    "novo_ad_id": ad_id,
                    "bid_status": st,
                    "bid_efetivo": ef,
                    "bid_visto_em": agora_iso,
                })
            rodada.bids_medidos += len(ad_ids)

        try:
            if linhas_diarias:
                self.painel.gravar_bids_diario(list(linhas_diarias.values()))
            if atualizacoes_status:
                self.painel.atualizar_status_bids(atualizacoes_status)
        except ErroDoSupabase as e:
            if _erro_falta_migration_bids(e):
                log.warning("tstauto: gravação de métricas das bids ignorada (migration pendente): %s", e)
                return copiados, {}, set()
            raise
        return copiados, status_global, contas_lidas_bids

    # --- aposentados da bid (7 dias sem venda · aprovação manual) ---

    def _campanha_aposentados(self, conta: str | None, idioma: str | None) -> str | None:
        if not conta or not idioma:
            return None
        return (self.aposentados.get(conta) or {}).get(idioma.upper())

    def _propor_aposentados(self, copiados: list[dict], status_global: dict[str, tuple[str, str]],
                            contas_lidas_bids: set[str], agora: datetime, rodada: Rodada) -> None:
        """Propõe aposentar anúncios copiados pelo tstauto que completaram 7+ dias na bid sem vendas."""
        if not contas_lidas_bids:
            return
        try:
            aguardando_atual = self.painel.aposentados_aguardando()
        except ErroDoSupabase as e:
            if _erro_falta_migration_aposentados(e):
                log.warning("tstauto: aposentadoria de bids ignorada (migration 20261207150000 pendente): %s", e)
                return
            raise

        elegiveis_brutos: list[tuple[dict, str, datetime, float, str]] = []
        ad_ids_candidatos: list[str] = []
        for b in copiados:
            conta = b.get("conta")
            if conta not in contas_lidas_bids:
                continue
            bid_ad_id = str(b.get("novo_ad_id") or "").strip()
            if not bid_ad_id:
                continue
            st, ef = status_global.get(bid_ad_id, ("DELETED", "DELETED"))
            if not _bid_ativo_na_meta(st, ef):
                continue
            copiado_em = ler_data(b.get("executado_em"))
            if copiado_em is None:
                continue
            idade_h = (agora - copiado_em).total_seconds() / 3600.0
            if idade_h < HORAS_APOSENTAR_BID:
                continue
            dest_camp_id = self._campanha_aposentados(conta, b.get("idioma"))
            if not dest_camp_id:
                continue
            elegiveis_brutos.append((b, bid_ad_id, copiado_em, idade_h, dest_camp_id))
            ad_ids_candidatos.append(bid_ad_id)

        totais = self.painel.totais_bids_diario(list(dict.fromkeys(ad_ids_candidatos))) if ad_ids_candidatos else {}
        nomes_camp_apos: dict[str, str | None] = {}
        elegiveis: dict[str, dict] = {}
        for b, bid_ad_id, copiado_em, idade_h, dest_camp_id in elegiveis_brutos:
            tot = totais.get(bid_ad_id) or {"gasto": 0.0, "impressoes": 0, "cliques": 0, "vendas": 0.0}
            if _num(tot.get("vendas")) > 0:
                continue
            if dest_camp_id not in nomes_camp_apos:
                try:
                    nomes_camp_apos[dest_camp_id] = (self.meta.campanha(dest_camp_id).get("name") or "").strip() or None
                except ErroDaMeta:
                    nomes_camp_apos[dest_camp_id] = None
            bid_id = str(b["id"])
            elegiveis[bid_id] = {
                "bid_id": bid_id,
                "conta": b["conta"],
                "idioma": b.get("idioma"),
                "origem_ad_id": b.get("origem_ad_id") or bid_ad_id,
                "origem_ad_nome": b.get("origem_ad_nome") or b.get("novo_nome") or bid_ad_id,
                "origem_adset_nome": b.get("origem_adset_nome"),
                "bid_ad_id": bid_ad_id,
                "bid_ad_nome": b.get("novo_nome") or b.get("origem_ad_nome") or bid_ad_id,
                "bid_rotulo": b.get("destino_rotulo") or "?",
                "bid_adset_id": b.get("destino_adset_id") or "",
                "bid_campanha_nome": b.get("destino_campanha_nome"),
                "bid_copiado_em": copiado_em.isoformat(),
                "idade_bid_h": round(idade_h, 1),
                "gasto_bid": round(_num(tot.get("gasto")), 2),
                "impressoes_bid": int(round(_num(tot.get("impressoes")))),
                "cliques_bid": int(round(_num(tot.get("cliques")))),
                "vendas_bid": 0,
                "destino_campanha_id": dest_camp_id,
                "destino_campanha_nome": nomes_camp_apos[dest_camp_id],
                "atualizado_em": agora.isoformat(),
            }

        # Fila viva: quem fez venda ou deixou de estar ativo na bid sai da fila aguardando.
        removidos = 0
        for a in aguardando_atual:
            if a.get("conta") not in contas_lidas_bids:
                continue
            bid_id = str(a.get("bid_id") or "")
            if bid_id in elegiveis:
                cand = elegiveis[bid_id]
                self.painel.atualizar_aposentado_aguardando(a["id"], {
                    "idade_bid_h": cand["idade_bid_h"],
                    "gasto_bid": cand["gasto_bid"],
                    "impressoes_bid": cand["impressoes_bid"],
                    "cliques_bid": cand["cliques_bid"],
                    "vendas_bid": cand["vendas_bid"],
                    "destino_campanha_nome": cand["destino_campanha_nome"],
                    "atualizado_em": agora.isoformat(),
                })
            else:
                self.painel.remover_aposentado_aguardando(a["id"])
                removidos += 1
        if removidos:
            log.info("tstauto: %d proposta(s) de aposentadoria removida(s) da fila (vendeu ou saiu da bid)", removidos)

        if not elegiveis:
            return
        existentes = self.painel.aposentados_existentes(list(elegiveis.keys()))
        novas = [linha for bid_id, linha in elegiveis.items() if bid_id not in existentes]
        if novas:
            self.painel.gravar_aposentados(novas)
            rodada.aposentados_novos = len(novas)
            log.info("tstauto: %d aposentadoria(s) recomendada(s), esperando aprovação na dash", len(novas))

    def _escolher_ou_criar_conjunto_aposentados(self, campaign_id: str) -> tuple[str, str, bool]:
        """Retorna (adset_id, adset_nome, abriu_novo) na campanha de Aposentados (teto 50 ativos/conjunto)."""
        adsets = self.meta.conjuntos_da_campanha(campaign_id)
        if not adsets:
            raise ErroDaMeta(f"Meta: campanha de Aposentados {campaign_id} não tem nenhum conjunto ativo")
        adsets.sort(key=lambda s: str(s.get("created_time") or ""), reverse=True)
        modelo = adsets[0]
        ativos = self.meta.contar_anuncios_ativos_no_conjunto(str(modelo["id"]))
        if ativos < LIMITE_ANUNCIOS_APOSENTADOS:
            return str(modelo["id"]), str(modelo.get("name") or modelo["id"]), False
        existentes = [str(s.get("name") or "") for s in adsets]
        novo_nome = proximo_nome_conjunto_aposentados(str(modelo.get("name") or ""), existentes)
        novo_id = self.meta.clonar_conjunto(str(modelo["id"]), campaign_id, novo_nome)
        log.info("tstauto: conjunto '%s' bateu %d ativos em Aposentados; aberto novo conjunto '%s' (%s)",
                 modelo.get("name"), ativos, novo_nome, novo_id)
        return novo_id, novo_nome, True

    def _garantir_em_aposentados(self, a: dict) -> tuple[str, str | None, str | None, bool, str]:
        """Garante 1 única cópia do criativo na campanha de Aposentados antes de deletar o anúncio da bid."""
        if a.get("aposentado_ad_id"):
            return (
                str(a["aposentado_ad_id"]),
                a.get("aposentado_adset_id"),
                a.get("aposentado_adset_nome"),
                bool(a.get("criou_copia")),
                "cópia já confirmada em Aposentados",
            )
        origem_ad_id = str(a.get("origem_ad_id") or "")
        dest_camp_id = str(a.get("destino_campanha_id") or "")
        nome = (a.get("origem_ad_nome") or a.get("bid_ad_nome") or "").strip()

        # 1) Já aposentado pelo tstauto a partir de outra bid do mesmo criativo?
        ja_banco = self.painel.aposentado_ja_criado(origem_ad_id, dest_camp_id) if origem_ad_id else None
        if ja_banco and ja_banco.get("aposentado_ad_id"):
            return (
                str(ja_banco["aposentado_ad_id"]),
                ja_banco.get("aposentado_adset_id"),
                ja_banco.get("aposentado_adset_nome"),
                False,
                "criativo já em Aposentados (reaproveitado)",
            )

        # 2) Já existe ativo/em análise na campanha de Aposentados (ex.: subido manualmente)?
        ja_meta = self.meta.anuncio_existente_na_campanha(dest_camp_id, nome) if nome else None
        if ja_meta and ja_meta.get("id"):
            return (
                str(ja_meta["id"]),
                ja_meta.get("adset_id") or None,
                ja_meta.get("adset_name") or None,
                False,
                "já existia ativo em Aposentados",
            )

        # 3) Cria nova cópia única na campanha de Aposentados (abrindo novo conjunto se bateu 50 ativos).
        apos_adset_id, apos_adset_nome, abriu_novo = self._escolher_ou_criar_conjunto_aposentados(dest_camp_id)
        link_destino = extrair_link_da_campanha(a.get("destino_campanha_nome"))
        usou_fallback_bid = False
        try:
            ad_fonte = self.meta.anuncio_completo(origem_ad_id) if origem_ad_id else self.meta.anuncio_completo(a["bid_ad_id"])
        except ErroDaMeta:
            ad_fonte = self.meta.anuncio_completo(a["bid_ad_id"])
            usou_fallback_bid = True
        if not link_destino and usou_fallback_bid and extrair_link_da_campanha(a.get("bid_campanha_nome")):
            link_destino = LINK_FALLBACK_APOSENTADOS.get((str(a.get("conta") or ""), str(a.get("idioma") or "").upper()))
        nome_final = nome or str(ad_fonte.get("name") or "").strip()
        account_id = ad_fonte.get("account_id") or self.contas.get(a.get("conta") or "")
        if not account_id:
            raise ErroDaMeta(f"Meta: não encontrei a conta do anúncio {origem_ad_id or a['bid_ad_id']}")
        textos_usados = self.meta.textos_no_conjunto(apos_adset_id, nome_final)
        variacoes_usadas = self.painel.variacoes_ja_usadas(origem_ad_id) if origem_ad_id else set()
        payload_cr, rotulo = montar_criativo_para_bid(
            ad_fonte.get("creative") or {}, nome_anuncio=nome_final, textos_usados=textos_usados,
            variacoes_usadas=variacoes_usadas, link_destino=link_destino,
        )
        dominio = (urlparse(link_destino).hostname if link_destino else None) or ad_fonte.get("conversion_domain")
        novo_ad_id = self.meta.criar_anuncio_no_bid(
            str(account_id), apos_adset_id, nome_final, payload_cr,
            tracking_specs=ad_fonte.get("tracking_specs"), conversion_domain=dominio,
        )
        nota = f"texto: {rotulo}"
        if link_destino:
            nota += f" · link: {link_destino}"
        if abriu_novo:
            nota += " · novo conjunto aberto"
        return novo_ad_id, apos_adset_id, apos_adset_nome, True, nota

    def _deletar_da_bid_seguro(self, conta: str | None, bid_ad_id: str) -> str:
        """Deleta o anúncio da bid; se já estava deletado na Meta, trata como concluído."""
        try:
            self.meta.deletar_anuncio(bid_ad_id)
            return "deletado da bid"
        except LimiteDaMeta:
            raise
        except ErroDaMeta:
            act = self.contas.get(conta or "")
            if act:
                try:
                    encontrados = self.meta.status_anuncios(act, [bid_ad_id])
                    if not encontrados:
                        return "já estava deletado na bid"
                except ErroDaMeta:
                    pass
            raise

    def executar_aposentados_aceitos(self) -> int:
        """Executa aposentadorias aceitas na dash: copia 1x para Aposentados e deleta o anúncio da bid."""
        try:
            aceitos = self.painel.aposentados_aceitos()
        except ErroDoSupabase as e:
            if _erro_falta_migration_aposentados(e):
                return 0
            raise
        if not aceitos:
            return 0
        if self.simular:
            for a in aceitos:
                log.info("tstauto: SIMULAÇÃO: aposentaria '%s' da bid %s (%s) para campanha %s",
                         a.get("origem_ad_nome"), a.get("bid_rotulo"), a.get("bid_ad_id"), a.get("destino_campanha_id"))
            return 0
        feitos = 0
        for a in aceitos:
            if not self.painel.pegar_aposentado(a["id"]):
                continue
            agora = self._agora()
            apos_ad_id: str | None = a.get("aposentado_ad_id")
            apos_adset_id: str | None = a.get("aposentado_adset_id")
            apos_adset_nome: str | None = a.get("aposentado_adset_nome")
            criou_copia: bool | None = a.get("criou_copia")
            try:
                apos_ad_id, apos_adset_id, apos_adset_nome, criou_copia, nota_copia = self._garantir_em_aposentados(a)
                # Grava a referência em Aposentados antes de deletar da bid (evita duplicata em retry).
                self.painel.fechar_aposentado(a["id"], {
                    "aposentado_ad_id": apos_ad_id,
                    "aposentado_adset_id": apos_adset_id,
                    "aposentado_adset_nome": apos_adset_nome,
                    "criou_copia": criou_copia,
                })
                nota_delete = self._deletar_da_bid_seguro(a.get("conta"), str(a["bid_ad_id"]))
                detalhe = f"{nota_copia} · {nota_delete} ({a.get('bid_rotulo')})"
                self.painel.fechar_aposentado(a["id"], {
                    "status": "aposentado",
                    "aposentado_ad_id": apos_ad_id,
                    "aposentado_adset_id": apos_adset_id,
                    "aposentado_adset_nome": apos_adset_nome,
                    "criou_copia": criou_copia,
                    "detalhe": detalhe,
                    "executado_em": agora.isoformat(),
                })
                log.info("tstauto: '%s' aposentado (%s -> %s)", a.get("origem_ad_nome"), a.get("bid_ad_id"), apos_ad_id)
                feitos += 1
                try:
                    self.painel.atualizar_status_bids([{
                        "novo_ad_id": str(a["bid_ad_id"]),
                        "bid_status": "DELETED",
                        "bid_efetivo": "DELETED",
                        "bid_visto_em": agora.isoformat(),
                    }])
                except ErroDoSupabase as e:
                    log.warning("tstauto: aposentado na Meta, mas falhou ao atualizar tstauto_bids local: %s", e)
            except (ErroDaMeta, ErroDoSupabase) as e:
                log.warning("tstauto: aposentadoria de '%s' (%s) falhou: %s",
                            a.get("origem_ad_nome"), a.get("bid_rotulo"), e)
                erro_campos: dict = {
                    "status": "erro",
                    "detalhe": str(e)[:500],
                    "executado_em": agora.isoformat(),
                }
                if apos_ad_id:
                    erro_campos["aposentado_ad_id"] = apos_ad_id
                    erro_campos["aposentado_adset_id"] = apos_adset_id
                    erro_campos["aposentado_adset_nome"] = apos_adset_nome
                    erro_campos["criou_copia"] = criou_copia
                self.painel.fechar_aposentado(a["id"], erro_campos)
        return feitos

    # --- a rodada ---

    def analisar(self, *, com_relatorio: bool = True) -> Rodada:
        agora = self._agora()
        rodada = Rodada()
        rodada.conjuntos = self.ler_conjuntos(rodada)
        self._aplicar_acoes(rodada.conjuntos, agora, rodada)
        self._propor_bids(rodada.conjuntos, agora, rodada)
        self.painel.gravar_conjuntos([_linha_do_conjunto(c, agora) for c in rodada.conjuntos])
        if self._atualizar_campanhas(rodada, agora):
            self._propor_pausas(rodada, agora)
        copiados, status_bids, contas_lidas_bids = self._atualizar_metricas_bids(agora, rodada)
        self._propor_aposentados(copiados, status_bids, contas_lidas_bids, agora, rodada)
        if com_relatorio:
            self._relatorio(rodada, agora)
        self.painel.estado(agora, erro="; ".join(rodada.erros)[:500] or None,
                           cursor=json.dumps({"resumo": rodada.texto(), "simular": self.simular,
                                              "executar_bids": self.executar_bids}, ensure_ascii=False))
        prefixo = "SIMULAÇÃO: " if self.simular else ""
        log.info("tstauto: %s%s", prefixo, rodada.texto())
        self._ultima = rodada
        return rodada

    def _segundos_ate_o_relatorio(self) -> float:
        local = self._agora().astimezone(BRT)
        alvo = local.replace(hour=HORA_DO_RELATORIO, minute=0, second=30, microsecond=0)
        if alvo <= local:
            alvo += timedelta(days=1)
        return (alvo - local).total_seconds()

    def rodar_se_for_hora(self) -> bool:
        agora = self._relogio()
        fez = False
        if agora >= self._proxima_analise:
            self._proxima_analise = agora + min(self.intervalo_s, self._segundos_ate_o_relatorio())
            fez = True
            try:
                self.analisar()
            except Exception as e:  # noqa: BLE001 - a automação nunca derruba o upload
                log.exception("tstauto: a análise falhou")
                try:
                    self.painel.estado(self._agora(), erro=f"{type(e).__name__}: {e}"[:500])
                except Exception:  # noqa: BLE001
                    log.warning("tstauto: nem o erro consegui gravar no ingest_state")
        if agora >= self._proxima_execucao:
            self._proxima_execucao = agora + EXECUCAO_S
            fez = True
            try:
                self.executar_aceitos()
            except Exception:  # noqa: BLE001
                log.exception("tstauto: a execução das propostas aceitas falhou")
            try:
                self.executar_pausas_aceitas()
            except Exception:  # noqa: BLE001
                log.exception("tstauto: a execução das pausas aceitas falhou")
            try:
                self.executar_aposentados_aceitos()
            except Exception:  # noqa: BLE001
                log.exception("tstauto: a execução das aposentadorias aceitas falhou")
        return fez


def _idioma(campanha: str, conjunto: str, anuncios: list[str]) -> str | None:
    for nome in (campanha, conjunto, *anuncios):
        achados = idiomas_do_nome(nome)
        if len(achados) == 1:
            return achados[0]
    return None


def _numeros_do_anuncio(ad: Anuncio, agora: datetime) -> dict:
    return {"vendas": ad.vendas, "valor": round(ad.valor, 2), "gasto": round(ad.gasto, 2),
            "roas": None if ad.roas is None else round(ad.roas, 4), "atualizado_em": agora.isoformat()}


def _linha_do_conjunto(c: Conjunto, agora: datetime) -> dict:
    return {"adset_id": c.adset_id, "conta": c.conta, "campanha_id": c.campanha_id, "campanha_nome": c.campanha_nome,
            "adset_nome": c.nome, "idioma": c.idioma, "criado_em": c.criado_em.isoformat(),
            "idade_h": round(c.idade_h(agora), 1), "fase": c.fase(agora), "status": c.status, "efetivo": c.efetivo,
            "trava_centavos": c.trava_centavos, "vendas": c.vendas, "valor": round(c.valor, 2),
            "gasto": round(c.gasto, 2), "roas": None if c.roas is None else round(c.roas, 4),
            "anuncios": len(c.anuncios), "visto_em": agora.isoformat()}


def _linha_da_campanha(camp: Campanha, agora: datetime) -> dict:
    return {
        "campanha_id": camp.campanha_id,
        "conta": camp.conta,
        "campanha_nome": camp.nome,
        "idioma": camp.idioma,
        "inicio_em": camp.inicio_em.isoformat(),
        "idade_h": round(camp.idade_h(agora), 1),
        "status": camp.status,
        "efetivo": camp.efetivo,
        "conjuntos_total": camp.conjuntos_total,
        "conjuntos_ativos": camp.conjuntos_ativos,
        "vendas_total": camp.vendas_total,
        "valor_total": round(camp.valor_total, 2),
        "gasto_total": round(camp.gasto_total, 2),
        "roas_total": None if camp.roas_total is None else round(camp.roas_total, 4),
        "base_72h_em": None if camp.base_72h_em is None else camp.base_72h_em.isoformat(),
        "base_72h_vendas": camp.base_72h_vendas,
        "base_72h_valor": None if camp.base_72h_valor is None else round(camp.base_72h_valor, 2),
        "base_72h_gasto": None if camp.base_72h_gasto is None else round(camp.base_72h_gasto, 2),
        "vendas_pos_72h": camp.vendas_pos_72h,
        "valor_pos_72h": None if camp.valor_pos_72h is None else round(camp.valor_pos_72h, 2),
        "gasto_pos_72h": None if camp.gasto_pos_72h is None else round(camp.gasto_pos_72h, 2),
        "roas_pos_72h": None if camp.roas_pos_72h is None else round(camp.roas_pos_72h, 4),
        "visto_em": agora.isoformat(),
    }


def _numeros_pausa_conjunto(c: Conjunto, agora: datetime) -> dict:
    roas_fmt = "sem gasto" if c.roas is None else f"{c.roas:.2f}".replace(".", ",")
    return {
        "alvo_nome": c.nome,
        "campanha_nome": c.campanha_nome,
        "idade_h": round(c.idade_h(agora), 1),
        "vendas": c.vendas,
        "valor": round(c.valor, 2),
        "gasto": round(c.gasto, 2),
        "roas": None if c.roas is None else round(c.roas, 4),
        "vendas_total": None,
        "valor_total": None,
        "gasto_total": None,
        "roas_total": None,
        "base_72h_em": None,
        "motivo": f"72h+ com ROAS {roas_fmt} (< 0,75)",
        "atualizado_em": agora.isoformat(),
    }


def _numeros_pausa_campanha(camp: Campanha, agora: datetime) -> dict:
    roas_p = camp.roas_pos_72h
    roas_fmt = "sem gasto" if roas_p is None else f"{roas_p:.2f}".replace(".", ",")
    return {
        "alvo_nome": camp.nome,
        "campanha_nome": camp.nome,
        "idade_h": round(camp.idade_h(agora), 1),
        "vendas": camp.vendas_pos_72h or 0.0,
        "valor": round(camp.valor_pos_72h or 0.0, 2),
        "gasto": round(camp.gasto_pos_72h or 0.0, 2),
        "roas": None if roas_p is None else round(roas_p, 4),
        "vendas_total": camp.vendas_total,
        "valor_total": round(camp.valor_total, 2),
        "gasto_total": round(camp.gasto_total, 2),
        "roas_total": None if camp.roas_total is None else round(camp.roas_total, 4),
        "base_72h_em": None if camp.base_72h_em is None else camp.base_72h_em.isoformat(),
        "motivo": f"120h+ com ROAS pós-72h {roas_fmt} (< 0,80)",
        "atualizado_em": agora.isoformat(),
    }


# ── Supabase da dash ──────────────────────────────────────────────────────────────────────────────

class PainelTestes:
    """Tabelas da migration 20261130150000_tstauto.sql do ads-dashboard, por cima do Painel do funil."""

    def __init__(self, painel):
        self.p = painel

    def acoes_feitas(self, simulado: bool) -> set[tuple[str, str]]:
        linhas = self.p._todas("tstauto_acoes", {"select": "adset_id,acao", "simulado": f"eq.{str(simulado).lower()}",
                                                 "order": "id"})
        return {(r["adset_id"], r["acao"]) for r in linhas}

    def gravar_acao(self, linha: dict) -> None:
        self.p._pedir("POST", "tstauto_acoes", params={"on_conflict": "adset_id,acao,simulado"}, corpo=[linha],
                      prefer="resolution=ignore-duplicates,return=minimal")

    def acoes_desde(self, desde: datetime, simulado: bool) -> list[dict]:
        return self.p._todas("tstauto_acoes", {"select": "*", "feito_em": f"gte.{desde.isoformat()}",
                                               "simulado": f"eq.{str(simulado).lower()}", "order": "feito_em"})

    def gravar_conjuntos(self, linhas: list[dict]) -> None:
        if linhas:
            self.p._upsert("tstauto_conjuntos", linhas, "adset_id")

    def atualizar_nome_conjunto(self, adset_id: str, nome: str) -> None:
        self.p._pedir("PATCH", "tstauto_conjuntos", params={"adset_id": f"eq.{adset_id}"},
                      corpo={"adset_nome": nome}, prefer="return=minimal")

    def marcar_conjunto_pausado(self, adset_id: str) -> None:
        self.p._pedir("PATCH", "tstauto_conjuntos", params={"adset_id": f"eq.{adset_id}"},
                      corpo={"status": "PAUSED", "efetivo": "PAUSED"}, prefer="return=minimal")

    def marcar_conjuntos_campanha_pausada(self, campanha_id: str) -> None:
        self.p._pedir("PATCH", "tstauto_conjuntos", params={"campanha_id": f"eq.{campanha_id}", "status": "eq.ACTIVE"},
                      corpo={"efetivo": "CAMPAIGN_PAUSED"}, prefer="return=minimal")

    def bids_aguardando(self) -> dict[str, str]:
        linhas = self.p._todas("tstauto_bids", {"select": "origem_ad_id,conta", "status": "eq.aguardando", "order": "id"})
        return {r["origem_ad_id"]: r.get("conta") or "" for r in linhas}

    def ads_aguardando(self) -> set[str]:
        return set(self.bids_aguardando().keys())

    def bids_por_origem(self, ad_ids: list[str]) -> set[tuple[str, str]]:
        if not ad_ids:
            return set()
        saida: set[tuple[str, str]] = set()
        for i in range(0, len(ad_ids), LOTE_IDS):
            lote = ad_ids[i:i + LOTE_IDS]
            linhas = self.p._todas("tstauto_bids", {"select": "origem_ad_id,destino_adset_id",
                                                    "origem_ad_id": f"in.({','.join(lote)})", "order": "id"})
            saida.update((r["origem_ad_id"], r["destino_adset_id"]) for r in linhas)
        return saida

    def atualizar_bids_aguardando(self, ad_id: str, numeros: dict) -> None:
        self.p._pedir("PATCH", "tstauto_bids", params={"origem_ad_id": f"eq.{ad_id}", "status": "eq.aguardando"},
                      corpo=numeros, prefer="return=minimal")

    def remover_bids_aguardando(self, ad_id: str) -> None:
        self.p._pedir("DELETE", "tstauto_bids", params={"origem_ad_id": f"eq.{ad_id}", "status": "eq.aguardando"},
                      prefer="return=minimal")

    def gravar_bids(self, linhas: list[dict]) -> None:
        self.p._pedir("POST", "tstauto_bids", params={"on_conflict": "origem_ad_id,destino_adset_id"}, corpo=linhas,
                      prefer="resolution=ignore-duplicates,return=minimal")

    def bids_copiados(self) -> list[dict]:
        return self.p._todas("tstauto_bids", {
            "select": (
                "id,conta,idioma,origem_ad_id,origem_ad_nome,origem_adset_nome,"
                "destino_rotulo,destino_adset_id,destino_campanha_nome,"
                "novo_ad_id,novo_nome,bid_status,bid_efetivo,bid_visto_em,executado_em"
            ),
            "status": "eq.copiado",
            "novo_ad_id": "not.is.null",
            "order": "executado_em.desc",
        })

    def totais_bids_diario(self, ad_ids: list[str]) -> dict[str, dict]:
        if not ad_ids:
            return {}
        saida: dict[str, dict] = {}
        for i in range(0, len(ad_ids), LOTE_IDS):
            lote = ad_ids[i:i + LOTE_IDS]
            linhas = self.p._todas("tstauto_bids_diario", {
                "select": "ad_id,gasto,impressoes,cliques,vendas",
                "ad_id": f"in.({",".join(lote)})",
                "order": "ad_id,dia",
            })
            for r in linhas:
                aid = str(r["ad_id"])
                acc = saida.setdefault(aid, {"gasto": 0.0, "impressoes": 0, "cliques": 0, "vendas": 0.0})
                acc["gasto"] += _num(r.get("gasto"))
                acc["impressoes"] += int(round(_num(r.get("impressoes"))))
                acc["cliques"] += int(round(_num(r.get("cliques"))))
                acc["vendas"] += _num(r.get("vendas"))
        return saida

    def gravar_bids_diario(self, linhas: list[dict]) -> None:
        for i in range(0, len(linhas), 500):
            self.p._upsert("tstauto_bids_diario", linhas[i:i + 500], "ad_id,dia")

    def atualizar_status_bids(self, atualizacoes: list[dict]) -> None:
        grupos: dict[tuple[str | None, str | None, str], list[str]] = {}
        for u in atualizacoes:
            chave = (u.get("bid_status"), u.get("bid_efetivo"), u["bid_visto_em"])
            grupos.setdefault(chave, []).append(u["novo_ad_id"])
        for (status, efetivo, visto_em), ad_ids in grupos.items():
            for i in range(0, len(ad_ids), LOTE_IDS):
                lote = ad_ids[i:i + LOTE_IDS]
                self.p._pedir(
                    "PATCH", "tstauto_bids",
                    params={"novo_ad_id": f"in.({','.join(lote)})", "status": "eq.copiado"},
                    corpo={"bid_status": status, "bid_efetivo": efetivo, "bid_visto_em": visto_em},
                    prefer="return=minimal",
                )

    def bids_aceitos(self) -> list[dict]:
        return self.p._todas("tstauto_bids", {"select": "*", "status": "eq.aceito", "order": "decidido_em"})

    def pegar_bid(self, bid_id: str) -> bool:
        linhas = self.p._pedir("PATCH", "tstauto_bids", params={"id": f"eq.{bid_id}", "status": "eq.aceito"},
                               corpo={"status": "executando"}, prefer="return=representation")
        return bool(linhas)

    def variacoes_ja_usadas(self, origem_ad_id: str) -> set[str]:
        linhas = self.p._todas("tstauto_bids", {"select": "detalhe", "origem_ad_id": f"eq.{origem_ad_id}",
                                                "status": "eq.copiado", "detalhe": "not.is.null", "order": "id"})
        return {v for r in linhas if (v := _extrair_variacao_do_detalhe(r.get("detalhe")))}

    def fechar_bid(self, bid_id: str, campos: dict) -> None:
        self.p._pedir("PATCH", "tstauto_bids", params={"id": f"eq.{bid_id}"}, corpo=campos, prefer="return=minimal")

    def bids_recentes(self, desde: datetime) -> list[dict]:
        pendentes = self.p._todas("tstauto_bids", {"select": "*", "status": "in.(aguardando,aceito,executando)",
                                                   "order": "criado_em"})
        feitos = self.p._todas("tstauto_bids", {"select": "*", "status": "eq.copiado",
                                                "executado_em": f"gte.{desde.isoformat()}", "order": "executado_em"})
        return pendentes + feitos

    def campanhas_salvas(self) -> list[dict]:
        return self.p._todas("tstauto_campanhas", {"select": "*", "order": "campanha_id"})

    def gravar_campanhas(self, linhas: list[dict]) -> None:
        if linhas:
            self.p._upsert("tstauto_campanhas", linhas, "campanha_id")

    def marcar_campanha_inativa(self, campanha_id: str, agora: datetime) -> None:
        self.p._pedir("PATCH", "tstauto_campanhas", params={"campanha_id": f"eq.{campanha_id}"},
                      corpo={"status": "PAUSED", "efetivo": "PAUSED", "visto_em": agora.isoformat()},
                      prefer="return=minimal")

    def pausas_aguardando(self) -> list[dict]:
        return self.p._todas("tstauto_pausas", {
            "select": "id,tipo,alvo_id,alvo_nome,conta,campanha_id",
            "status": "eq.aguardando",
            "order": "criado_em",
        })

    def pausas_existentes(self, alvo_ids: list[str]) -> set[tuple[str, str]]:
        if not alvo_ids:
            return set()
        saida: set[tuple[str, str]] = set()
        for i in range(0, len(alvo_ids), LOTE_IDS):
            lote = alvo_ids[i:i + LOTE_IDS]
            linhas = self.p._todas("tstauto_pausas", {
                "select": "tipo,alvo_id",
                "alvo_id": f"in.({','.join(lote)})",
                "order": "id",
            })
            saida.update((r["tipo"], r["alvo_id"]) for r in linhas)
        return saida

    def atualizar_pausa_aguardando(self, pausa_id: str, campos: dict) -> None:
        self.p._pedir("PATCH", "tstauto_pausas", params={"id": f"eq.{pausa_id}", "status": "eq.aguardando"},
                      corpo=campos, prefer="return=minimal")

    def remover_pausa_aguardando(self, pausa_id: str) -> None:
        self.p._pedir("DELETE", "tstauto_pausas", params={"id": f"eq.{pausa_id}", "status": "eq.aguardando"},
                      prefer="return=minimal")

    def remover_pausas_aguardando_da_campanha(self, campanha_id: str) -> None:
        self.p._pedir("DELETE", "tstauto_pausas", params={
            "campanha_id": f"eq.{campanha_id}",
            "status": "eq.aguardando",
        }, prefer="return=minimal")

    def gravar_pausas(self, linhas: list[dict]) -> None:
        self.p._pedir("POST", "tstauto_pausas", params={"on_conflict": "tipo,alvo_id"}, corpo=linhas,
                      prefer="resolution=ignore-duplicates,return=minimal")

    def pausas_aceitas(self) -> list[dict]:
        return self.p._todas("tstauto_pausas", {"select": "*", "status": "eq.aceito", "order": "decidido_em"})

    def pegar_pausa(self, pausa_id: str) -> bool:
        linhas = self.p._pedir("PATCH", "tstauto_pausas", params={"id": f"eq.{pausa_id}", "status": "eq.aceito"},
                               corpo={"status": "executando"}, prefer="return=representation")
        return bool(linhas)

    def fechar_pausa(self, pausa_id: str, campos: dict) -> None:
        self.p._pedir("PATCH", "tstauto_pausas", params={"id": f"eq.{pausa_id}"}, corpo=campos, prefer="return=minimal")

    def pausas_recentes(self, desde: datetime) -> list[dict]:
        pendentes = self.p._todas("tstauto_pausas", {"select": "*", "status": "in.(aguardando,aceito,executando)",
                                                     "order": "criado_em"})
        feitas = self.p._todas("tstauto_pausas", {"select": "*", "status": "eq.pausado",
                                                  "executado_em": f"gte.{desde.isoformat()}", "order": "executado_em"})
        return pendentes + feitas

    def aposentados_aguardando(self) -> list[dict]:
        return self.p._todas("tstauto_aposentados", {
            "select": "id,bid_id,conta,origem_ad_id,bid_ad_id,bid_rotulo",
            "status": "eq.aguardando",
            "order": "criado_em",
        })

    def aposentados_existentes(self, bid_ids: list[str]) -> set[str]:
        if not bid_ids:
            return set()
        saida: set[str] = set()
        for i in range(0, len(bid_ids), LOTE_IDS):
            lote = bid_ids[i:i + LOTE_IDS]
            linhas = self.p._todas("tstauto_aposentados", {
                "select": "bid_id",
                "bid_id": f"in.({",".join(lote)})",
                "order": "id",
            })
            saida.update(str(r["bid_id"]) for r in linhas)
        return saida

    def atualizar_aposentado_aguardando(self, apos_id: str, campos: dict) -> None:
        self.p._pedir("PATCH", "tstauto_aposentados", params={"id": f"eq.{apos_id}", "status": "eq.aguardando"},
                      corpo=campos, prefer="return=minimal")

    def remover_aposentado_aguardando(self, apos_id: str) -> None:
        self.p._pedir("DELETE", "tstauto_aposentados", params={"id": f"eq.{apos_id}", "status": "eq.aguardando"},
                      prefer="return=minimal")

    def gravar_aposentados(self, linhas: list[dict]) -> None:
        self.p._pedir("POST", "tstauto_aposentados", params={"on_conflict": "bid_id"}, corpo=linhas,
                      prefer="resolution=ignore-duplicates,return=minimal")

    def aposentados_aceitos(self) -> list[dict]:
        return self.p._todas("tstauto_aposentados", {
            "select": "*",
            "status": "eq.aceito",
            "order": "decidido_em,id",
        })

    def pegar_aposentado(self, apos_id: str) -> bool:
        linhas = self.p._pedir("PATCH", "tstauto_aposentados", params={"id": f"eq.{apos_id}", "status": "eq.aceito"},
                               corpo={"status": "executando"}, prefer="return=representation")
        return bool(linhas)

    def fechar_aposentado(self, apos_id: str, campos: dict) -> None:
        self.p._pedir("PATCH", "tstauto_aposentados", params={"id": f"eq.{apos_id}"}, corpo=campos,
                      prefer="return=minimal")

    def aposentado_ja_criado(self, origem_ad_id: str, destino_campanha_id: str) -> dict | None:
        linhas = self.p._pedir("GET", "tstauto_aposentados", params={
            "select": "aposentado_ad_id,aposentado_adset_id,aposentado_adset_nome",
            "origem_ad_id": f"eq.{origem_ad_id}",
            "destino_campanha_id": f"eq.{destino_campanha_id}",
            "aposentado_ad_id": "not.is.null",
            "order": "executado_em.desc.nullslast",
            "limit": "1",
        })
        return linhas[0] if linhas else None

    def aposentados_recentes(self, desde: datetime) -> list[dict]:
        pendentes = self.p._todas("tstauto_aposentados", {
            "select": "*",
            "status": "in.(aguardando,aceito,executando)",
            "order": "criado_em",
        })
        feitos = self.p._todas("tstauto_aposentados", {
            "select": "*",
            "status": "eq.aposentado",
            "executado_em": f"gte.{desde.isoformat()}",
            "order": "executado_em",
        })
        return pendentes + feitos

    def relatorio_enviado(self, dia) -> bool:
        linhas = self.p._pedir("GET", "tstauto_relatorios", params={"select": "dia,erro", "dia": f"eq.{dia.isoformat()}"})
        return bool(linhas) and not linhas[0].get("erro")

    def gravar_relatorio(self, dia, texto: str, fila_id: str | None, erro: str | None) -> None:
        self.p._upsert("tstauto_relatorios", [{"dia": dia.isoformat(), "texto": texto, "fila_id": fila_id, "erro": erro,
                                               "enviado_em": datetime.now(timezone.utc).isoformat()}], "dia")

    def estado(self, agora: datetime, *, erro: str | None, cursor: str | None = None) -> None:
        linha = {"feeder": FEEDER, "last_run_at": agora.isoformat(), "last_error": erro}
        if erro is None:
            linha["last_ok_at"] = agora.isoformat()
        if cursor is not None:
            linha["cursor"] = cursor
        self.p._upsert("ingest_state", [linha], "feeder")


# ── Montagem ──────────────────────────────────────────────────────────────────────────────────────

def ler_bids(bruto: str) -> dict[str, dict[str, list[tuple[str, str]]]]:
    mapa = json.loads(bruto)
    if not isinstance(mapa, dict):
        raise ValueError("TSTAUTO_BIDS tem de ser um objeto")
    saida: dict[str, dict[str, list[tuple[str, str]]]] = {}
    for conta, por_idioma in mapa.items():
        saida[conta] = {}
        for idioma, destinos in (por_idioma or {}).items():
            saida[conta][idioma.upper()] = [(str(r), str(a)) for r, a in destinos]
    return saida


def ler_aposentados(bruto: str) -> dict[str, dict[str, str]]:
    mapa = json.loads(bruto)
    if not isinstance(mapa, dict):
        raise ValueError("TSTAUTO_APOSENTADOS tem de ser um objeto")
    saida: dict[str, dict[str, str]] = {}
    for conta, por_idioma in mapa.items():
        saida[conta] = {}
        for idioma, camp_id in (por_idioma or {}).items():
            if camp_id:
                saida[conta][idioma.upper()] = str(camp_id)
    return saida


def montar(cfg, env: dict[str, str], http, *, simular: bool | None = None) -> AutomacaoTestes | None:
    from .meta import Meta
    from .reprovados import Painel
    from .supabase import Supabase

    def limpo(nome: str) -> str:
        v = (env.get(nome) or "").strip()
        return v[1:-1].strip() if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"" else v

    try:
        intervalo = int(limpo("TSTAUTO_INTERVALO_S") or 3600)
        max_acoes = int(limpo("TSTAUTO_MAX_ACOES") or 30)
    except ValueError:
        log.error("tstauto: TSTAUTO_INTERVALO_S/TSTAUTO_MAX_ACOES não numéricos; desligada")
        return None
    if intervalo <= 0:
        log.info("tstauto: desligada (TSTAUTO_INTERVALO_S=0)")
        return None
    url, chave_ = limpo("PAINEL_SUPABASE_URL").rstrip("/"), limpo("PAINEL_SUPABASE_SERVICE_ROLE_KEY")
    if not url or not chave_:
        log.info("tstauto: desligada (faltam PAINEL_SUPABASE_URL e/ou PAINEL_SUPABASE_SERVICE_ROLE_KEY)")
        return None
    bids = None
    if limpo("TSTAUTO_BIDS"):
        try:
            bids = ler_bids(limpo("TSTAUTO_BIDS"))
        except (ValueError, TypeError) as e:
            log.error("tstauto: TSTAUTO_BIDS malformada (%s); uso os conjuntos padrão", e)
    aposentados = None
    if limpo("TSTAUTO_APOSENTADOS"):
        try:
            aposentados = ler_aposentados(limpo("TSTAUTO_APOSENTADOS"))
        except (ValueError, TypeError) as e:
            log.error("tstauto: TSTAUTO_APOSENTADOS malformada (%s); uso as campanhas padrão", e)
    if simular is None:
        simular = limpo("TSTAUTO_SIMULAR").lower() not in ("0", "nao", "não", "false", "no")
    bruto_bids = limpo("TSTAUTO_EXECUTAR_BIDS").lower()
    executar_bids = (not simular) if not bruto_bids else bruto_bids in ("1", "sim", "true", "yes")
    t = AutomacaoTestes(MetaTestes(Meta(http, cfg.meta_token, versao=cfg.meta_versao)), PainelTestes(Painel(http, url, chave_)),
               Supabase(http, cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep), cfg.contas.por_nome,
               bids=bids, aposentados=aposentados, tag=limpo("TSTAUTO_TAG") or TAG_PADRAO, simular=simular, executar_bids=executar_bids,
               max_acoes=max(1, max_acoes), intervalo_s=max(300, intervalo), grupo=limpo("TSTAUTO_GRUPO") or GRUPO_PADRAO)
    modo = "agindo na Meta" if not simular else ("SIMULAÇÃO nas travas · bid ativo" if executar_bids else "SIMULAÇÃO")
    log.info("tstauto: ligada (%s), a cada %d s, relatório às %dh no grupo %s",
             modo, t.intervalo_s, HORA_DO_RELATORIO, t.grupo)
    return t


def main(argv: list[str] | None = None) -> int:
    import os

    import httpx

    from .config import Config, ConfigInvalida

    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = Config.do_ambiente()
    except ConfigInvalida as e:
        log.error("configuração: %s", e)
        return 2
    with httpx.Client() as http:
        t = montar(cfg, dict(os.environ), http, simular=True if "--simular" in argv else None)
        if t is None:
            return 2
        r = t.analisar(com_relatorio=False)
        for c in r.conjuntos:
            print(json.dumps(_linha_do_conjunto(c, t._agora()), ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
