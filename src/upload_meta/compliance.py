"""Compliance: o que aconteceu com cada arquivo do Drive, para o clickup cruzar com o anúncio no ar.

O vínculo arquivo do Drive -> id na Meta só existia no SQLite (`enviados`). Aqui cada transição vira um
item da RPC criativos_registrar_arquivos (ver supabase.py). Funções puras, sem rede; quem fala com o
Supabase é o `Registro` (que nunca levanta erro) ou o coordenador (modo PC).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .reacao import CANCELADO, RODANDO
from .supabase import ComplianceIndisponivel

log = logging.getLogger(__name__)

STATUS = ("fila", "subindo", "processando", "enviado", "ja_estava", "erro", "cancelado")
STATUS_UPADO = frozenset({"enviado", "ja_estava"})
JANELA_REACAO_DIAS = 30


def agora_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def iso_do_epoch(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def iso_do_sqlite(valor: str | None) -> str | None:
    """'2026-11-14 13:32:00' (UTC, do datetime('now') do SQLite) -> ISO com fuso."""
    if not valor:
        return None
    try:
        return datetime.fromisoformat(valor).replace(tzinfo=timezone.utc).isoformat()
    except ValueError:
        return None


def tipo_do_mime(mime: str | None) -> str:
    """'imagem' | 'video' para a RPC. Formato recusado (image/webp...) conta como imagem."""
    return "imagem" if (mime or "").lower().startswith("image/") else "video"


def item(*, link_pasta: str, arquivo_drive_id: str, nome: str, tipo: str, conta: str, status: str,
         meta_id: str | None = None, etapa: str | None = None, detalhe: str | None = None,
         upado_em: str | None = None, pendencia_id: str | None = None) -> dict[str, Any]:
    """Um item de criativos_registrar_arquivos, com todos os campos do contrato."""
    if status not in STATUS:
        raise ValueError(f"status desconhecido: {status}")
    if status == "processando" and meta_id and not upado_em:
        # Já está na biblioteca (a Meta só não confirmou o fim do processamento): para o compliance é upado,
        # e o relógio das 48/72 h corre daqui (migration 20261118130000).
        upado_em = agora_iso()
    return {"link_pasta": link_pasta, "arquivo_drive_id": arquivo_drive_id, "nome": nome, "tipo": tipo,
            "conta": conta, "status": status, "meta_id": str(meta_id) if meta_id else None,
            "etapa": etapa, "detalhe": (detalhe or None) and detalhe[:500], "upado_em": upado_em,
            "pendencia_id": pendencia_id}


def item_ja_estava(*, link_pasta: str, arquivo_drive_id: str, nome: str, tipo: str, conta: str, linha,
                   pendencia_id: str | None = None) -> dict[str, Any]:
    """Arquivo pulado porque já estava em `enviados`: meta_id e data vêm da linha do SQLite."""
    return item(link_pasta=link_pasta, arquivo_drive_id=arquivo_drive_id, nome=nome, tipo=tipo, conta=conta,
                status="ja_estava", meta_id=linha["meta_id"] if linha is not None else None,
                upado_em=iso_do_sqlite(linha["enviado_em"]) if linha is not None else None,
                pendencia_id=pendencia_id)


class Registro:
    """Itens de um pedido (ou de uma pendência decidida) esperando para ir ao Supabase, num lote só.

    `pendencia_id` é carimbado em todo item; com ele, `pedido_id` pode ser None (o banco acha o pedido).
    `enviar` nunca levanta: falha de compliance não pode atrasar nem derrubar o upload.
    """

    def __init__(self, supa, pedido_id: str | None, *, pendencia_id: str | None = None):
        self.supa = supa
        self.pedido_id = pedido_id
        self.pendencia_id = pendencia_id
        self.itens: list[dict] = []

    def adicionar(self, **campos) -> None:
        self.itens.append(item(**campos, pendencia_id=self.pendencia_id))

    def adicionar_ja_estava(self, **campos) -> None:
        self.itens.append(item_ja_estava(**campos, pendencia_id=self.pendencia_id))

    def enviar(self) -> None:
        itens, self.itens = self.itens, []
        if not itens:
            return
        try:
            self.supa.registrar_arquivos(self.pedido_id, itens)
        except Exception:  # noqa: BLE001 - já é seguro por dentro; isto cobre um Supabase substituído/quebrado
            log.warning("compliance: não consegui registrar %d arquivo(s)", len(itens), exc_info=True)


# --- reação 🚀: vídeo upado na Meta + anúncio rodando/ativo ----------------------------------


@dataclass(frozen=True)
class EntregaElegivel:
    """Uma mensagem no grupo de criativos elegível para receber a reação 🚀."""
    grupo_jid: str
    mensagem_id: str
    instancia: str
    autor_jid: str | None
    pedido_id: str | None
    task_ids: tuple[str, ...]
    ad_ids: tuple[str, ...]


def _texto_nao_vazio(valor: Any) -> str:
    return str(valor).strip() if valor is not None else ""


def anuncio_rodando(ad: Any) -> bool:
    """True se o anúncio está efetivamente ativo/rodando na Meta (effective_status=ACTIVE em campanha e ad set)."""
    if not isinstance(ad, dict):
        return False
    if _texto_nao_vazio(ad.get("effective_status")).upper() != "ACTIVE":
        return False
    if not _texto_nao_vazio(ad.get("ad_id")):
        return False
    if "campaign_id" in ad and not _texto_nao_vazio(ad.get("campaign_id")):
        return False
    if "adset_id" in ad and not _texto_nao_vazio(ad.get("adset_id")):
        return False
    return True


def anuncio_ja_publicado(ad: Any) -> bool:
    """True se o anúncio está rodando agora ou já esteve ativo na Meta (ativo_primeiro_em)."""
    if anuncio_rodando(ad):
        return True
    if not isinstance(ad, dict):
        return False
    if not _texto_nao_vazio(ad.get("ad_id")) or not _texto_nao_vazio(ad.get("ativo_primeiro_em")):
        return False
    if "campaign_id" in ad and not _texto_nao_vazio(ad.get("campaign_id")):
        return False
    if "adset_id" in ad and not _texto_nao_vazio(ad.get("adset_id")):
        return False
    return True


def arquivo_upload_concluido(arq: Any) -> bool:
    """True se o arquivo já concluiu upload para a biblioteca da Meta e possui meta_id vinculado."""
    if not isinstance(arq, dict):
        return False
    if not _texto_nao_vazio(arq.get("meta_id")):
        return False
    status = _texto_nao_vazio(arq.get("status")).lower()
    if status in STATUS_UPADO:
        return True
    # Vídeo que venceu o prazo de polling (status='processando') mas já tem meta_id e conta como upado no
    # compliance (migration 20261118130000); se o payload marcar explicitamente upado=False, não conta.
    if status == "processando" and arq.get("upado") is not False:
        return True
    return False


def _envio_valido(entrega: dict[str, Any]) -> tuple[str, str, str, str | None] | None:
    envio = entrega.get("envio")
    if not isinstance(envio, dict):
        return None
    grupo_jid = _texto_nao_vazio(envio.get("grupo_jid"))
    mensagem_id = _texto_nao_vazio(envio.get("mensagem_id"))
    instancia = _texto_nao_vazio(envio.get("instancia"))
    if not (grupo_jid and mensagem_id and instancia):
        return None
    autor_jid = _texto_nao_vazio(envio.get("autor_jid")) or None
    return grupo_jid, mensagem_id, instancia, autor_jid


def _ja_reagida_no_banco(entrega: dict[str, Any]) -> bool:
    if _texto_nao_vazio(entrega.get("reacao_rodando_em")):
        return True
    pedido = entrega.get("pedido")
    return isinstance(pedido, dict) and _texto_nao_vazio(pedido.get("reacao")) == RODANDO


def entrega_pronta_para_reacao(entrega: Any) -> tuple[bool, list[str]]:
    """Confere o elo completo: ClickUp concluído <-> mensagem WhatsApp <-> upload na Meta <-> anúncio ativo.

    Devolve `(True, ad_ids_rodando)` quando todos os arquivos válidos da entrega estão upados na Meta e
    publicados, com pelo menos um anúncio efetivamente ACTIVE em campanha/ad set.
    """
    if not isinstance(entrega, dict):
        return False, []
    if not (_texto_nao_vazio(entrega.get("task_id")) and _texto_nao_vazio(entrega.get("completed_at"))):
        return False, []
    if _envio_valido(entrega) is None:
        return False, []
    if _ja_reagida_no_banco(entrega):
        return False, []
    pedido = entrega.get("pedido")
    if isinstance(pedido, dict):
        if _texto_nao_vazio(pedido.get("status")).lower() == "cancelado":
            return False, []
        if _texto_nao_vazio(pedido.get("reacao")) == CANCELADO:
            return False, []
    arquivos = entrega.get("arquivos")
    if not isinstance(arquivos, list):
        return False, []
    validos = [a for a in arquivos if isinstance(a, dict) and _texto_nao_vazio(a.get("status")).lower() != "descartado"]
    if not validos:
        return False, []
    ad_ids_rodando: list[str] = []
    for arq in validos:
        if not arquivo_upload_concluido(arq):
            return False, []
        anuncios_brutos = arq.get("anuncios")
        anuncios: list[Any] = anuncios_brutos if isinstance(anuncios_brutos, list) else []
        ativos = [_texto_nao_vazio(ad.get("ad_id")) for ad in anuncios if anuncio_rodando(ad)]
        if not ativos and not any(anuncio_ja_publicado(ad) for ad in anuncios):
            return False, []
        ad_ids_rodando.extend(ativos)
    unicos = list(dict.fromkeys(ad_ids_rodando))
    return (bool(unicos), unicos)


def selecionar_entregas_para_reagir(
    entregas: Iterable[dict[str, Any]],
    *,
    ja_reagiu: Callable[[str, str, str], bool] | None = None,
) -> list[EntregaElegivel]:
    """Agrupa entregas por mensagem do grupo (grupo_jid, mensagem_id) e devolve as prontas para 🚀.

    Se uma mensagem tiver mais de um card vinculado, só reage quando todos os cards da mensagem estiverem
    prontos, evitando reação prematura ou duplicada.
    """
    por_mensagem: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for entrega in entregas:
        if not isinstance(entrega, dict):
            continue
        envio = _envio_valido(entrega)
        if envio is None:
            continue
        chave = (envio[0], envio[1])
        por_mensagem.setdefault(chave, []).append(entrega)

    elegiveis: list[EntregaElegivel] = []
    for (grupo_jid, mensagem_id), grupo in por_mensagem.items():
        if ja_reagiu is not None and ja_reagiu(grupo_jid, mensagem_id, RODANDO):
            continue
        if any(_ja_reagida_no_banco(item) for item in grupo):
            continue
        ad_ids: list[str] = []
        task_ids: list[str] = []
        instancia = ""
        autor_jid: str | None = None
        pedido_id: str | None = None
        todos_prontos = True
        for item in grupo:
            ok, ads = entrega_pronta_para_reacao(item)
            if not ok:
                todos_prontos = False
                break
            envio = _envio_valido(item)
            assert envio is not None
            instancia = instancia or envio[2]
            autor_jid = autor_jid or envio[3]
            pedido = item.get("pedido")
            if pedido_id is None and isinstance(pedido, dict):
                pedido_id = _texto_nao_vazio(pedido.get("id")) or None
            task_ids.append(_texto_nao_vazio(item.get("task_id")))
            ad_ids.extend(ads)
        if not todos_prontos:
            continue
        elegiveis.append(EntregaElegivel(
            grupo_jid=grupo_jid,
            mensagem_id=mensagem_id,
            instancia=instancia,
            autor_jid=autor_jid,
            pedido_id=pedido_id,
            task_ids=tuple(dict.fromkeys(task_ids)),
            ad_ids=tuple(dict.fromkeys(ad_ids)),
        ))
    return elegiveis


def conferir_e_reagir_rodando(supa: Any, banco: Any, *, janela_dias: int = JANELA_REACAO_DIAS) -> int:
    """Confere entregas do compliance e dispara 🚀 (uma única vez por mensagem) para as que estão rodando.

    Nunca levanta em falha de RPC de compliance: a varredura de anúncios e o upload continuam normalmente.
    Devolve quantas reações novas foram enfileiradas nesta rodada.
    """
    try:
        entregas = supa.compliance_entregas(janela_dias=janela_dias)
    except ComplianceIndisponivel:
        return 0
    elegiveis = selecionar_entregas_para_reagir(entregas, ja_reagiu=banco.ja_reagiu)
    enviadas = 0
    for e in elegiveis:
        try:
            fila_id = supa.reagir_publicado(
                grupo_jid=e.grupo_jid,
                mensagem_id=e.mensagem_id,
                instancia=e.instancia,
                autor_jid=e.autor_jid,
                reacao=RODANDO,
                pedido_id=e.pedido_id,
                task_ids=e.task_ids,
                ad_ids=e.ad_ids,
            )
        except ComplianceIndisponivel as err:
            if err.ausente:
                break
            continue
        except Exception:  # noqa: BLE001 - falha em uma mensagem não impede as demais
            log.warning("compliance: erro ao enfileirar reação %s para %s", RODANDO, e.mensagem_id, exc_info=True)
            continue
        banco.registrar_reacao(
            grupo_jid=e.grupo_jid,
            mensagem_id=e.mensagem_id,
            reacao=RODANDO,
            instancia=e.instancia,
            pedido_id=e.pedido_id,
            task_ids=e.task_ids,
            ad_ids=e.ad_ids,
        )
        if fila_id is not None:
            enviadas += 1
            log.info("compliance: reação %s enfileirada (%s) para mensagem %s (%s) · tasks=%s · ads=%s",
                     RODANDO, fila_id, e.mensagem_id, e.grupo_jid, ",".join(e.task_ids), ",".join(e.ad_ids))
    return enviadas
