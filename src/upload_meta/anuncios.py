"""Varredura de anúncios: quais vídeos e imagens da biblioteca cada anúncio usa (compliance).

De tempos em tempos lê `/{act}/ads` de cada conta e manda ao Supabase (criativos_registrar_anuncios) os
ids de vídeo e os hashes de imagem de cada anúncio. O clickup cruza isso com `criativos_registrar_arquivos`
(arquivo do Drive -> id na Meta) e sabe se o criativo entregue está num anúncio ativo.

Só a leitura do Graph e o registro no Supabase: nada aqui sobe ou apaga mídia.

Retomada: o ponto de partida vem do banco (`criativos_ultima_varredura`, menos 1 h de folga) e só avança
quando se registra. Por isso uma conta cuja leitura passou do teto de páginas por volta guarda o que já leu
em memória (`Andamento`) e só registra quando termina: se o serviço reiniciar no meio, a conta recomeça do
mesmo ponto em vez de pular os anúncios que faltavam ler.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable

from .compliance import JANELA_REACAO_DIAS, conferir_e_reagir_rodando
from .meta import ErroDaMeta
from .supabase import ComplianceIndisponivel

log = logging.getLogger(__name__)

FOLGA = timedelta(hours=1)  # o updated_time da Meta pode chegar atrasado
# A primeira varredura não lê a conta inteira (48 mil anúncios na USD 01 em 18/11/2026: mais de 1 h e meia):
# só o que mudou desde o início do upload automático (14/11/2026, Brasília). Anúncio com vídeo subido
# depois disso foi criado depois disso, e todo ativo mais antigo vem na passada dos ativos.
INICIO_DO_HISTORICO = datetime(2026, 11, 14, 3, 0, tzinfo=timezone.utc)
LOTE = 200
MAX_PAGINAS_POR_VOLTA = 10  # por conta; 10 x 100 anúncios. O resto fica para a próxima volta
RETOMADA_S = 60  # leitura que ficou pela metade volta logo, sem esperar o intervalo inteiro
ATRASO_INICIAL_S = 30  # não competir com o arranque do serviço
MAX_FALHAS_NA_LEITURA = 3  # depois disso o cursor guardado é abandonado e a conta recomeça


def _lista(valor) -> list:
    return valor if isinstance(valor, list) else []


def _dict(valor) -> dict:
    return valor if isinstance(valor, dict) else {}


def ids_do_criativo(creative: dict | None) -> tuple[list[str], list[str]]:
    """(video_ids, image_hashes) de um `creative` da Meta, sem repetição e na ordem em que aparecem:

        creative.video_id / image_hash
        object_story_spec.video_data.{video_id,image_hash}
        object_story_spec.link_data.image_hash e .child_attachments[].{video_id,image_hash}  (carrossel)
        asset_feed_spec.videos[].video_id e .images[].hash                                    (dinâmico)
    """
    c = _dict(creative)
    historia = _dict(c.get("object_story_spec"))
    video_data, link_data = _dict(historia.get("video_data")), _dict(historia.get("link_data"))
    filhos = [_dict(f) for f in _lista(link_data.get("child_attachments"))]
    feed = _dict(c.get("asset_feed_spec"))

    videos = [c.get("video_id"), video_data.get("video_id"), *(f.get("video_id") for f in filhos),
              *(_dict(v).get("video_id") for v in _lista(feed.get("videos")))]
    imagens = [c.get("image_hash"), video_data.get("image_hash"), link_data.get("image_hash"),
               *(f.get("image_hash") for f in filhos), *(_dict(i).get("hash") for i in _lista(feed.get("images")))]
    return _unicos(videos), _unicos(imagens)


def _unicos(valores) -> list[str]:
    return list(dict.fromkeys(str(v) for v in valores if v))


def _iso(valor) -> str | None:
    """'2026-11-17T10:00:00+0000' (Meta) -> ISO com fuso; o que não entender passa como veio."""
    if not valor:
        return None
    try:
        return datetime.fromisoformat(str(valor)).isoformat()
    except ValueError:
        return str(valor)


def anuncio_para_item(ad: dict) -> dict:
    """Um anúncio bruto da Meta no formato de criativos_registrar_anuncios."""
    videos, imagens = ids_do_criativo(ad.get("creative"))
    return {"ad_id": str(ad["id"]), "ad_name": ad.get("name"), "adset_id": ad.get("adset_id"),
            "campaign_id": ad.get("campaign_id"), "effective_status": ad.get("effective_status") or "UNKNOWN",
            "created_time": _iso(ad.get("created_time")), "updated_time": _iso(ad.get("updated_time")),
            "video_ids": videos, "image_hashes": imagens}


def ponto_de_partida(ultima: str | None, agora: datetime) -> datetime | None:
    """Última varredura menos 1 h (primeira vez: INICIO_DO_HISTORICO). Data no futuro (relógio torto) vale
    `agora`."""
    if not ultima:
        return INICIO_DO_HISTORICO
    try:
        t = datetime.fromisoformat(str(ultima).replace("Z", "+00:00"))
    except ValueError:
        return INICIO_DO_HISTORICO
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return min(t, agora) - FOLGA


@dataclass
class Andamento:
    """Uma conta no meio da varredura (em memória, entre voltas)."""
    desde: datetime | None
    proxima: str | None = None  # paging.next da última página lida
    itens: list[dict] = field(default_factory=list)
    leu_tudo: bool = False
    falhas: int = 0
    # Passada só dos ATIVOS, sempre completa (sem `desde`): anúncio que sai da revisão para ACTIVE nem
    # sempre muda o updated_time, e a leitura incremental sozinha nunca o veria ativo. Os ativos são poucos.
    ativos_proxima: str | None = None
    leu_ativos: bool = False


def varrer(meta, supabase, contas: dict[str, str], agora: datetime, *,
           estado: dict[str, Andamento] | None = None, max_paginas: int = MAX_PAGINAS_POR_VOLTA) -> dict[str, str]:
    """Uma volta sobre as contas ({nome: act_…}). Devolve {conta: 'completa' | 'parcial' | 'falhou'}.
    'parcial': passou do teto de páginas e continua na próxima volta (o que leu fica em `estado`).
    Erro numa conta (Meta, limite de chamadas, RPC fora do ar) não para as outras."""
    estado = {} if estado is None else estado
    saida: dict[str, str] = {}
    for conta, act in contas.items():
        try:
            terminou = _varrer_conta(meta, supabase, conta, act, agora, estado, max_paginas)
            saida[conta] = "completa" if terminou else "parcial"
        except ComplianceIndisponivel:
            saida[conta] = "falhou"  # já logado em supabase.py
        except ErroDaMeta as e:
            _falhou_na_leitura(estado, conta, e)
            saida[conta] = "falhou"
        except Exception:  # noqa: BLE001 - uma conta com problema não pode parar as outras
            log.exception("anúncios %s: erro inesperado na varredura", conta)
            saida[conta] = "falhou"
    return saida


def _falhou_na_leitura(estado: dict[str, Andamento], conta: str, erro: ErroDaMeta) -> None:
    log.warning("anúncios %s: %s (tento de novo na próxima volta)", conta, erro)
    st = estado.get(conta)
    if st is not None:
        st.falhas += 1
        if st.falhas >= MAX_FALHAS_NA_LEITURA:  # cursor que nunca mais funciona: recomeça do ponto do banco
            log.warning("anúncios %s: abandonei o cursor depois de %d falhas; recomeço", conta, st.falhas)
            del estado[conta]


def _varrer_conta(meta, supabase, conta: str, act: str, agora: datetime, estado: dict[str, Andamento],
                  max_paginas: int) -> bool:
    st = estado.get(conta)
    if st is None:
        st = estado[conta] = Andamento(desde=ponto_de_partida(supabase.ultima_varredura(conta), agora))
    if not st.leu_tudo:
        for _ in range(max_paginas):
            pagina, proxima = meta.pagina_de_anuncios(act, st.desde, st.proxima)
            st.itens += [anuncio_para_item(a) for a in pagina]
            st.proxima, st.falhas = proxima, 0
            if not proxima:
                st.leu_tudo = True
                break
        else:
            log.info("anúncios %s: %d lidos, ainda há mais (continua na próxima volta)", conta, len(st.itens))
            return False
    if not st.leu_ativos:
        if st.desde is None:  # leitura completa: os ativos já vieram nela
            st.leu_ativos = True
        else:
            for _ in range(max_paginas):
                pagina, proxima = meta.pagina_de_anuncios(act, None, st.ativos_proxima, so_ativos=True)
                st.itens += [anuncio_para_item(a) for a in pagina]
                st.ativos_proxima, st.falhas = proxima, 0
                if not proxima:
                    st.leu_ativos = True
                    break
            else:
                log.info("anúncios %s: ativos ainda pela metade (continua na próxima volta)", conta)
                return False
    # Só agora registra: o ponto de partida da próxima varredura é o que o banco acabou de guardar.
    # A passada dos ativos relê os ativos que a incremental já trouxe: um anúncio, uma linha (vale a última).
    st.itens = list({i["ad_id"]: i for i in st.itens}.values())
    while st.itens:
        supabase.registrar_anuncios(conta, st.itens[:LOTE])
        del st.itens[:LOTE]
    del estado[conta]
    log.info("anúncios %s: varredura completa", conta)
    return True


class Agenda:
    """Quando varrer: no máximo uma varredura nova por `intervalo_s`; a que ficou pela metade volta em
    `RETOMADA_S`. Chamada pelo laço do serviço depois de cada passada, nunca no meio de um pedido."""

    def __init__(self, meta, supabase, contas: dict[str, str], intervalo_s: float, *,
                 relogio: Callable[[], float] = time.monotonic, atraso_inicial_s: float = ATRASO_INICIAL_S,
                 max_paginas: int = MAX_PAGINAS_POR_VOLTA,
                 agora: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 banco=None, janela_reacao_dias: int = JANELA_REACAO_DIAS):
        self.meta, self.supabase, self.contas = meta, supabase, dict(contas)
        self.intervalo_s = intervalo_s
        self.banco = banco
        self._janela_reacao_dias = janela_reacao_dias
        self._relogio = relogio
        self._agora = agora
        self._max_paginas = max_paginas
        self._estado: dict[str, Andamento] = {}
        self._proxima = relogio() + atraso_inicial_s

    @property
    def ligada(self) -> bool:
        return self.intervalo_s > 0

    def rodar_se_for_hora(self) -> bool:
        """True se varreu agora. Nunca levanta: a varredura não pode derrubar o laço do upload."""
        if not self.ligada or self._relogio() < self._proxima:
            return False
        try:
            situacao = varrer(self.meta, self.supabase, self.contas, self._agora(), estado=self._estado,
                              max_paginas=self._max_paginas)
        except Exception:  # noqa: BLE001
            log.exception("anúncios: falha na varredura")
            situacao = {}
        # Depois de gravar os anúncios atualizados no Supabase, confere o compliance e dispara 🚀
        # para as entregas que já subiram na Meta e estão rodando/ativas.
        if self.banco is not None and "completa" in situacao.values():
            try:
                conferir_e_reagir_rodando(self.supabase, self.banco, janela_dias=self._janela_reacao_dias)
            except Exception:  # noqa: BLE001 - falha na reação nunca derruba a varredura
                log.exception("compliance: falha na conferência da reação 🚀")
        # Só a leitura que bateu no teto volta cedo; quem falhou espera o intervalo (não martela a Meta nem o banco).
        parcial = "parcial" in situacao.values()
        self._proxima = self._relogio() + (min(RETOMADA_S, self.intervalo_s) if parcial else self.intervalo_s)
        return True
