"""Subida automática agendada de campanhas tstauto (V2, pedido do Carlos, 10/12/2026).

Todos os dias a partir das 17h BRT (ou em catch-up se o serviço subir depois e faltar mais de 3 h para o
início), seleciona os vídeos novos no SQLite (`enviados`), filtra o que já foi usado, reprovado ou não
está pronto, agrupa por (título, creator) em conjuntos de até 5 anúncios, aplica reserva de página e teto
global do dia e monta as campanhas agendadas na Meta — tudo PAUSED até a ativação final.

Modos (`TSTAUTO_SUBIDA`):
  - `0`: desligada (a thread nem sobe)
  - `simular` (padrão): planeja e grava `simulado=true` no Supabase da dash; na Meta só faz leituras (GET).
    Única exceção: linhas REAIS (`simulado=false`) que sobraram de um modo anterior em `cancelar`, ou em
    `montando` com o interruptor desligado, ainda são pausadas/conferidas na Meta (direção sempre segura).
  - `pausado`: cria campanha, conjuntos e anúncios na Meta e fecha como `pausada` (nunca ativa). `pausada` é
    terminal: trocar para `1` no mesmo dia não replaneja (chave única) e os arquivos usados saem do pool.
  - `1`: fluxo completo (cria PAUSED e ativa ao terminar ou 30 min antes do início -> `agendada` -> `no_ar`)

CLI:
    python -m upload_meta.tstauto_subida                     # executa um ciclo com a config do ambiente
    python -m upload_meta.tstauto_subida --simular           # força modo simular
    python -m upload_meta.tstauto_subida --fumaca CONTA IDIOMA   # Fase 0 (cria PAUSED, mede ads_volume, apaga)
"""

from __future__ import annotations

import copy
import json
import logging
import re
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time as hora_dia, timedelta, timezone
from typing import Any

from .corpo import NOMES_DE_PESSOAS, creator, titulo, titulo_visivel
from .idioma import idiomas_do_nome
from .meta import ErroDaMeta, LimiteDaMeta, Meta, uso_da_meta
from .supabase import ErroDoSupabase
from .triagem import TriagemIndisponivel
from .tstauto import (
    BRT,
    GRUPO_PADRAO,
    LINK_DA_TELA,
    STATUS_ADS_BID,
    TAG_PADRAO,
    _filtrar_tracking_specs,
    _idioma,
    ler_data,
)

log = logging.getLogger(__name__)

FEEDER = "tstauto-subida"
MODOS_VALIDOS = frozenset({"0", "simular", "pausado", "1"})

TRAVA_CENTAVOS = 2000                  # US$ 20 por conjunto (fixo)
TETO_DIA_USD_PADRAO = 3200.0           # soma dos orçamentos reais do dia (todos os idiomas)
MARGEM_PAGINA_PADRAO = 50              # folga obrigatória abaixo do limite da página
JANELA_DIAS_PADRAO = 7                 # janela de enviados no SQLite
JANELA_MODELO_DIAS = 14                # janela de busca do modelo e do filtro (c)
HORA_PLANEJAMENTO_PADRAO = 17          # 17h BRT do dia anterior
IDADE_MINIMA_GRUPO_H = 2.0             # editor terminou de entregar
FOLGA_CATCHUP_H = 3.0                  # catch-up só se faltar > 3 h para o início
PRAZO_ATIVACAO_ANTES_MIN = 30          # ativa o que já ficou pronto 30 min antes do início
LIMITE_ATIVACAO_DEPOIS_H = 1.0         # depois de início + 1 h nunca ativa (-> erro)
ORCAMENTO_CICLO_S = 40.0
ORCAMENTO_CICLO_CHAMADAS = 150
USO_META_LIMITE_PCT = 75.0
PAUSA_CONTA_LIMITE_S = 600.0           # 10 min sem gastar tentativa
MAX_TENTATIVAS_ITEM = 3
MAX_TENTATIVAS_OBJETO = 3              # campanha e conjunto: erro depois de 3 POSTs falhos
ESPERA_REPOSTAR_MIN = 3                # tentando_em recente sem id -> espera a Meta indexar antes de repostar
MAX_FALHAS_PLANEJAMENTO = 3            # erro transitório no planejamento só vira `erro` depois de 3
FOLGA_FECHAMENTO_JANELA_MIN = 15       # ... ou quando faltar isto para fechar a janela (início - 3 h)
INTERVALO_LOG_TRIAGEM_S = 3600.0       # log de triagem ausente no máximo 1x/hora
AVISO_SEM_PROGRESSO_MIN = 60
INTERVALO_CICLO_S = 30.0
# Depois de um planejamento adiado (limite da Meta, leitura falha), espera antes de tentar de novo: tentar a cada
# ciclo relia o filtro (c) e o status dos vídeos a cada 30 s e mantinha o app no limite #4 (10/12/2026).
ESPERA_PLANEJAMENTO_ADIADO_S = 300
# Filtro (e): rodadas de reposição, tamanho do lote de status e validade do cache de status por vídeo.
RODADAS_FILTRO_E = 3
LOTE_STATUS_VIDEOS = 50
VALIDADE_STATUS_PRONTO_S = 3600.0
VALIDADE_STATUS_NAO_PRONTO_S = 600.0
VALIDADE_MINIATURA_S = 6 * 3600.0
ATRASO_INICIAL_S = 15.0
LOTE_IDS = 50

STATUS_RESERVADOS = frozenset({"montando", "agendada"})   # reserva de página
STATUS_TETO_DIA = frozenset({"montando", "agendada", "no_ar"})   # teto do dia (inclui o que já está no ar)
STATUS_NAO_APAGADOS_CAMPANHA = (
    "ACTIVE", "PAUSED", "PENDING_REVIEW", "DISAPPROVED", "PREAPPROVED",
    "PENDING_BILLING_INFO", "CAMPAIGN_PAUSED", "ADSET_PAUSED", "IN_PROCESS", "WITH_ISSUES",
)
STATUS_IGNORADOS_BUSCA = frozenset({"DELETED", "ARCHIVED"})
# Filtro (c): só os subcampos de vídeo do criativo, páginas de 100 (achado 2 da revisão).
CAMPOS_ANUNCIO_FILTRO_C = (
    "id,campaign_id,creative{video_id,object_story_spec{video_data{video_id},"
    "link_data{child_attachments{video_id}}},asset_feed_spec{videos{video_id}}}"
)
LIMITE_PAGINA_FILTRO_C = 100

CAMPOS_TARGETING_SO_LEITURA = frozenset({
    "effective_audience_network_positions",
    "id",
    "name",
    "status",
    "approximate_count_lower_bound",
    "approximate_count_upper_bound",
})

# 10/12/2026: a USD 01 foi bloqueada; ESP sobe só na USD 05 e FRA só na USD 04 (mesma regra do upload).
GRADE_PADRAO: dict[str, dict[str, Any]] = {
    "ESP": {"hora": "09:00", "conjuntos": 50, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]},
    "ING": {"hora": "10:00", "conjuntos": 50, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 02"]},
    "FRA": {"hora": "03:00", "conjuntos": 5, "anuncios": 5, "teto_usd": 100, "contas": ["USD 04"]},
}

PREFIXO_FALLBACK_IDIOMA: dict[str, str] = {
    "ESP": "Esp",
    "ING": "Ing",
    "FRA": "Fra",
    "ALE": "Ale",
    "ITA": "Ita",
    "JAP": "Jap",
    "HIN": "Hin",
    "KOR": "Kor",
    "PT": "Pt",
}

_RE_EXTENSAO = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_RE_TAG_E_RESTO = re.compile(r"(?i)[\s\-_·—–]*tstauto\d*.*$")
_RE_AUTO_E_RESTO = re.compile(r"(?i)[\s\-_·—–]*AUTO[\s\-_·—–]+\d{1,2}[./-]\d{1,2}.*$")
_RE_DATA_E_RESTO = re.compile(r"[\s\-_·—–]*\d{1,2}[./-]\d{1,2}(?:[./-]\d{2,4})?.*$")
_RE_HORA = re.compile(r"^(\d{1,2})(?::(\d{2}))?$")


# ── Exceções internas ─────────────────────────────────────────────────────────────────────────────

class ContaPausadaPorLimite(Exception):
    """Conta pausada por 10 min (LimiteDaMeta ou uso > 75%): para esta conta no ciclo sem gastar tentativa."""


class OrcamentoCicloEsgotado(Exception):
    """Chegou ao limite de tempo (40 s) ou chamadas (150) do ciclo; retoma no próximo."""


class PlanejamentoAdiado(Exception):
    """Uma leitura obrigatória do planejamento falhou (ex.: filtro (c)); nada é gravado e tenta no próximo ciclo."""


# ── Modelos de dados ──────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class GradeIdioma:
    idioma: str
    hora: str
    conjuntos: int
    anuncios: int
    teto_usd: float
    contas: tuple[str, ...]
    modelos: dict[str, str] = field(default_factory=dict)

    @property
    def horario(self) -> hora_dia:
        h, m = _parsear_hora(self.hora)
        return hora_dia(h, m)

    @property
    def teto_centavos(self) -> int:
        return int(round(self.teto_usd * 100))

    def inicio_no_dia(self, dia: date) -> datetime:
        return datetime.combine(dia, self.horario, tzinfo=BRT)

    def modelo_da_conta(self, conta: str) -> str | None:
        return self.modelos.get(conta)


@dataclass(frozen=True)
class ArquivoCandidato:
    arquivo_drive_id: str
    arquivo_nome: str
    md5: str | None
    enviado_em: datetime
    videos_por_conta: dict[str, str]
    titulo_chave: str
    titulo_visivel: str
    creator: str


@dataclass(frozen=True)
class ConjuntoSelecionado:
    ordem: int
    nome: str
    titulo_chave: str
    titulo_visivel: str
    creator: str
    arquivos: tuple[ArquivoCandidato, ...]


@dataclass(frozen=True)
class ResultadoSelecao:
    conjuntos: tuple[ConjuntoSelecionado, ...]
    sem_titulo_ou_creator: tuple[str, ...] = ()
    aguardando_2h: int = 0
    sobra_pool: int = 0


@dataclass(frozen=True)
class ModeloCampanha:
    campanha_id: str
    campanha_nome: str
    page_id: str
    campanha: dict[str, Any]
    conjunto: dict[str, Any]
    criativo: dict[str, Any]
    tracking_specs: list[dict[str, Any]] = field(default_factory=list)
    conversion_domain: str | None = None
    video_id_modelo: str | None = None


@dataclass
class PlanoConta:
    dia: date
    idioma: str
    conta: str
    prioridade: int
    inicio_em: datetime
    teto_usd: float
    page_id: str
    modelo: ModeloCampanha
    conjuntos: list[ConjuntoSelecionado]
    timezone_name: str | None = None
    cortados: int = 0

    @property
    def num_conjuntos(self) -> int:
        return len(self.conjuntos)

    @property
    def num_anuncios(self) -> int:
        return sum(len(c.arquivos) for c in self.conjuntos)

    @property
    def orcamento_centavos(self) -> int:
        return orcamento_campanha_centavos(self.num_conjuntos, self.teto_usd)


# ── Helpers puros ─────────────────────────────────────────────────────────────────────────────────

def _parsear_hora(texto: str) -> tuple[int, int]:
    m = _RE_HORA.match((texto or "").strip())
    if not m:
        raise ValueError(f"horário inválido: {texto!r} (use HH:MM ou HH)")
    h, mn = int(m.group(1)), int(m.group(2) or 0)
    if not (0 <= h <= 23 and 0 <= mn <= 59):
        raise ValueError(f"horário fora da faixa: {texto!r}")
    return h, mn


def ler_grade(bruto: str | dict[str, Any] | None = None) -> dict[str, GradeIdioma]:
    """Lê `TSTAUTO_GRADE` (JSON ou dict); vazio usa `GRADE_PADRAO`."""
    if bruto is None or (isinstance(bruto, str) and not bruto.strip()):
        mapa = GRADE_PADRAO
    elif isinstance(bruto, str):
        mapa = json.loads(bruto)
    else:
        mapa = bruto
    if not isinstance(mapa, dict) or not mapa:
        raise ValueError("TSTAUTO_GRADE tem de ser um objeto JSON não vazio")
    saida: dict[str, GradeIdioma] = {}
    for idioma_raw, cfg in mapa.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"TSTAUTO_GRADE[{idioma_raw!r}] tem de ser um objeto")
        idioma = str(idioma_raw).strip().upper()
        hora_str = str(cfg.get("hora") or "09:00").strip()
        h, m = _parsear_hora(hora_str)
        hora_fmt = f"{h:02d}:{m:02d}"
        conjuntos = int(cfg.get("conjuntos", 50))
        anuncios = int(cfg.get("anuncios", 5))
        teto_usd = float(cfg.get("teto_usd", 1000))
        if conjuntos <= 0 or anuncios <= 0 or teto_usd <= 0:
            raise ValueError(f"TSTAUTO_GRADE[{idioma}]: conjuntos, anuncios e teto_usd têm de ser > 0")
        contas_raw = cfg.get("contas") or []
        if not isinstance(contas_raw, list) or not contas_raw:
            raise ValueError(f"TSTAUTO_GRADE[{idioma}]: 'contas' tem de ser lista não vazia")
        contas: list[str] = []
        modelos: dict[str, str] = {}
        for item in contas_raw:
            if isinstance(item, str):
                nome_c = item.strip()
                if nome_c:
                    contas.append(nome_c)
            elif isinstance(item, dict) and item.get("conta"):
                nome_c = str(item["conta"]).strip()
                contas.append(nome_c)
                if item.get("modelo_campanha_id"):
                    modelos[nome_c] = str(item["modelo_campanha_id"]).strip()
            else:
                raise ValueError(f"TSTAUTO_GRADE[{idioma}]: conta inválida {item!r}")
        bruto_modelos = cfg.get("modelos")
        if isinstance(bruto_modelos, dict):
            for c_nome, m_id in bruto_modelos.items():
                if m_id:
                    modelos[str(c_nome).strip()] = str(m_id).strip()
        override = cfg.get("modelo_campanha_id")
        if isinstance(override, dict):
            for c_nome, m_id in override.items():
                if m_id:
                    modelos[str(c_nome).strip()] = str(m_id).strip()
        elif isinstance(override, str) and override.strip():
            for c_nome in contas:
                modelos.setdefault(c_nome, override.strip())
        saida[idioma] = GradeIdioma(
            idioma=idioma,
            hora=hora_fmt,
            conjuntos=conjuntos,
            anuncios=anuncios,
            teto_usd=teto_usd,
            contas=tuple(contas),
            modelos=modelos,
        )
    return saida


def sem_extensao(nome: str) -> str:
    return _RE_EXTENSAO.sub("", (nome or "").strip()).strip()


def _ler_utc(valor: Any) -> datetime | None:
    if isinstance(valor, datetime):
        return valor if valor.tzinfo else valor.replace(tzinfo=timezone.utc)
    if not valor:
        return None
    dt = ler_data(str(valor))
    if dt is not None:
        return dt.astimezone(timezone.utc)
    # SQLite datetime('now') -> 'YYYY-MM-DD HH:MM:SS'
    try:
        return datetime.strptime(str(valor).strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _juntar_detalhe(base: str | None, notas: Sequence[str]) -> str | None:
    """Junta o detalhe existente da subida com notas novas (` · `), sem repetir e cortado em 500."""
    partes = [p for p in [(base or "").strip(), *notas] if p]
    unicas = list(dict.fromkeys(partes))
    return " · ".join(unicas)[:500] or None


def orcamento_campanha_centavos(num_conjuntos: int, teto_usd: float) -> int:
    if num_conjuntos <= 0:
        return 0
    return min(TRAVA_CENTAVOS * int(num_conjuntos), int(round(teto_usd * 100)))


def gerar_nome_campanha(modelo_nome: str | None, *, idioma: str, dia: date, conta: str,
                        espelho: bool = False, tag: str = TAG_PADRAO, fumaca: bool = False) -> str:
    """`{prefixo do modelo antes da data/gestor}-AUTO-{dd.mm.aaaa} tstauto` (+ ` USD05` no espelho).
    Garante que `_idioma` da V1 devolve o idioma da grade; senão cai no fallback `{Esp|Ing|Fra}-AUTO-...`."""
    idioma_up = idioma.strip().upper()
    sufixo_espelho = f" {re.sub(r'[^A-Za-z0-9]+', '', conta).upper()}" if espelho else ""
    sufixo_fumaca = " FUMACA" if fumaca else ""
    data_txt = dia.strftime("%d.%m.%Y")

    prefixo = (modelo_nome or "").strip()
    prefixo = _RE_TAG_E_RESTO.sub("", prefixo).strip()
    prefixo = _RE_AUTO_E_RESTO.sub("", prefixo).strip()
    prefixo = _RE_DATA_E_RESTO.sub("", prefixo).strip()
    prefixo = prefixo.strip(" -_·—–")

    if prefixo:
        candidato = f"{prefixo}-AUTO-{data_txt} {tag}{sufixo_espelho}{sufixo_fumaca}"
        if _idioma(candidato, "", []) == idioma_up:
            return candidato

    base_idioma = PREFIXO_FALLBACK_IDIOMA.get(idioma_up, idioma_up.title())
    return f"{base_idioma}-AUTO-{data_txt} {tag}{sufixo_espelho}{sufixo_fumaca}"


def extrair_videos_de_anuncio(ad: dict[str, Any]) -> set[str]:
    """Extrai todos os `video_id` referenciados pelo criativo de um anúncio (video_data + asset_feed_spec)."""
    ids: set[str] = set()
    cr = ad.get("creative") or {}
    if not isinstance(cr, dict):
        return ids
    if cr.get("video_id"):
        ids.add(str(cr["video_id"]))
    oss = cr.get("object_story_spec") or {}
    if isinstance(oss, dict):
        vd = oss.get("video_data") or {}
        if isinstance(vd, dict) and vd.get("video_id"):
            ids.add(str(vd["video_id"]))
        ld = oss.get("link_data") or {}
        if isinstance(ld, dict):
            for att in ld.get("child_attachments") or []:
                if isinstance(att, dict) and att.get("video_id"):
                    ids.add(str(att["video_id"]))
    afs = cr.get("asset_feed_spec") or {}
    if isinstance(afs, dict):
        for v in afs.get("videos") or []:
            if isinstance(v, dict) and v.get("video_id"):
                ids.add(str(v["video_id"]))
    return ids


def escolher_video_para_conta(arquivo: ArquivoCandidato, conta: str,
                              ordem_contas: Sequence[str] = ()) -> str | None:
    """Prefere o vídeo do arquivo já upado na própria conta; senão o de outra conta."""
    if conta in arquivo.videos_por_conta:
        return arquivo.videos_por_conta[conta]
    for c in ordem_contas:
        if c in arquivo.videos_por_conta:
            return arquivo.videos_por_conta[c]
    for c in sorted(arquivo.videos_por_conta):
        return arquivo.videos_por_conta[c]
    return None


def limpar_targeting(targeting: dict[str, Any] | None) -> dict[str, Any]:
    """Copia o targeting do modelo removendo campos só-leitura e valores nulos."""
    if not isinstance(targeting, dict):
        return {}
    copia = copy.deepcopy(targeting)
    for k in list(copia.keys()):
        if k in CAMPOS_TARGETING_SO_LEITURA or copia[k] is None:
            copia.pop(k, None)
    return copia


def _limpar_asset_feed_spec(afs_orig: dict[str, Any] | None) -> dict[str, Any] | None:
    """Copia `asset_feed_spec` do modelo sem `videos`, `images` e `adlabels` de mídia."""
    if not isinstance(afs_orig, dict) or not afs_orig:
        return None
    afs = copy.deepcopy(afs_orig)
    labels_midia: set[str] = set()
    for chave_midia in ("videos", "images"):
        itens = afs.pop(chave_midia, None) or []
        if isinstance(itens, list):
            for it in itens:
                if isinstance(it, dict):
                    for lbl in it.get("adlabels") or []:
                        if isinstance(lbl, dict) and lbl.get("name"):
                            labels_midia.add(str(lbl["name"]))
    if labels_midia:
        if isinstance(afs.get("adlabels"), list):
            afs["adlabels"] = [
                lbl for lbl in afs["adlabels"]
                if not (isinstance(lbl, dict) and str(lbl.get("name") or "") in labels_midia)
            ]
            if not afs["adlabels"]:
                afs.pop("adlabels", None)
        if isinstance(afs.get("asset_customization_rules"), list):
            novas_regras = []
            for regra in afs["asset_customization_rules"]:
                if not isinstance(regra, dict):
                    continue
                limpa = dict(regra)
                for campo_lbl in ("video_label", "image_label"):
                    val = limpa.get(campo_lbl)
                    if isinstance(val, dict) and str(val.get("name") or "") in labels_midia:
                        limpa.pop(campo_lbl, None)
                if any(k.endswith("_label") for k in limpa):
                    novas_regras.append(limpa)
            if novas_regras:
                afs["asset_customization_rules"] = novas_regras
            else:
                afs.pop("asset_customization_rules", None)
    # Remove chaves vazias restantes se não sobrou nada útil de texto/link/CTA
    tem_conteudo = any(
        bool(afs.get(k))
        for k in ("bodies", "titles", "descriptions", "link_urls", "call_to_action_types", "call_to_actions")
    )
    return afs if tem_conteudo else None


def montar_criativo_subida(criativo_modelo: dict[str, Any], *, video_id: str,
                           image_url: str, nome_anuncio: str) -> dict[str, Any]:
    """Monta o payload de `/{act}/adcreatives` para um anúncio da V2.

    Copia do modelo: page_id, instagram_user_id, CTA tipo+link, asset_feed_spec (sem videos/images/adlabels
    de mídia), message, url_tags, degrees_of_freedom_spec. Usa video_id do item + image_url da miniatura
    preferida, sempre SEM image_hash.
    """
    oss_orig = criativo_modelo.get("object_story_spec")
    if not isinstance(oss_orig, dict) or not oss_orig.get("page_id"):
        raise ErroDaMeta("modelo sem object_story_spec.page_id")
    vd_orig = oss_orig.get("video_data") if isinstance(oss_orig.get("video_data"), dict) else {}

    vd: dict[str, Any] = {
        "video_id": str(video_id),
        "image_url": str(image_url),
    }
    # Nunca copiar image_hash do modelo
    if vd_orig.get("call_to_action"):
        cta_orig = copy.deepcopy(vd_orig["call_to_action"])
        cta: dict[str, Any] = {}
        if cta_orig.get("type"):
            cta["type"] = cta_orig["type"]
        val_orig = cta_orig.get("value")
        if isinstance(val_orig, dict):
            val = {k: v for k, v in val_orig.items() if k in ("link", "link_format", "link_caption") and v is not None}
            if val:
                cta["value"] = val
        if cta:
            vd["call_to_action"] = cta
    for campo_vd in ("message", "title", "link_description"):
        if vd_orig.get(campo_vd) is not None:
            vd[campo_vd] = vd_orig[campo_vd]

    oss: dict[str, Any] = {"page_id": str(oss_orig["page_id"]), "video_data": vd}
    for campo_ig in ("instagram_user_id", "instagram_actor_id"):
        if oss_orig.get(campo_ig):
            oss[campo_ig] = str(oss_orig[campo_ig])

    payload: dict[str, Any] = {"name": nome_anuncio, "object_story_spec": oss}
    afs = _limpar_asset_feed_spec(criativo_modelo.get("asset_feed_spec"))
    if afs:
        payload["asset_feed_spec"] = afs
    for campo in ("url_tags", "degrees_of_freedom_spec"):
        if criativo_modelo.get(campo) is not None:
            payload[campo] = copy.deepcopy(criativo_modelo[campo])
    return payload


# ── Seleção pura ──────────────────────────────────────────────────────────────────────────────────

def selecionar(
    enviados: Sequence[Any],
    *,
    idioma: str,
    agora: datetime,
    janela_dias: int = JANELA_DIAS_PADRAO,
    max_conjuntos: int = 50,
    max_anuncios: int = 5,
    ja_em_subidas_reais: set[str] | frozenset[str] = frozenset(),
    ja_com_anuncio_clickup: set[str] | frozenset[str] = frozenset(),
    videos_em_tstauto: set[str] | frozenset[str] = frozenset(),
    verificar_triagem: Callable[[str, str], Any] | None = None,
    videos_prontos: set[str] | frozenset[str] | None = None,
    pessoas: frozenset[str] = NOMES_DE_PESSOAS,
    idade_minima_h: float = IDADE_MINIMA_GRUPO_H,
) -> ResultadoSelecao:
    """Seleção pura de conjuntos para (dia, idioma), compartilhada pelas contas do idioma.

    Ordem de filtros e regras (seção 3 do plano):
    - `enviados` tipo vídeo nos últimos `janela_dias`, idioma único no nome == `idioma`.
    - Dedup por `arquivo_drive_id` e `md5`.
    - Exclui: (a) já em `tstauto_subidas_itens` real (status != 'cortado'); (b) em `anuncios_por_arquivo`;
      (c) vídeo em campanha tstauto (últimos 14d), mapeando vídeo -> arquivo via `enviados` de TODAS as contas;
      (d) corpo reprovado na triagem; (e) vídeo não `ready`.
    - Agrupa por (título, creator `…XYZnnn` sem `XYZnnn`); sem título/creator fica fora.
    - Só entram grupos cujo arquivo mais novo tenha >= `idade_minima_h` (2 h).
    - Split em blocos de até `max_anuncios` (5).
    - FIFO pelo grupo mais antigo; corta em `max_conjuntos`.
    """
    idioma_up = idioma.strip().upper()
    agora_utc = agora.astimezone(timezone.utc) if agora.tzinfo else agora.replace(tzinfo=timezone.utc)
    limite_envio = agora_utc - timedelta(days=janela_dias)
    idade_minima = timedelta(hours=idade_minima_h)

    linhas = [dict(r) for r in enviados]

    # Mapa global de todas as contas (inclusive fora da janela de 7d) para mapear (c) e coletar vídeos do mesmo arquivo.
    excluidos_drive: set[str] = set(str(x) for x in ja_em_subidas_reais) | set(str(x) for x in ja_com_anuncio_clickup)
    excluidos_md5: set[str] = set()
    videos_por_drive: dict[str, dict[str, str]] = {}
    videos_por_md5: dict[str, dict[str, str]] = {}

    for r in linhas:
        if str(r.get("tipo") or "").lower() != "video":
            continue
        did = str(r.get("arquivo_drive_id") or "").strip()
        md5 = str(r.get("md5") or "").strip() or None
        conta = str(r.get("conta") or "").strip()
        mid = str(r.get("meta_id") or "").strip()
        if not did or not mid:
            continue
        if mid in videos_em_tstauto:
            excluidos_drive.add(did)
            if md5:
                excluidos_md5.add(md5)
        if did in excluidos_drive and md5:
            excluidos_md5.add(md5)
        if videos_prontos is None or mid in videos_prontos:
            videos_por_drive.setdefault(did, {})[conta] = mid
            if md5:
                videos_por_md5.setdefault(md5, {})[conta] = mid

    # Segunda passada para propagar exclusões de md5 <-> drive_id
    for r in linhas:
        if str(r.get("tipo") or "").lower() != "video":
            continue
        did = str(r.get("arquivo_drive_id") or "").strip()
        md5 = str(r.get("md5") or "").strip() or None
        if md5 and md5 in excluidos_md5 and did:
            excluidos_drive.add(did)
        elif did and did in excluidos_drive and md5:
            excluidos_md5.add(md5)

    # Coleta candidatos dentro da janela de dias com idioma único igual ao idioma da grade
    por_chave_arquivo: dict[str, dict[str, Any]] = {}
    for r in linhas:
        if str(r.get("tipo") or "").lower() != "video":
            continue
        did = str(r.get("arquivo_drive_id") or "").strip()
        md5 = str(r.get("md5") or "").strip() or None
        nome = str(r.get("arquivo_nome") or "").strip()
        enviado_em = _ler_utc(r.get("enviado_em"))
        if not did or not nome or enviado_em is None or enviado_em < limite_envio:
            continue
        idiomas = idiomas_do_nome(nome)
        if len(idiomas) != 1 or idiomas[0] != idioma_up:
            continue
        if did in excluidos_drive or (md5 and md5 in excluidos_md5):
            continue
        chave = f"md5:{md5}" if md5 else f"did:{did}"
        atual = por_chave_arquivo.get(chave)
        if atual is None or enviado_em < atual["enviado_em"]:
            por_chave_arquivo[chave] = {
                "arquivo_drive_id": did,
                "arquivo_nome": nome,
                "md5": md5,
                "enviado_em": enviado_em,
            }

    sem_titulo_ou_creator: list[str] = []
    grupos: dict[tuple[str, str], list[ArquivoCandidato]] = {}

    for reg in por_chave_arquivo.values():
        did = reg["arquivo_drive_id"]
        md5 = reg["md5"]
        nome = reg["arquivo_nome"]
        videos: dict[str, str] = {}
        if md5 and md5 in videos_por_md5:
            videos.update(videos_por_md5[md5])
        if did in videos_por_drive:
            videos.update(videos_por_drive[did])
        if not videos:
            # Filtro (e): nenhum vídeo ready para este arquivo
            continue
        if verificar_triagem is not None:
            bloqueio = verificar_triagem(nome, idioma_up)
            if bloqueio is not None:
                continue
        tit_chave = titulo(nome, pessoas)
        tit_vis = titulo_visivel(nome, pessoas)
        cr = creator(nome)
        if not tit_chave or not tit_vis or not cr:
            sem_titulo_ou_creator.append(nome)
            log.info("tstauto-subida: ignorado sem título ou creator (%s): %s", idioma_up, nome)
            continue
        arq = ArquivoCandidato(
            arquivo_drive_id=did,
            arquivo_nome=nome,
            md5=md5,
            enviado_em=reg["enviado_em"],
            videos_por_conta=videos,
            titulo_chave=tit_chave,
            titulo_visivel=tit_vis,
            creator=cr,
        )
        grupos.setdefault((tit_chave, cr), []).append(arq)

    # Filtra grupos novos (< 2h) e ordena por FIFO (arquivo mais antigo do grupo)
    grupos_elegiveis: list[tuple[datetime, str, str, list[ArquivoCandidato]]] = []
    aguardando_2h = 0
    for (tit_chave, cr), arqs in grupos.items():
        arqs.sort(key=lambda a: (a.enviado_em, a.arquivo_drive_id))
        mais_novo = max(a.enviado_em for a in arqs)
        if (agora_utc - mais_novo) < idade_minima:
            aguardando_2h += 1
            continue
        mais_antigo = arqs[0].enviado_em
        grupos_elegiveis.append((mais_antigo, tit_chave, cr, arqs))

    grupos_elegiveis.sort(key=lambda g: (g[0], g[1], g[2]))

    todos_conjuntos: list[tuple[str, str, str, tuple[ArquivoCandidato, ...]]] = []
    for _, tit_chave, cr, arqs in grupos_elegiveis:
        tit_vis = arqs[0].titulo_visivel
        for i in range(0, len(arqs), max_anuncios):
            bloco = tuple(arqs[i:i + max_anuncios])
            todos_conjuntos.append((tit_chave, tit_vis, cr, bloco))

    cortados_pool = max(0, len(todos_conjuntos) - max_conjuntos)
    escolhidos: list[ConjuntoSelecionado] = []
    for ordem, (tit_chave, tit_vis, cr, bloco) in enumerate(todos_conjuntos[:max_conjuntos], start=1):
        escolhidos.append(ConjuntoSelecionado(
            ordem=ordem,
            nome=f"{tit_vis}-{cr} #{ordem:02d}",
            titulo_chave=tit_chave,
            titulo_visivel=tit_vis,
            creator=cr,
            arquivos=bloco,
        ))

    return ResultadoSelecao(
        conjuntos=tuple(escolhidos),
        sem_titulo_ou_creator=tuple(sem_titulo_ou_creator),
        aguardando_2h=aguardando_2h,
        sobra_pool=cortados_pool,
    )


# ── Reserva de página e teto global do dia (funções puras) ───────────────────────────────────────

def _contar_anuncios_linha_existente(linha: dict[str, Any]) -> int:
    return max(0, int(linha.get("anuncios") or 0))


def _orcamento_linha_existente(linha: dict[str, Any]) -> int:
    return max(0, int(linha.get("orcamento_centavos") or 0))


def aplicar_reserva_e_teto(
    planos: list[PlanoConta],
    *,
    volume_por_pagina: dict[str, tuple[int, int]],
    linhas_reservadas_existentes: Sequence[dict[str, Any]],
    margem_pagina: int = MARGEM_PAGINA_PADRAO,
    teto_dia_usd: float = TETO_DIA_USD_PADRAO,
) -> None:
    """Aplica reserva de página e teto global do dia nos `planos` in-place.

    Ordem de prioridade (quem reserva primeiro): início mais cedo, menor prioridade de conta, idioma, conta.
    Ordem única de corte (quem perde primeiro): início mais tarde, menor prioridade de conta, conjuntos do fim.
    """
    teto_dia_centavos = max(0, int(round(teto_dia_usd * 100)))

    # Soma existente (linhas reais; nunca simulado nem pausada):
    # - página: montando/agendada (o que está no ar já aparece no ads_volume lido);
    # - teto do dia: montando/agendada/no_ar do MESMO dia (no_ar continua gastando).
    reservado_pagina: dict[str, int] = {}
    gasto_por_dia: dict[date, int] = {}
    for ln in linhas_reservadas_existentes:
        if ln.get("simulado"):
            continue
        st = ln.get("status")
        if st not in STATUS_TETO_DIA:
            continue
        pid = str(ln.get("page_id") or "")
        if pid and st in STATUS_RESERVADOS:
            reservado_pagina[pid] = reservado_pagina.get(pid, 0) + _contar_anuncios_linha_existente(ln)
        dia_raw = ln.get("dia")
        if dia_raw:
            try:
                d = dia_raw if isinstance(dia_raw, date) else date.fromisoformat(str(dia_raw)[:10])
                gasto_por_dia[d] = gasto_por_dia.get(d, 0) + _orcamento_linha_existente(ln)
            except ValueError:
                pass

    # Ordena planos pela prioridade de reserva (mais cedo primeiro, prioridade menor primeiro)
    ordenados = sorted(planos, key=lambda p: (p.inicio_em, p.prioridade, p.idioma, p.conta))

    for plano in ordenados:
        pid = plano.page_id
        # 1) Corte por reserva de página (conjuntos inteiros do fim). Página sem ads_volume lido = sem espaço
        #    (fail-closed: nunca sobe sem saber quanto cabe).
        if pid in volume_por_pagina:
            rodando, limite = volume_por_pagina[pid]
            livre = limite - rodando - margem_pagina - reservado_pagina.get(pid, 0)
        else:
            livre = 0
        while plano.conjuntos and plano.num_anuncios > livre:
            removido = plano.conjuntos.pop()
            plano.cortados += len(removido.arquivos)

        # 2) Corte por teto global do dia (conjuntos inteiros do fim)
        usado_dia = gasto_por_dia.get(plano.dia, 0)
        saldo_dia = teto_dia_centavos - usado_dia
        while plano.conjuntos and plano.orcamento_centavos > saldo_dia:
            removido = plano.conjuntos.pop()
            plano.cortados += len(removido.arquivos)

        # Atualiza acumuladores com o que restou neste plano
        if plano.conjuntos:
            if pid:
                reservado_pagina[pid] = reservado_pagina.get(pid, 0) + plano.num_anuncios
            gasto_por_dia[plano.dia] = gasto_por_dia.get(plano.dia, 0) + plano.orcamento_centavos


def janela_de_planejamento_aberta(dia: date, inicio_em: datetime, agora: datetime, *,
                                  hora_planejamento: int = HORA_PLANEJAMENTO_PADRAO,
                                  minuto_planejamento: int = 0) -> bool:
    """True se estamos entre 17h BRT do dia anterior e (inicio_em - 3h)."""
    agora_brt = agora.astimezone(BRT)
    inicio_brt = inicio_em.astimezone(BRT)
    abertura = datetime.combine(dia - timedelta(days=1), hora_dia(hora_planejamento, minuto_planejamento), tzinfo=BRT)
    fechamento = inicio_brt - timedelta(hours=FOLGA_CATCHUP_H)
    return abertura <= agora_brt < fechamento


# ── Cliente Meta para subida ──────────────────────────────────────────────────────────────────────

def _extrair_volume_pagina(resposta: dict[str, Any], page_id: str) -> tuple[int, int] | None:
    """Extrai `(rodando, limite)` de `/{act}/ads_volume?show_breakdown_by_actor=true` para a `page_id`."""
    dados = resposta.get("data") or []
    candidatos: list[dict[str, Any]] = []
    for item in dados:
        if not isinstance(item, dict):
            continue
        candidatos.append(item)
        for sub in item.get("ads_volume_limit_info") or []:
            if isinstance(sub, dict):
                candidatos.append(sub)
        for sub in item.get("breakdown") or []:
            if isinstance(sub, dict):
                candidatos.append(sub)

    def _ler_par(d: dict[str, Any]) -> tuple[int, int] | None:
        rod = d.get("ads_running_or_in_review_count")
        lim = d.get("limit_on_ads_running_or_in_review")
        if rod is None:
            rod = d.get("current_ads_count")
        if lim is None:
            lim = d.get("max_ads_limit")
        if rod is not None and lim is not None:
            return int(rod), int(lim)
        return None

    # Primeiro procura match exato por actor_id / page_id
    for item in candidatos:
        ator = str(item.get("actor_id") or item.get("page_id") or "")
        if ator and ator == str(page_id):
            par = _ler_par(item)
            if par is not None:
                return par

    # Fallback só quando a resposta tem UMA única entrada e ela não diz o ator: com mais de uma, uma entrada
    # sem actor_id pode ser o total da conta e não o da página (achado 6 da revisão).
    if len(candidatos) == 1 and not candidatos[0].get("actor_id") and not candidatos[0].get("page_id"):
        return _ler_par(candidatos[0])
    return None


# Beneficiário/pagador (DSA da UE e regulações regionais, ex. Malásia): sem eles a Meta recusa o conjunto com
# público mundial (código 100/3858081, visto na Fase 0 em 10/12/2026). Copiados do conjunto modelo.
CAMPOS_REGULATORIOS_CONJUNTO = ("dsa_beneficiary", "dsa_payor", "regional_regulated_categories",
                                "regional_regulation_identities")


def _serializar_form_meta(dados: dict[str, Any]) -> dict[str, str]:
    saida: dict[str, str] = {}
    for k, v in dados.items():
        if v is None:
            continue
        if isinstance(v, bool):
            saida[k] = "true" if v else "false"
        elif isinstance(v, (dict, list)):
            saida[k] = json.dumps(v, ensure_ascii=False)
        else:
            saida[k] = str(v)
    return saida


class MetaSubida:
    """Operações na Graph API para a subida V2, com controle de uso (>75%), pausa por conta e orçamento."""

    def __init__(self, meta: Meta, *, relogio: Callable[[], float] = time.monotonic,
                 max_chamadas_ciclo: int = ORCAMENTO_CICLO_CHAMADAS,
                 max_segundos_ciclo: float = ORCAMENTO_CICLO_S):
        self.meta = meta
        self._relogio = relogio
        self.max_chamadas_ciclo = max_chamadas_ciclo
        self.max_segundos_ciclo = max_segundos_ciclo
        self.pausada_ate: dict[str, float] = {}
        self.chamadas_no_ciclo: int = 0
        self.maior_uso_pct: float = 0.0
        self._inicio_ciclo: float = relogio()
        self.ultimo_volume_bruto: dict[str, Any] | None = None

    def iniciar_ciclo(self) -> None:
        self.chamadas_no_ciclo = 0
        self.maior_uso_pct = 0.0
        self._inicio_ciclo = self._relogio()

    def verificar_orcamento(self) -> None:
        if self.chamadas_no_ciclo >= self.max_chamadas_ciclo:
            raise OrcamentoCicloEsgotado(f"limite de {self.max_chamadas_ciclo} chamadas atingido")
        if (self._relogio() - self._inicio_ciclo) >= self.max_segundos_ciclo:
            raise OrcamentoCicloEsgotado(f"limite de {self.max_segundos_ciclo:.0f}s atingido")

    def conta_pausada(self, conta: str) -> bool:
        ate = self.pausada_ate.get(conta)
        if ate is None:
            return False
        if self._relogio() >= ate:
            self.pausada_ate.pop(conta, None)
            return False
        return True

    def pausar_conta(self, conta: str, segundos: float = PAUSA_CONTA_LIMITE_S) -> None:
        self.pausada_ate[conta] = self._relogio() + segundos

    def _chamar(self, metodo: str, caminho: str, *, conta: str | None = None,
                data: dict[str, Any] | None = None, params: dict[str, Any] | None = None,
                url_pronta: str | None = None, tentativas: int = 4,
                checar_orcamento: bool = True, freio_uso: bool = True) -> dict[str, Any]:
        """Uma chamada à Graph API com o freio de uso por conta.

        O freio (conta pausada por 10 min) só barra ANTES de chamar, ou depois de um GET. Uma escrita
        (POST) que a Meta aceitou nunca vira exceção por causa do uso: o resultado (id criado) volta para
        quem chamou e a conta só fica marcada como pausada para as próximas chamadas.
        `freio_uso=False` (caminhos de segurança: pausar, conferir, desfazer corrida, apagar fumaça) ignora
        a pausa da conta e nunca lança `ContaPausadaPorLimite`."""
        if freio_uso and conta and self.conta_pausada(conta):
            raise ContaPausadaPorLimite(f"{conta} pausada por limite de uso da Meta")
        if checar_orcamento:
            self.verificar_orcamento()
        self.chamadas_no_ciclo += 1
        try:
            resp = self.meta._resposta(
                metodo, caminho,
                data=_serializar_form_meta(data) if data is not None else None,
                params=params, url_pronta=url_pronta, tentativas=tentativas,
            )
        except LimiteDaMeta:
            if conta:
                self.pausar_conta(conta)
            raise
        uso = uso_da_meta(resp.headers)
        if uso is not None:
            self.maior_uso_pct = max(self.maior_uso_pct, float(uso))
            if uso > USO_META_LIMITE_PCT and conta:
                self.pausar_conta(conta)
                log.warning("tstauto-subida: uso da Meta %.1f%% > %.0f%% na %s; pausando conta por 10 min",
                            uso, USO_META_LIMITE_PCT, conta)
                if freio_uso and metodo == "GET":
                    raise ContaPausadaPorLimite(f"uso da Meta {uso:.1f}% > {USO_META_LIMITE_PCT:.0f}%")
        return resp.json()

    def _todas(self, caminho: str, params: dict[str, Any], *, conta: str | None = None,
               checar_orcamento: bool = True, freio_uso: bool = True) -> list[dict[str, Any]]:
        saida: list[dict[str, Any]] = []
        proxima = None
        while True:
            corpo = self._chamar("GET", caminho, conta=conta, params=params, url_pronta=proxima,
                                 checar_orcamento=checar_orcamento, freio_uso=freio_uso)
            saida += corpo.get("data") or []
            proxima = (corpo.get("paging") or {}).get("next")
            if not proxima:
                return saida

    def status_conta(self, act: str, *, conta: str | None = None) -> dict[str, Any]:
        return self._chamar("GET", act, conta=conta,
                            params={"fields": "account_status,disable_reason,timezone_name"})

    def volume_pagina(self, act: str, page_id: str, *, conta: str | None = None,
                      checar_orcamento: bool = True, freio_uso: bool = True) -> tuple[int, int] | None:
        """`(rodando, limite)` da página ou None se a resposta não traz a página (o JSON bruto fica em
        `ultimo_volume_bruto` para a Fase 0 registrar)."""
        # Sem `fields` a Meta não devolve o limite (visto na Fase 0, 10/12/2026): pedir explicitamente.
        corpo = self._chamar("GET", f"{act}/ads_volume", conta=conta,
                             params={"show_breakdown_by_actor": "true",
                                     "fields": "actor_id,actor_name,ads_running_or_in_review_count,"
                                               "limit_on_ads_running_or_in_review"},
                             checar_orcamento=checar_orcamento, freio_uso=freio_uso)
        self.ultimo_volume_bruto = corpo
        return _extrair_volume_pagina(corpo, page_id)

    def zerar_trava(self, adset_id: str, *, conta: str | None = None, **opcoes) -> None:
        """`daily_min_spend_target=0`. A Meta limita mudanças no mesmo conjunto a 1 a cada 30 s (#613/4841018,
        visto na Fase 0 logo após a ativação): nesse caso espera 31 s e tenta uma vez mais."""
        try:
            self.atualizar_objeto(adset_id, {"daily_min_spend_target": 0}, conta=conta, **opcoes)
        except ErroDaMeta as e:
            if "613" not in str(e):
                raise
            self.meta._dormir(31)
            self.atualizar_objeto(adset_id, {"daily_min_spend_target": 0}, conta=conta, **opcoes)

    def campanhas_tstauto_recentes(self, act: str, tag: str, desde: datetime, *,
                                   conta: str | None = None) -> list[dict[str, Any]]:
        """Campanhas com `tag` no nome (inclui `tstauto2`) em qualquer status não apagado, criadas nos últimos 14d."""
        linhas = self._todas(f"{act}/campaigns", {
            "fields": "id,name,status,effective_status,created_time,objective,bid_strategy,"
                      "special_ad_categories,buying_type",
            "effective_status": json.dumps(list(STATUS_NAO_APAGADOS_CAMPANHA)),
            "filtering": json.dumps([{"field": "name", "operator": "CONTAIN", "value": tag}]),
            "limit": "200",
        }, conta=conta)
        desde_utc = desde.astimezone(timezone.utc)
        saida: list[dict[str, Any]] = []
        for c in linhas:
            nome = str(c.get("name") or "")
            if tag.lower() not in nome.lower():
                continue
            if "fumaca" in nome.lower():
                continue
            if str(c.get("status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            if str(c.get("effective_status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            criada = ler_data(c.get("created_time"))
            if criada is not None and criada.astimezone(timezone.utc) < desde_utc:
                continue
            saida.append(c)
        saida.sort(key=lambda c: c.get("created_time") or "", reverse=True)
        return saida

    def anuncios_das_campanhas(self, act: str, campaign_ids: list[str], *,
                               conta: str | None = None) -> list[dict[str, Any]]:
        """Anúncios das campanhas (filtro (c)) pedindo SÓ os subcampos de vídeo: com object_story_spec e
        asset_feed_spec inteiros a Meta respondia 500 em metade das páginas (meta.py, 18/11/2026).
        Qualquer erro sobe para quem chamou (o planejamento aborta: fail-closed)."""
        if not campaign_ids:
            return []
        saida: list[dict[str, Any]] = []
        for i in range(0, len(campaign_ids), LOTE_IDS):
            lote = campaign_ids[i:i + LOTE_IDS]
            saida += self._todas(f"{act}/ads", {
                "fields": CAMPOS_ANUNCIO_FILTRO_C,
                "effective_status": json.dumps(list(STATUS_ADS_BID)),
                "filtering": json.dumps([{"field": "campaign.id", "operator": "IN", "value": lote}]),
                "limit": str(LIMITE_PAGINA_FILTRO_C),
            }, conta=conta)
        return saida

    def estados_dos_videos(self, ids: list[str]) -> dict[str, Any]:
        if not ids:
            return {}
        # Conta uma chamada por id: lote com vídeo da biblioteca da USD 01 dá 400 e o Meta.estados_dos_videos
        # cai para uma chamada por vídeo (e o limite do app conta por id de qualquer forma).
        self.chamadas_no_ciclo += len(ids)
        if len(ids) == 1:
            # `GET /?ids=<um>&fields=status` dá 400 para vídeo da biblioteca de conta desativada (USD 01, 10/12),
            # e o Meta.estados_dos_videos marca lote de 1 como 'processing' sem tentar o GET direto, que funciona.
            vid = str(ids[0])
            try:
                return {vid: self.meta._estado_do_video(vid)}
            except LimiteDaMeta:
                raise
            except ErroDaMeta as e:
                return {vid: e if "falhou no processamento" in str(e) else "processing"}
        return self.meta.estados_dos_videos(ids)

    def videos_da_conta(self, act: str, ids: Sequence[str], *,
                        conta: str | None = None) -> dict[str, tuple[str, str | None]]:
        """Status (`video_status`) e miniatura preferida pela borda `/{act}/advideos` filtrada por id.

        A borda da conta de anúncio entra no limite da conta (BUC); ler o nó do vídeo (`/{id}`, `/?ids=`,
        `/{id}/thumbnails`) entra no limite do APP, que no tier development_access vive estourado pela
        conferência de processamento dos uploads (#4, 10/12/2026). Só devolve os vídeos da biblioteca de `act`."""
        saida: dict[str, tuple[str, str | None]] = {}
        unicos = list(dict.fromkeys(str(x) for x in ids if x))
        for i in range(0, len(unicos), 50):
            lote = unicos[i:i + 50]
            # Uma página só (o lote cabe nela): se a Meta ignorasse o filtro, paginar leria a biblioteca inteira.
            corpo = self._chamar("GET", f"{act}/advideos", conta=conta, params={
                "fields": "id,status,thumbnails{uri,is_preferred}",
                "filtering": json.dumps([{"field": "id", "operator": "IN", "value": lote}]),
                "limit": str(len(lote)),
            })
            for v in corpo.get("data") or []:
                vid = str(v.get("id") or "")
                if not vid:
                    continue
                st = v.get("status")
                vs = str((st.get("video_status") if isinstance(st, dict) else st) or "")
                thumbs = [t for t in ((v.get("thumbnails") or {}).get("data") or [])
                          if isinstance(t, dict) and t.get("uri")]
                pref = next((t for t in thumbs if t.get("is_preferred")), thumbs[0] if thumbs else None)
                saida[vid] = (vs, str(pref["uri"]) if pref else None)
        return saida

    def miniatura_preferida(self, video_id: str, *, conta: str | None = None) -> str | None:
        corpo = self._chamar("GET", f"{video_id}/thumbnails", conta=conta,
                             params={"fields": "uri,is_preferred"})
        itens = [it for it in (corpo.get("data") or []) if isinstance(it, dict) and it.get("uri")]
        if not itens:
            return None
        preferida = next((it for it in itens if it.get("is_preferred")), None)
        return str((preferida or itens[0])["uri"])

    def buscar_modelo(self, act: str, idioma: str, tag: str, desde: datetime, *,
                      conta: str | None = None,
                      modelo_campanha_id: str | None = None) -> ModeloCampanha | None:
        idioma_up = idioma.strip().upper()
        if modelo_campanha_id:
            camp = self._chamar("GET", str(modelo_campanha_id), conta=conta, params={
                "fields": "id,name,status,effective_status,created_time,objective,bid_strategy,"
                          "special_ad_categories,buying_type",
            })
            candidatas = [camp] if camp and camp.get("id") else []
        else:
            candidatas = [
                c for c in self.campanhas_tstauto_recentes(act, tag, desde, conta=conta)
                if _idioma(str(c.get("name") or ""), "", []) == idioma_up
            ]

        for camp in candidatas:
            cid = str(camp["id"])
            ads = self._todas(f"{cid}/ads", {
                "fields": "id,name,adset_id,status,effective_status,tracking_specs,conversion_domain,"
                          "creative{id,video_id,object_story_spec,asset_feed_spec,url_tags,degrees_of_freedom_spec}",
                "limit": "50",
            }, conta=conta)
            ad_valido = None
            for ad in ads:
                ef = str(ad.get("effective_status") or "").upper()
                st = str(ad.get("status") or "").upper()
                if ef in ("DISAPPROVED", "DELETED", "ARCHIVED") or st in ("DELETED", "ARCHIVED"):
                    continue
                cr = ad.get("creative") or {}
                oss = cr.get("object_story_spec") if isinstance(cr, dict) else None
                if not isinstance(oss, dict) or not oss.get("page_id"):
                    continue
                vd = oss.get("video_data")
                if not isinstance(vd, dict) or not (vd.get("video_id") or cr.get("video_id")):
                    continue
                ad_valido = ad
                break
            if ad_valido is None:
                continue

            adset_id = str(ad_valido.get("adset_id") or "")
            if not adset_id:
                continue
            conjunto = self._chamar("GET", adset_id, conta=conta, params={
                "fields": "id,name,targeting,promoted_object,optimization_goal,billing_event,"
                          "attribution_spec,destination_type," + ",".join(CAMPOS_REGULATORIOS_CONJUNTO),
            })
            cr = ad_valido["creative"]
            oss = cr["object_story_spec"]
            vd = oss.get("video_data") or {}
            return ModeloCampanha(
                campanha_id=cid,
                campanha_nome=str(camp.get("name") or ""),
                page_id=str(oss["page_id"]),
                campanha={
                    "objective": camp.get("objective") or "OUTCOME_SALES",
                    "bid_strategy": camp.get("bid_strategy") or "LOWEST_COST_WITHOUT_CAP",
                    "special_ad_categories": camp.get("special_ad_categories") if camp.get("special_ad_categories") is not None else [],
                    "buying_type": camp.get("buying_type") or "AUCTION",
                },
                conjunto={
                    "targeting": limpar_targeting(conjunto.get("targeting")),
                    "promoted_object": copy.deepcopy(conjunto.get("promoted_object")),
                    "optimization_goal": conjunto.get("optimization_goal"),
                    "billing_event": conjunto.get("billing_event"),
                    "attribution_spec": copy.deepcopy(conjunto.get("attribution_spec")),
                    "destination_type": conjunto.get("destination_type"),
                    **{c: copy.deepcopy(conjunto.get(c)) for c in CAMPOS_REGULATORIOS_CONJUNTO
                       if conjunto.get(c) not in (None, "", [], {})},
                },
                criativo=copy.deepcopy(cr),
                tracking_specs=copy.deepcopy(ad_valido.get("tracking_specs") or []),
                conversion_domain=ad_valido.get("conversion_domain"),
                video_id_modelo=str(vd.get("video_id") or cr.get("video_id") or "") or None,
            )
        return None

    def buscar_campanha_por_nome(self, act: str, nome: str, *, conta: str | None = None,
                                 aceitar_fumaca: bool = False, freio_uso: bool = True,
                                 checar_orcamento: bool = True) -> dict[str, Any] | None:
        linhas = self._todas(f"{act}/campaigns", {
            "fields": "id,name,status,effective_status",
            "filtering": json.dumps([{"field": "name", "operator": "EQUAL", "value": nome}]),
            "limit": "50",
        }, conta=conta, freio_uso=freio_uso, checar_orcamento=checar_orcamento)
        for c in linhas:
            nm = str(c.get("name") or "")
            if nm != nome:
                continue
            if not aceitar_fumaca and "fumaca" in nm.lower():
                continue
            if str(c.get("status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            if str(c.get("effective_status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            return c
        return None

    def listar_conjuntos_campanha(self, campanha_id: str, *, conta: str | None = None,
                                  aceitar_fumaca: bool = False) -> dict[str, dict[str, Any]]:
        linhas = self._todas(f"{campanha_id}/adsets", {
            "fields": "id,name,status,effective_status,start_time,daily_min_spend_target",
            "limit": "200",
        }, conta=conta)
        saida: dict[str, dict[str, Any]] = {}
        for s in linhas:
            nm = str(s.get("name") or "")
            if not aceitar_fumaca and "fumaca" in nm.lower():
                continue
            if str(s.get("status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            if str(s.get("effective_status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            saida[nm] = s
        return saida

    def listar_anuncios_campanha(self, campanha_id: str, *, conta: str | None = None,
                                 aceitar_fumaca: bool = False) -> dict[tuple[str, str], dict[str, Any]]:
        linhas = self._todas(f"{campanha_id}/ads", {
            "fields": "id,name,adset_id,status,effective_status",
            "limit": "500",
        }, conta=conta)
        saida: dict[tuple[str, str], dict[str, Any]] = {}
        for a in linhas:
            nm = str(a.get("name") or "")
            if not aceitar_fumaca and "fumaca" in nm.lower():
                continue
            if str(a.get("status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            if str(a.get("effective_status") or "").upper() in STATUS_IGNORADOS_BUSCA:
                continue
            saida[(str(a.get("adset_id") or ""), nm)] = a
        return saida

    def criar_campanha(self, act: str, *, nome: str, orcamento_centavos: int,
                       modelo: ModeloCampanha, conta: str | None = None) -> str:
        dados: dict[str, Any] = {
            "name": nome,
            "objective": modelo.campanha["objective"],
            "bid_strategy": modelo.campanha["bid_strategy"],
            "special_ad_categories": modelo.campanha["special_ad_categories"],
            "buying_type": modelo.campanha["buying_type"],
            "daily_budget": int(orcamento_centavos),
            "status": "PAUSED",
        }
        # Campanha PAUSED sem start_time!
        r = self._chamar("POST", f"{act}/campaigns", conta=conta, data=dados, tentativas=1)
        cid = r.get("id")
        if not cid:
            raise ErroDaMeta(f"Meta: criação de campanha não devolveu id ({r})")
        return str(cid)

    def criar_conjunto(self, act: str, *, campanha_id: str, nome: str, inicio_em: datetime,
                       modelo: ModeloCampanha, trava_centavos: int = TRAVA_CENTAVOS,
                       conta: str | None = None) -> str:
        dados: dict[str, Any] = {
            "campaign_id": campanha_id,
            "name": nome,
            "status": "PAUSED",
            "start_time": inicio_em.astimezone(BRT).isoformat(),
            "daily_min_spend_target": int(trava_centavos),
            "targeting": modelo.conjunto.get("targeting") or {},
        }
        for campo in ("promoted_object", "optimization_goal", "billing_event",
                      "attribution_spec", "destination_type", *CAMPOS_REGULATORIOS_CONJUNTO):
            val = modelo.conjunto.get(campo)
            if val is not None:
                dados[campo] = val
        r = self._chamar("POST", f"{act}/adsets", conta=conta, data=dados, tentativas=1)
        sid = r.get("id")
        if not sid:
            raise ErroDaMeta(f"Meta: criação de conjunto não devolveu id ({r})")
        return str(sid)

    def criar_criativo(self, act: str, payload: dict[str, Any], *, conta: str | None = None) -> str:
        r = self._chamar("POST", f"{act}/adcreatives", conta=conta, data=payload, tentativas=1)
        crid = r.get("id")
        if not crid:
            raise ErroDaMeta(f"Meta: criação de adcreative não devolveu id ({r})")
        return str(crid)

    def criar_anuncio(self, act: str, *, adset_id: str, nome: str, creative_id: str,
                      status: str = "ACTIVE", tracking_specs: list[dict[str, Any]] | None = None,
                      conversion_domain: str | None = None, conta: str | None = None) -> str:
        dados: dict[str, Any] = {
            "adset_id": adset_id,
            "name": nome,
            "creative": {"creative_id": str(creative_id)},
            "status": status,
        }
        tracking = _filtrar_tracking_specs(tracking_specs)
        if tracking:
            dados["tracking_specs"] = tracking
        if conversion_domain:
            dados["conversion_domain"] = conversion_domain
        r = self._chamar("POST", f"{act}/ads", conta=conta, data=dados, tentativas=1)
        aid = r.get("id")
        if not aid:
            raise ErroDaMeta(f"Meta: criação de anúncio não devolveu id ({r})")
        return str(aid)

    def atualizar_objeto(self, obj_id: str, dados: dict[str, Any], *, conta: str | None = None,
                         checar_orcamento: bool = True, freio_uso: bool = True) -> dict[str, Any]:
        return self._chamar("POST", str(obj_id), conta=conta, data=dados, checar_orcamento=checar_orcamento,
                            freio_uso=freio_uso)

    def ler_objeto(self, obj_id: str, fields: str, *, conta: str | None = None,
                   checar_orcamento: bool = True, freio_uso: bool = True) -> dict[str, Any]:
        return self._chamar("GET", str(obj_id), conta=conta, params={"fields": fields},
                            checar_orcamento=checar_orcamento, freio_uso=freio_uso)


# ── Cliente Painel (Supabase da dash) ─────────────────────────────────────────────────────────────

class PainelSubida:
    """Leitura e escrita nas tabelas `tstauto_subidas*` e `ingest_state` no Supabase da dash."""

    def __init__(self, painel):
        self.p = painel

    def ler_config(self) -> dict[str, Any]:
        linhas = self.p._pedir("GET", "tstauto_subida_config",
                               params={"select": "id,ligada,podem_ligar,atualizado_por,atualizado_em", "id": "eq.1"}) or []
        if not linhas:
            return {"id": 1, "ligada": True, "podem_ligar": [], "atualizado_por": None, "atualizado_em": None}
        return dict(linhas[0])

    def listar_subidas(self, *, dias: Sequence[date] | None = None,
                       statuses: Sequence[str] | None = None,
                       simulado: bool | None = None) -> list[dict[str, Any]]:
        params: dict[str, str] = {"select": "*", "order": "inicio_em.asc,prioridade.asc,id.asc"}
        if dias:
            params["dia"] = f"in.({','.join(d.isoformat() for d in dias)})"
        if statuses:
            params["status"] = f"in.({','.join(statuses)})"
        if simulado is not None:
            params["simulado"] = f"eq.{'true' if simulado else 'false'}"
        return self.p._todas("tstauto_subidas", params)

    def obter_subida(self, subida_id: str) -> dict[str, Any] | None:
        linhas = self.p._pedir("GET", "tstauto_subidas", params={"select": "*", "id": f"eq.{subida_id}"}) or []
        return dict(linhas[0]) if linhas else None

    def criar_subida(self, dados: dict[str, Any]) -> dict[str, Any]:
        linhas = self.p._pedir(
            "POST", "tstauto_subidas",
            params={"on_conflict": "dia,idioma,conta,simulado"},
            corpo=[dados],
            prefer="resolution=ignore-duplicates,return=representation",
        ) or []
        if linhas:
            return dict(linhas[0])
        # Já existia (conflito ignorado): lê a existente
        existentes = self.p._pedir("GET", "tstauto_subidas", params={
            "select": "*",
            "dia": f"eq.{dados['dia']}",
            "idioma": f"eq.{dados['idioma']}",
            "conta": f"eq.{dados['conta']}",
            "simulado": f"eq.{'true' if dados.get('simulado') else 'false'}",
        }) or []
        if not existentes:
            raise ErroDoSupabase("painel: não consegui ler a subida após criar")
        return dict(existentes[0])

    def atualizar_subida_se_status(self, subida_id: str, status_esperado: str,
                                   campos: dict[str, Any]) -> bool:
        """PATCH condicional (`status=eq.<esperado>`). Devolve True se atualizou a linha."""
        corpo = {**campos, "atualizado_em": datetime.now(timezone.utc).isoformat()}
        linhas = self.p._pedir(
            "PATCH", "tstauto_subidas",
            params={"id": f"eq.{subida_id}", "status": f"eq.{status_esperado}"},
            corpo=corpo,
            prefer="return=representation",
        ) or []
        return bool(linhas)

    def listar_itens(self, subida_id: str) -> list[dict[str, Any]]:
        return self.p._todas("tstauto_subidas_itens", {
            "select": "*",
            "subida_id": f"eq.{subida_id}",
            "order": "conjunto_ordem.asc,id.asc",
        })

    def gravar_itens(self, itens: list[dict[str, Any]]) -> None:
        if not itens:
            return
        for i in range(0, len(itens), 200):
            self.p._pedir(
                "POST", "tstauto_subidas_itens",
                params={"on_conflict": "subida_id,arquivo_drive_id"},
                corpo=itens[i:i + 200],
                prefer="resolution=ignore-duplicates,return=minimal",
            )

    def atualizar_item(self, item_id: Any, campos: dict[str, Any], *, progresso: bool = True) -> None:
        # `atualizado_em` nos PATCHes de item: é por ele que o aviso de "sem progresso" mede (achado 16).
        # `progresso=False` (ex.: miniatura ainda indisponível) não mexe nele.
        corpo = {**campos, "atualizado_em": datetime.now(timezone.utc).isoformat()} if progresso else dict(campos)
        self.p._pedir("PATCH", "tstauto_subidas_itens",
                      params={"id": f"eq.{item_id}"}, corpo=corpo, prefer="return=minimal")

    def atualizar_itens_do_conjunto(self, subida_id: str, conjunto_ordem: int, campos: dict[str, Any]) -> None:
        corpo = {**campos, "atualizado_em": datetime.now(timezone.utc).isoformat()}
        self.p._pedir(
            "PATCH", "tstauto_subidas_itens",
            params={"subida_id": f"eq.{subida_id}", "conjunto_ordem": f"eq.{conjunto_ordem}"},
            corpo=corpo, prefer="return=minimal",
        )

    def cortar_itens_sem_anuncio(self, subida_id: str) -> int:
        """Marca como `cortado` todos os itens sem `ad_id` (voltam ao pool)."""
        linhas = self.p._pedir(
            "PATCH", "tstauto_subidas_itens",
            params={"subida_id": f"eq.{subida_id}", "ad_id": "is.null", "status": "neq.cortado"},
            corpo={"status": "cortado", "tentando_em": None,
                   "atualizado_em": datetime.now(timezone.utc).isoformat()},
            prefer="return=representation",
        ) or []
        return len(linhas)

    def apagar_subida(self, subida_id: str, status_esperado: str) -> bool:
        """DELETE condicional (`status=eq.<esperado>`) da subida; os itens vão junto (FK `on delete cascade`).
        Usado quando o planejamento grava a linha mas falha ao gravar os itens: a chave única fica livre
        para replanejar no próximo ciclo."""
        linhas = self.p._pedir(
            "DELETE", "tstauto_subidas",
            params={"id": f"eq.{subida_id}", "status": f"eq.{status_esperado}"},
            prefer="return=representation",
        ) or []
        return bool(linhas)

    def arquivos_em_subidas_reais(self) -> set[str]:
        """Todos os `arquivo_drive_id` presentes em `tstauto_subidas_itens` de subidas reais com status != cortado."""
        reais = self.p._todas("tstauto_subidas", {
            "select": "id",
            "simulado": "eq.false",
            "order": "criado_em.desc",
        })
        if not reais:
            return set()
        ids = [str(r["id"]) for r in reais]
        saida: set[str] = set()
        for i in range(0, len(ids), LOTE_IDS):
            lote = ids[i:i + LOTE_IDS]
            itens = self.p._todas("tstauto_subidas_itens", {
                "select": "arquivo_drive_id",
                "subida_id": f"in.({','.join(lote)})",
                "status": "neq.cortado",
                "order": "id.asc",
            })
            for it in itens:
                if it.get("arquivo_drive_id"):
                    saida.add(str(it["arquivo_drive_id"]))
        return saida

    def estado(self, agora: datetime, *, erro: str | None, cursor: str | None = None) -> None:
        linha: dict[str, Any] = {"feeder": FEEDER, "last_run_at": agora.isoformat(), "last_error": erro}
        if erro is None:
            linha["last_ok_at"] = agora.isoformat()
        if cursor is not None:
            linha["cursor"] = cursor
        self.p._upsert("ingest_state", [linha], "feeder")


# ── Leitura do SQLite (`enviados`) ────────────────────────────────────────────────────────────────

def _ler_enviados(banco) -> list[dict[str, Any]]:
    """Lê todos os vídeos da tabela `enviados` do SQLite (aceita também lista/falso nos testes)."""
    if banco is None:
        return []
    if isinstance(banco, list):
        return [dict(r) for r in banco]
    if hasattr(banco, "listar_enviados"):
        return [dict(r) for r in banco.listar_enviados()]
    trava = getattr(banco, "_trava", None)
    consulta = "SELECT conta, arquivo_drive_id, md5, arquivo_nome, tipo, meta_id, enviado_em FROM enviados WHERE tipo = 'video'"
    if trava is not None:
        with trava:
            return [dict(r) for r in banco._c.execute(consulta).fetchall()]
    return [dict(r) for r in banco._c.execute(consulta).fetchall()]


# ── Formatação de avisos ──────────────────────────────────────────────────────────────────────────

def _usd_centavos(centavos: int) -> str:
    v = centavos / 100.0
    return f"US$ {v:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def texto_aviso_dia(dia: date, subidas: Sequence[dict[str, Any]]) -> str:
    """Resumo no grupo do Tráfego quando todas as linhas reais do dia saem de `montando`."""
    linhas = [f"*Subida automática tstauto · {dia:%d/%m}*"]
    por_idioma: dict[str, list[dict[str, Any]]] = {}
    for s in sorted(subidas, key=lambda r: (str(r.get("inicio_em") or ""), int(r.get("prioridade") or 99), str(r.get("conta") or ""))):
        por_idioma.setdefault(str(s.get("idioma") or ""), []).append(s)

    for idioma, lista in por_idioma.items():
        linhas.append(f"\n*{idioma}*")
        for s in lista:
            conta = s.get("conta") or "?"
            st = s.get("status") or "?"
            ini = ler_data(s.get("inicio_em"))
            hora_txt = ini.astimezone(BRT).strftime("%H:%M") if ini else "?"
            conj = int(s.get("conjuntos") or 0)
            ads = int(s.get("anuncios") or 0)
            orc = _usd_centavos(int(s.get("orcamento_centavos") or 0))
            cort = int(s.get("cortados") or 0)
            det = (s.get("detalhe") or "").strip()
            partes = [f"• {conta} ({hora_txt} BRT): *{st}*"]
            if conj or ads:
                partes.append(f"{conj} conj., {ads} anúncios, {orc}")
            if cort:
                partes.append(f"cortados: {cort}")
            if det and st in ("erro", "conta_inativa", "sem_espaco", "sem_criativos", "cancelada"):
                partes.append(det[:140])
            linhas.append(" · ".join(partes))
    linhas.append(f"\nTela: {LINK_DA_TELA}")
    return "\n".join(linhas)


# ── Automação principal ───────────────────────────────────────────────────────────────────────────

class AutomacaoSubida:
    """Orquestrador da subida agendada tstauto V2 (thread própria `tstauto-subida`)."""

    def __init__(
        self,
        meta: MetaSubida,
        painel: PainelSubida,
        banco,
        triagem,
        clickup,
        contas: dict[str, str],
        *,
        grade: dict[str, GradeIdioma] | None = None,
        modo: str = "simular",
        hora_planejamento: int = HORA_PLANEJAMENTO_PADRAO,
        minuto_planejamento: int = 0,
        teto_dia_usd: float = TETO_DIA_USD_PADRAO,
        margem_pagina: int = MARGEM_PAGINA_PADRAO,
        janela_dias: int = JANELA_DIAS_PADRAO,
        tag: str = TAG_PADRAO,
        grupo: str = GRUPO_PADRAO,
        intervalo_s: float = INTERVALO_CICLO_S,
        atraso_inicial_s: float = ATRASO_INICIAL_S,
        agora: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
        relogio: Callable[[], float] = time.monotonic,
    ):
        if modo not in MODOS_VALIDOS:
            raise ValueError(f"TSTAUTO_SUBIDA inválido: {modo!r}")
        self.meta = meta
        self.painel = painel
        self.banco = banco
        self.triagem = triagem
        self.clickup = clickup
        self.contas = contas
        self.grade = grade if grade is not None else ler_grade(None)
        self.modo = modo
        self.hora_planejamento = hora_planejamento
        self.minuto_planejamento = minuto_planejamento
        self.teto_dia_usd = teto_dia_usd
        self.margem_pagina = margem_pagina
        self.janela_dias = janela_dias
        self.tag = tag
        self.grupo = grupo
        self.intervalo_s = intervalo_s
        self._agora = agora
        self._relogio = relogio
        self._proximo = relogio() + atraso_inicial_s
        self._ultimo_ligada: bool | None = None
        self._dias_avisados: set[date] = set()
        self._modelos_cache: dict[tuple[str, str], ModeloCampanha] = {}
        # Falhas transitórias por (dia, idioma, conta) no planejamento (achado 8)
        self._falhas_planejamento: dict[tuple[str, str, str], int] = {}
        # POSTs falhos de campanha (`camp:<sid>`) e conjunto (`conj:<sid>:<ordem>`) (achado 9). Em memória:
        # o contrato das tabelas não tem coluna para isso; um reinício dá no máximo mais 3 tentativas.
        self._tentativas_obj: dict[str, int] = {}
        self._ultimo_log_triagem: float | None = None
        self.adiado_parcial: str | None = None  # idiomas adiados no último planejamento (filtro (c) parcial)
        self._planejar_apos: float = 0.0        # relógio: não tenta planejar antes disto (depois de adiado)
        self._cache_status_video: dict[str, tuple[bool, float]] = {}  # vídeo -> (ready?, relógio da leitura)
        self._cache_miniatura: dict[str, tuple[str, float]] = {}      # vídeo -> (uri, relógio da leitura)
        self._contas_do_video: dict[str, list[str]] = {}              # vídeo -> contas de origem (enviados)
        self._enviados_lidos_em: float = float("-inf")

    @property
    def simulado(self) -> bool:
        return self.modo == "simular"

    def _avisar(self, texto: str, chave: str) -> None:
        if self.clickup is None:
            return
        try:
            self.clickup.avisar_grupo(self.grupo, texto, chave)
        except Exception as e:  # noqa: BLE001 - aviso nunca derruba o ciclo
            log.warning("tstauto-subida: não consegui avisar no grupo (%s): %s", chave, e)

    def rodar_se_for_hora(self) -> bool:
        if self.modo == "0" or self._relogio() < self._proximo:
            return False
        self._proximo = self._relogio() + self.intervalo_s
        try:
            self.ciclo()
        except Exception as e:  # noqa: BLE001 - nunca derruba o serviço
            log.exception("tstauto-subida: o ciclo falhou")
            try:
                self.painel.estado(self._agora(), erro=f"{type(e).__name__}: {e}"[:500])
            except Exception:  # noqa: BLE001
                log.warning("tstauto-subida: não consegui gravar erro no ingest_state")
        return True

    def ciclo(self) -> dict[str, Any]:
        """Executa um ciclo completo: interruptor, cancelamentos, no_ar, planejamento, montagem, avisos, heartbeat."""
        agora = self._agora()
        self.meta.iniciar_ciclo()
        resumo: dict[str, Any] = {
            "modo": self.modo,
            "ligada": True,
            "planejadas": 0,
            "canceladas": 0,
            "no_ar": 0,
            "ativadas": 0,
            "erros": [],
        }

        # 1. Interruptor no banco
        cfg_db = self.painel.ler_config()
        ligada = bool(cfg_db.get("ligada", True))
        resumo["ligada"] = ligada
        if self._ultimo_ligada is not None and self._ultimo_ligada != ligada:
            quem = cfg_db.get("atualizado_por") or "alguém"
            estado_txt = "LIGADA" if ligada else "DESLIGADA"
            chave = f"tstauto-subida-config-{cfg_db.get('atualizado_em') or estado_txt}"
            self._avisar(
                f"*Subida automática tstauto {estado_txt}* por {quem}.\nTela: {LINK_DA_TELA}",
                chave,
            )
        self._ultimo_ligada = ligada

        # Em `simular`, a Meta só é tocada por linhas REAIS que sobraram de um modo anterior (pausar/conferir
        # em cancelamento ou interruptor: direção sempre segura). Linhas simuladas nunca chamam a Meta.
        if not ligada:
            # Desligado: não planeja nada novo e linhas montando reais vão para cancelada
            resumo["canceladas"] += self._cancelar_montando_por_desligamento()

        # 2. Cancelamentos pedidos na tela (status = 'cancelar'); simulados fecham sem tocar na Meta
        resumo["canceladas"] += self._processar_cancelamentos()
        resumo["canceladas"] += self._processar_cancelamentos_simulados()

        # 3. Ciclo de vida: agendada -> no_ar quando passa o início
        resumo["no_ar"] += self._promover_para_no_ar(agora)

        # 4. Planejamento e montagem (somente se ligada)
        if ligada and self._relogio() < self._planejar_apos:
            resumo["adiado"] = "aguardando a espera depois de um planejamento adiado"
        elif ligada:
            try:
                self.adiado_parcial = None
                resumo["planejadas"] += self.planejar_pendentes(agora)
                if self.adiado_parcial:
                    log.warning("tstauto-subida: planejamento parcial; %s (próxima tentativa em %d min)",
                                self.adiado_parcial, ESPERA_PLANEJAMENTO_ADIADO_S // 60)
                    resumo["adiado"] = self.adiado_parcial
                    self._planejar_apos = self._relogio() + ESPERA_PLANEJAMENTO_ADIADO_S
            except OrcamentoCicloEsgotado as e:
                log.info("tstauto-subida: orçamento do ciclo atingido no planejamento: %s", e)
            except PlanejamentoAdiado as e:
                log.warning("tstauto-subida: planejamento adiado: %s (próxima tentativa em %d min)",
                            e, ESPERA_PLANEJAMENTO_ADIADO_S // 60)
                resumo["adiado"] = str(e)[:300]
                self._planejar_apos = self._relogio() + ESPERA_PLANEJAMENTO_ADIADO_S
            except Exception as e:  # noqa: BLE001
                log.exception("tstauto-subida: erro no planejamento")
                resumo["erros"].append(f"planejamento: {e}")

            if self.modo in ("pausado", "1"):
                try:
                    resumo["ativadas"] += self.montar_pendentes(agora)
                except OrcamentoCicloEsgotado as e:
                    log.info("tstauto-subida: orçamento do ciclo atingido na montagem: %s", e)
                except Exception as e:  # noqa: BLE001
                    log.exception("tstauto-subida: erro na montagem")
                    resumo["erros"].append(f"montagem: {e}")

        # 5. Aviso consolidado no grupo quando todas as linhas reais de um dia saíram de montando
        self._enviar_avisos_do_dia(agora)

        # 6. Heartbeat no ingest_state
        cursor = json.dumps({
            "ultimo_ciclo": agora.isoformat(),
            "modo": self.modo,
            "ligada": ligada,
            "chamadas": self.meta.chamadas_no_ciclo,
            "uso_pct": round(self.meta.maior_uso_pct, 1),
            "planejadas": resumo["planejadas"],
            "ativadas": resumo["ativadas"],
            "canceladas": resumo["canceladas"],
        }, ensure_ascii=False)
        erro_txt = "; ".join(resumo["erros"])[:500] if resumo["erros"] else None
        self.painel.estado(agora, erro=erro_txt, cursor=cursor)
        return resumo

    # ── Interruptor / Cancelamento / Ciclo de vida ────────────────────────────────────────────────

    def _pausar_e_conferir_campanha(self, campanha_id: str, conta: str) -> bool:
        """Caminho de segurança: ignora o freio de 75% e o orçamento do ciclo (achado 3)."""
        try:
            self.meta.atualizar_objeto(campanha_id, {"status": "PAUSED"}, conta=conta,
                                       checar_orcamento=False, freio_uso=False)
            lida = self.meta.ler_objeto(campanha_id, "id,status,effective_status", conta=conta,
                                        checar_orcamento=False, freio_uso=False)
            return str(lida.get("status") or "").upper() in ("PAUSED", "DELETED")
        except (ErroDaMeta, ContaPausadaPorLimite) as e:
            log.warning("tstauto-subida: falha ao pausar/conferir campanha %s (%s): %s", campanha_id, conta, e)
            return False

    def _cancelar_montando_por_desligamento(self) -> int:
        montando = self.painel.listar_subidas(statuses=("montando",), simulado=False)
        total = 0
        for s in montando:
            sid = str(s["id"])
            conta = str(s.get("conta") or "")
            cid = s.get("campanha_id")
            if cid:
                if not self._pausar_e_conferir_campanha(str(cid), conta):
                    self._avisar(
                        f"⚠ *Subida tstauto*: interruptor desligado, mas não consegui pausar/conferir a campanha "
                        f"{cid} ({s.get('idioma')}/{conta}). Verifique no Gerenciador.",
                        f"tstauto-subida-desligar-erro-{sid}",
                    )
                    continue
            mudou = self.painel.atualizar_subida_se_status(
                sid, "montando",
                {"status": "cancelada", "detalhe": "cancelada (subida automática desligada)"},
            )
            if mudou:
                self.painel.cortar_itens_sem_anuncio(sid)
                total += 1
        return total

    def _processar_cancelamentos(self) -> int:
        pendentes = self.painel.listar_subidas(statuses=("cancelar",), simulado=False)
        total = 0
        for s in pendentes:
            sid = str(s["id"])
            conta = str(s.get("conta") or "")
            cid = s.get("campanha_id")
            if cid:
                if not self._pausar_e_conferir_campanha(str(cid), conta):
                    self._avisar(
                        f"⚠ *Subida tstauto*: cancelamento falhou ao pausar/conferir campanha {cid} "
                        f"({s.get('idioma')}/{conta}, dia {s.get('dia')}). Verifique no Gerenciador.",
                        f"tstauto-subida-cancelar-erro-{sid}",
                    )
                    continue
            mudou = self.painel.atualizar_subida_se_status(sid, "cancelar", {"status": "cancelada"})
            if mudou:
                # Itens sem ad_id voltam ao pool; itens com ad_id permanecem criados (não voltam)
                self.painel.cortar_itens_sem_anuncio(sid)
                total += 1
        return total

    def _processar_cancelamentos_simulados(self) -> int:
        """Linha simulada em `cancelar` fecha como `cancelada` sem nenhuma chamada à Meta."""
        total = 0
        for s in self.painel.listar_subidas(statuses=("cancelar",), simulado=True):
            if self.painel.atualizar_subida_se_status(str(s["id"]), "cancelar", {"status": "cancelada"}):
                total += 1
        return total

    def _promover_para_no_ar(self, agora: datetime) -> int:
        agendadas = self.painel.listar_subidas(statuses=("agendada",), simulado=False)
        agora_utc = agora.astimezone(timezone.utc)
        total = 0
        for s in agendadas:
            ini = ler_data(s.get("inicio_em"))
            if ini is not None and agora_utc >= ini.astimezone(timezone.utc):
                if self.painel.atualizar_subida_se_status(str(s["id"]), "agendada", {"status": "no_ar"}):
                    total += 1
        return total

    # ── Planejamento ──────────────────────────────────────────────────────────────────────────────

    def _status_videos_validos(self) -> dict[str, bool]:
        """Cache de status (filtro e) ainda válido: vídeo -> pronto? (`ready` vale 1 h; o resto, 10 min)."""
        agora_m = self._relogio()
        saida: dict[str, bool] = {}
        for vid, (pronto, quando) in list(self._cache_status_video.items()):
            if agora_m - quando < (VALIDADE_STATUS_PRONTO_S if pronto else VALIDADE_STATUS_NAO_PRONTO_S):
                saida[vid] = pronto
            else:
                del self._cache_status_video[vid]
        return saida

    def _contas_de_origem(self, video_id: str) -> list[str]:
        """Contas (de `META_CONTAS`) em cuja biblioteca o vídeo aparece na tabela `enviados`, na ordem das linhas;
        lê-se o `advideos` de cada uma até achar o vídeo. A tabela é relida no máximo 1x/min quando falta um id."""
        vid = str(video_id)
        if vid not in self._contas_do_video and self._relogio() - self._enviados_lidos_em >= 60.0:
            self._enviados_lidos_em = self._relogio()
            mapa: dict[str, list[str]] = {}
            for r in _ler_enviados(self.banco):
                if r.get("meta_id") and r.get("conta") and str(r["conta"]) in self.contas:
                    lista = mapa.setdefault(str(r["meta_id"]), [])
                    if str(r["conta"]) not in lista:
                        lista.append(str(r["conta"]))
            self._contas_do_video = mapa
        return list(self._contas_do_video.get(vid, []))

    def _ler_na_origem(self, origem: str, lote: list[str]) -> dict[str, tuple[str, str | None]] | None:
        """`advideos` da origem. Limite (ou origem pausada) adia o planejamento; outro erro da Meta só derruba
        este lote (None: não pronto por 10 min) e as outras origens seguem."""
        if self.meta.conta_pausada(origem):
            raise PlanejamentoAdiado(f"filtro (e): {origem} pausada por limite da Meta")
        try:
            return self.meta.videos_da_conta(self.contas[origem], lote, conta=origem)
        except (LimiteDaMeta, ContaPausadaPorLimite) as e:
            raise PlanejamentoAdiado(f"filtro (e): limite da Meta na {origem} ao conferir status dos vídeos: {e}") from e
        except ErroDaMeta as e:
            log.warning("tstauto-subida: filtro (e): erro ao ler %d vídeo(s) na %s; ficam como não prontos: %s",
                        len(lote), origem, e)
            return None

    def _conferir_status_videos(self, ids: Sequence[str]) -> None:
        """Confere status (e guarda a miniatura) em lotes pela biblioteca da conta de origem de cada vídeo,
        respeitando o orçamento do ciclo (OrcamentoCicloEsgotado sobe e o ciclo seguinte continua, com o que já
        foi conferido no cache). Vídeo que não volta na 1ª origem é procurado na próxima conta onde aparece em
        `enviados`; o que não volta em nenhuma fica não pronto (log). Limite adia o planejamento (fail-closed).
        Vídeo sem conta de origem conhecida usa a leitura do nó (limite do app)."""
        pendentes = [str(v) for v in dict.fromkeys(ids)]
        resolvidos: dict[str, tuple[bool, str | None]] = {}
        sem_origem = [v for v in pendentes if not self._contas_de_origem(v)]
        for i in range(0, len(sem_origem), LOTE_STATUS_VIDEOS):
            lote = sem_origem[i:i + LOTE_STATUS_VIDEOS]
            self.meta.verificar_orcamento()
            try:
                estados = self.meta.estados_dos_videos(lote)
            except LimiteDaMeta as e:
                raise PlanejamentoAdiado(f"limite da Meta ao conferir status dos vídeos: {e}") from e
            for vid in lote:
                resolvidos[vid] = (estados.get(vid) == "ready", None)
            self._guardar_status(lote, resolvidos)

        restantes = [v for v in pendentes if v not in resolvidos]
        for tentativa in range(3):
            por_conta: dict[str, list[str]] = {}
            for vid in restantes:
                contas = self._contas_de_origem(vid)
                if tentativa < len(contas):
                    por_conta.setdefault(contas[tentativa], []).append(vid)
            if not por_conta:
                break
            for origem, vids in por_conta.items():
                for i in range(0, len(vids), LOTE_STATUS_VIDEOS):
                    lote = vids[i:i + LOTE_STATUS_VIDEOS]
                    self.meta.verificar_orcamento()
                    lidos = self._ler_na_origem(origem, lote)
                    if lidos is None:
                        continue  # erro nesta origem: o lote tenta a próxima conta; sem nenhuma, fica não pronto
                    else:
                        for vid, (st, uri) in lidos.items():
                            if vid in lote:
                                resolvidos[vid] = (st == "ready", uri)
                    self._guardar_status([v for v in lote if v in resolvidos], resolvidos)
            restantes = [v for v in restantes if v not in resolvidos]
        if restantes:
            log.warning("tstauto-subida: filtro (e): %d vídeo(s) não voltaram do advideos das contas de origem "
                        "(ficam como não prontos): %s", len(restantes), ", ".join(restantes[:10]))
            for vid in restantes:
                resolvidos[vid] = (False, None)
            self._guardar_status(restantes, resolvidos)

    def _guardar_status(self, vids: Sequence[str], resolvidos: dict[str, tuple[bool, str | None]]) -> None:
        agora_m = self._relogio()
        for vid in vids:
            pronto, uri = resolvidos[vid]
            self._cache_status_video[vid] = (pronto, agora_m)
            if uri:
                self._cache_miniatura[vid] = (uri, agora_m)

    def _miniatura(self, video_id: str, conta_destino: str) -> str | None:
        """Miniatura preferida: cache do planejamento; senão o `advideos` da conta de origem (limite da conta);
        sem origem conhecida, o nó do vídeo. Limite ou erro na origem = None (o item só espera o próximo ciclo)."""
        vid = str(video_id)
        guardada = self._cache_miniatura.get(vid)
        if guardada and self._relogio() - guardada[1] < VALIDADE_MINIATURA_S:
            return guardada[0]
        contas = self._contas_de_origem(vid)
        for origem in contas:
            try:
                if self.meta.conta_pausada(origem):
                    log.info("tstauto-subida: miniatura de %s espera: %s pausada por limite", vid, origem)
                    return None
                lido = self.meta.videos_da_conta(self.contas[origem], [vid], conta=origem).get(vid)
            except (LimiteDaMeta, ContaPausadaPorLimite, ErroDaMeta) as e:
                log.info("tstauto-subida: miniatura de %s na %s fica para o próximo ciclo: %s", vid, origem, e)
                return None
            if lido is None:
                continue  # não está nesta biblioteca: tenta a próxima conta onde aparece em `enviados`
            uri = lido[1]
            if uri:
                self._cache_miniatura[vid] = (uri, self._relogio())
            return uri
        if contas:
            log.warning("tstauto-subida: vídeo %s não voltou do advideos de %s", vid, ", ".join(contas))
            return None
        try:
            return self.meta.miniatura_preferida(vid, conta=conta_destino)
        except (LimiteDaMeta, ContaPausadaPorLimite, ErroDaMeta) as e:
            log.info("tstauto-subida: miniatura de %s (nó do vídeo) fica para o próximo ciclo: %s", vid, e)
            return None

    def _videos_em_tstauto_contas(self, contas_nomes: Sequence[str],
                                  agora: datetime) -> tuple[set[str], dict[str, str]]:
        """Filtro (c): vídeos usados em anúncios de campanhas tstauto (últimos 14d, qualquer status não apagado).

        Devolve `(videos, falhas)`: `falhas` = conta -> motivo (pausada por limite ou erro de leitura). Quem
        chama adia (fail-closed) todo (dia, idioma) que tenha conta com falha na grade. A falha numa conta que
        não é do idioma não segura os outros idiomas (10/12/2026: a USD 02 a 164% de uso parava ESP e FRA); o
        uso dos vídeos dessa conta nela mesma continua coberto pelo filtro (b)."""
        desde = agora - timedelta(days=JANELA_MODELO_DIAS)
        videos: set[str] = set()
        falhas: dict[str, str] = {}
        for nome_conta in contas_nomes:
            act = self.contas.get(nome_conta)
            if not act:
                continue
            if self.meta.conta_pausada(nome_conta):
                falhas[nome_conta] = f"filtro (c): {nome_conta} pausada por limite da Meta"
                continue
            try:
                camps = self.meta.campanhas_tstauto_recentes(act, self.tag, desde, conta=nome_conta)
                if not camps:
                    continue
                ads = self.meta.anuncios_das_campanhas(act, [str(c["id"]) for c in camps], conta=nome_conta)
            except (ErroDaMeta, ContaPausadaPorLimite) as e:
                falhas[nome_conta] = f"filtro (c): falha ao ler {nome_conta}: {e}"
                continue
            for ad in ads:
                videos |= extrair_videos_de_anuncio(ad)
        return videos, falhas

    def _verificar_triagem_pronta(self) -> Callable[[str, str], Any] | None:
        """Exige índice pronto da triagem (se triagem foi fornecida). Sem índice -> não seleciona neste ciclo."""
        if self.triagem is None:
            raise TriagemIndisponivel("triagem não configurada")
        if getattr(self.triagem, "indice", None) is None:
            raise TriagemIndisponivel("índice de triagem ainda não carregado")
        return lambda nome, idioma: self.triagem.verificar(nome, idioma)

    def planejar_pendentes(self, agora: datetime) -> int:
        """Planeja (dia, idioma, conta) cuja janela abriu e que ainda não têm registro."""
        agora_brt = agora.astimezone(BRT)
        dias_candidatos = [agora_brt.date(), agora_brt.date() + timedelta(days=1)]

        # Quais (dia, idioma, conta) ainda precisam ser planejados
        existentes_mesmo_modo = self.painel.listar_subidas(dias=dias_candidatos, simulado=self.simulado)
        chaves_existentes = {
            (str(r.get("dia"))[:10], str(r.get("idioma")).upper(), str(r.get("conta")))
            for r in existentes_mesmo_modo
        }

        tarefas: list[tuple[date, GradeIdioma, list[tuple[int, str]]]] = []
        for dia in dias_candidatos:
            for grade in self.grade.values():
                inicio_em = grade.inicio_no_dia(dia)
                if not janela_de_planejamento_aberta(
                    dia, inicio_em, agora,
                    hora_planejamento=self.hora_planejamento,
                    minuto_planejamento=self.minuto_planejamento,
                ):
                    continue
                faltantes = [
                    (prio, conta) for prio, conta in enumerate(grade.contas, start=1)
                    if (dia.isoformat(), grade.idioma, conta) not in chaves_existentes
                ]
                if faltantes:
                    tarefas.append((dia, grade, faltantes))

        if not tarefas:
            return 0

        # Triagem obrigatória: se o índice ainda não carregou, tenta no próximo ciclo sem erro
        try:
            verificar_triagem = self._verificar_triagem_pronta()
        except TriagemIndisponivel as e:
            # Fail-closed, mas o log sai no máximo 1x/hora (achado 18)
            agora_mono = self._relogio()
            if self._ultimo_log_triagem is None or agora_mono - self._ultimo_log_triagem >= INTERVALO_LOG_TRIAGEM_S:
                log.info("tstauto-subida: aguardando índice da triagem (%s); tento no próximo ciclo", e)
                self._ultimo_log_triagem = agora_mono
            return 0

        enviados = _ler_enviados(self.banco)
        pessoas = getattr(self.triagem, "pessoas", NOMES_DE_PESSOAS)

        # Fontes compartilhadas para seleção
        ja_em_subidas_reais = self.painel.arquivos_em_subidas_reais()

        # Consulta anúncios no clickup (filtro b) apenas para drive_ids na janela
        limite_envio = agora.astimezone(timezone.utc) - timedelta(days=self.janela_dias)
        drive_ids_recentes = sorted({
            str(r["arquivo_drive_id"])
            for r in enviados
            if r.get("arquivo_drive_id") and (_ler_utc(r.get("enviado_em")) or datetime.min.replace(tzinfo=timezone.utc)) >= limite_envio
        })
        ja_com_anuncio_clickup: set[str] = set()
        if drive_ids_recentes and self.clickup is not None:
            for i in range(0, len(drive_ids_recentes), 200):
                for item in self.clickup.anuncios_por_arquivo(drive_ids_recentes[i:i + 200]):
                    if item.get("arquivo_drive_id"):
                        ja_com_anuncio_clickup.add(str(item["arquivo_drive_id"]))

        # Filtro (c): vídeos em campanhas tstauto de todas as contas envolvidas. Fail-closed por idioma: o
        # (dia, idioma) com alguma conta da grade sem leitura fica para o próximo ciclo; se nenhum sobrar,
        # levanta PlanejamentoAdiado (o ciclo registra; nada foi gravado até aqui).
        todas_contas_grade = list(dict.fromkeys(c for g in self.grade.values() for c in g.contas))
        videos_em_tstauto, falhas_c = self._videos_em_tstauto_contas(todas_contas_grade, agora)
        if falhas_c:
            motivo = "; ".join(falhas_c.values())
            restantes = [t for t in tarefas if not any(c in falhas_c for c in t[1].contas)]
            if not restantes:
                raise PlanejamentoAdiado(motivo)
            adiados = sorted({t[1].idioma for t in tarefas if t not in restantes})
            self.adiado_parcial = f"{', '.join(adiados)} adiado(s): {motivo}"[:300]
            tarefas = restantes

        # Seleção em passadas por (dia, idioma), antes de qualquer gravação. Cada rodada seleciona (já cortada no
        # teto da grade) tirando os vídeos já conferidos e não `ready`, e confere o status (filtro e) só do vídeo
        # que cada conta vai usar; até RODADAS_FILTRO_E rodadas para repor quem saiu. A seleção final só aceita
        # vídeo conferido e `ready`. O status fica em cache entre ciclos (o orçamento do ciclo pode cortar a
        # conferência no meio; o ciclo seguinte continua). 10/12/2026: conferir o pool inteiro (~3.800 vídeos de
        # 7 dias, a maioria da biblioteca da USD 01, que em lote dá 400 e cai para uma chamada por vídeo)
        # estourava o limite do app (#4).
        def _selecionar(grade: GradeIdioma, prontos: set[str] | None) -> ResultadoSelecao:
            return selecionar(
                enviados,
                idioma=grade.idioma,
                agora=agora,
                janela_dias=self.janela_dias,
                max_conjuntos=grade.conjuntos,
                max_anuncios=grade.anuncios,
                ja_em_subidas_reais=ja_em_subidas_reais,
                ja_com_anuncio_clickup=ja_com_anuncio_clickup,
                videos_em_tstauto=videos_em_tstauto,
                verificar_triagem=verificar_triagem,
                videos_prontos=prontos,
                pessoas=pessoas,
            )

        todos_ids = {str(r["meta_id"]) for r in enviados if r.get("meta_id")}
        for _rodada in range(RODADAS_FILTRO_E):
            conhecidos = self._status_videos_validos()
            provisorio = todos_ids - {v for v, pronto in conhecidos.items() if not pronto}
            novos: set[str] = set()
            for _dia, grade, faltantes in tarefas:
                contas_da_tarefa = [c for _, c in faltantes]
                for cj in _selecionar(grade, provisorio).conjuntos:
                    for arq in cj.arquivos:
                        for conta in contas_da_tarefa:
                            vid = escolher_video_para_conta(arq, conta, grade.contas)
                            if vid and str(vid) not in conhecidos:
                                novos.add(str(vid))
            if not novos:
                break
            self._conferir_status_videos(sorted(novos))
        videos_prontos = {v for v, pronto in self._status_videos_validos().items() if pronto}
        selecoes = {(dia, grade.idioma): _selecionar(grade, videos_prontos) for dia, grade, _ in tarefas}
        for dia, grade, _ in tarefas:
            log.info("tstauto-subida: seleção %s %s: %d conjunto(s) com vídeo pronto",
                     dia.isoformat(), grade.idioma, len(selecoes[(dia, grade.idioma)].conjuntos))

        # Para cada (dia, grade), roda seleção pura e resolve status da conta + modelo
        planos_validos: list[PlanoConta] = []
        criadas = 0
        volume_por_pagina: dict[str, tuple[int, int]] = {}
        desde_modelo = agora - timedelta(days=JANELA_MODELO_DIAS)

        for dia, grade, faltantes in tarefas:
            inicio_em = grade.inicio_no_dia(dia)
            selecao = selecoes[(dia, grade.idioma)]

            for prio, conta in faltantes:
                act = self.contas.get(conta)
                if not act:
                    self._gravar_subida_terminal(
                        dia=dia, idioma=grade.idioma, conta=conta, prioridade=prio,
                        inicio_em=inicio_em, status="conta_inativa",
                        detalhe="conta não encontrada em META_CONTAS",
                    )
                    criadas += 1
                    continue

                if self.meta.conta_pausada(conta):
                    continue

                try:
                    info_conta = self.meta.status_conta(act, conta=conta)
                except (LimiteDaMeta, ContaPausadaPorLimite):
                    continue
                except ErroDaMeta as e:
                    if self._falha_transitoria(dia, grade, conta, prio, inicio_em, agora,
                                               f"erro ao ler status da conta: {e}"):
                        criadas += 1
                    continue

                acc_status = int(info_conta.get("account_status") or 0)
                tz_name = str(info_conta.get("timezone_name") or "") or None
                if acc_status != 1:
                    motivo = f"account_status={acc_status}"
                    if info_conta.get("disable_reason") is not None:
                        motivo += f", disable_reason={info_conta['disable_reason']}"
                    self._gravar_subida_terminal(
                        dia=dia, idioma=grade.idioma, conta=conta, prioridade=prio,
                        inicio_em=inicio_em, status="conta_inativa", detalhe=motivo,
                    )
                    criadas += 1
                    continue

                if not selecao.conjuntos:
                    det = "nenhum criativo elegível no pool"
                    if selecao.aguardando_2h:
                        det += f" ({selecao.aguardando_2h} grupo(s) aguardando 2h)"
                    self._gravar_subida_terminal(
                        dia=dia, idioma=grade.idioma, conta=conta, prioridade=prio,
                        inicio_em=inicio_em, status="sem_criativos", detalhe=det,
                    )
                    criadas += 1
                    continue

                try:
                    modelo = self.meta.buscar_modelo(
                        act, grade.idioma, self.tag, desde_modelo,
                        conta=conta, modelo_campanha_id=grade.modelo_da_conta(conta),
                    )
                except (LimiteDaMeta, ContaPausadaPorLimite):
                    continue
                except ErroDaMeta as e:
                    if self._falha_transitoria(dia, grade, conta, prio, inicio_em, agora,
                                               f"erro ao buscar modelo: {e}"):
                        criadas += 1
                    continue

                if modelo is None:
                    self._gravar_subida_terminal(
                        dia=dia, idioma=grade.idioma, conta=conta, prioridade=prio,
                        inicio_em=inicio_em, status="erro",
                        detalhe=f"nenhuma campanha modelo válida ({grade.idioma}) nos últimos {JANELA_MODELO_DIAS} dias",
                    )
                    criadas += 1
                    continue

                # Lê ads_volume da página (uma vez por página no planejamento). Sem leitura não planeja a
                # conta (achado 6): adia com aviso e, esgotadas as tentativas, fecha como `sem_espaco`.
                if modelo.page_id not in volume_por_pagina:
                    try:
                        vol = self.meta.volume_pagina(act, modelo.page_id, conta=conta)
                    except (LimiteDaMeta, ContaPausadaPorLimite):
                        continue
                    except ErroDaMeta as e:
                        if self._falha_transitoria(dia, grade, conta, prio, inicio_em, agora,
                                                   f"ads_volume da página {modelo.page_id} indisponível: {e}",
                                                   status_terminal="sem_espaco"):
                            criadas += 1
                        continue
                    if vol is None:
                        self._avisar(
                            f"⚠ *Subida tstauto*: não achei a página {modelo.page_id} no ads_volume da {conta} "
                            f"({grade.idioma}, dia {dia:%d/%m}); não subo sem saber o espaço da página.",
                            f"tstauto-subida-volume-{dia.isoformat()}-{conta}-{modelo.page_id}",
                        )
                        if self._falha_transitoria(dia, grade, conta, prio, inicio_em, agora,
                                                   f"ads_volume sem a página {modelo.page_id}",
                                                   status_terminal="sem_espaco"):
                            criadas += 1
                        continue
                    volume_por_pagina[modelo.page_id] = vol

                planos_validos.append(PlanoConta(
                    dia=dia,
                    idioma=grade.idioma,
                    conta=conta,
                    prioridade=prio,
                    inicio_em=inicio_em,
                    teto_usd=grade.teto_usd,
                    page_id=modelo.page_id,
                    modelo=modelo,
                    conjuntos=list(selecao.conjuntos),
                    timezone_name=tz_name,
                ))

        if not planos_validos:
            return criadas

        # Reserva de página (montando/agendada) + teto global do dia (montando/agendada/no_ar), só linhas reais
        linhas_reservadas = self.painel.listar_subidas(statuses=tuple(sorted(STATUS_TETO_DIA)), simulado=False)
        aplicar_reserva_e_teto(
            planos_validos,
            volume_por_pagina=volume_por_pagina,
            linhas_reservadas_existentes=linhas_reservadas,
            margem_pagina=self.margem_pagina,
            teto_dia_usd=self.teto_dia_usd,
        )

        # Grava cada plano no banco
        for plano in planos_validos:
            grade = self.grade[plano.idioma]
            espelho = plano.prioridade > 1
            nome_camp = gerar_nome_campanha(
                plano.modelo.campanha_nome,
                idioma=plano.idioma,
                dia=plano.dia,
                conta=plano.conta,
                espelho=espelho,
                tag=self.tag,
            )
            detalhes_partes: list[str] = []
            if plano.timezone_name:
                detalhes_partes.append(f"fuso: {plano.timezone_name}")
            if plano.cortados:
                detalhes_partes.append(f"{plano.cortados} anúncio(s) cortado(s) por página/teto")

            if not plano.conjuntos:
                det_sem = "sem espaço na página ou teto do dia"
                if detalhes_partes:
                    det_sem += " · " + " · ".join(detalhes_partes)
                self._gravar_subida_terminal(
                    dia=plano.dia, idioma=plano.idioma, conta=plano.conta, prioridade=plano.prioridade,
                    inicio_em=plano.inicio_em, status="sem_espaco",
                    detalhe=det_sem, page_id=plano.page_id,
                    modelo_campanha_id=plano.modelo.campanha_id,
                    campanha_nome=nome_camp, cortados=plano.cortados,
                )
                criadas += 1
                continue

            status_inicial = "agendada" if self.simulado else "montando"
            linha_subida = self.painel.criar_subida({
                "dia": plano.dia.isoformat(),
                "idioma": plano.idioma,
                "conta": plano.conta,
                "prioridade": plano.prioridade,
                "page_id": plano.page_id,
                "inicio_em": plano.inicio_em.isoformat(),
                "campanha_id": None,
                "campanha_nome": nome_camp,
                "modelo_campanha_id": plano.modelo.campanha_id,
                "orcamento_centavos": plano.orcamento_centavos,
                "conjuntos": plano.num_conjuntos,
                "anuncios": plano.num_anuncios,
                "cortados": plano.cortados,
                "status": status_inicial,
                "tentando_em": None,
                "detalhe": " · ".join(detalhes_partes) or None,
                "simulado": self.simulado,
            })
            subida_id = str(linha_subida["id"])
            itens_db: list[dict[str, Any]] = []
            for conj in plano.conjuntos:
                for arq in conj.arquivos:
                    vid = escolher_video_para_conta(arq, plano.conta, grade.contas)
                    itens_db.append({
                        "subida_id": subida_id,
                        "conjunto_ordem": conj.ordem,
                        "conjunto_nome": conj.nome,
                        "adset_id": None,
                        "arquivo_drive_id": arq.arquivo_drive_id,
                        "arquivo_nome": arq.arquivo_nome,
                        "md5": arq.md5,
                        "video_id": vid,
                        "enviado_em": arq.enviado_em.isoformat(),
                        "ad_id": None,
                        "status": "pendente",
                        "tentativas": 0,
                        "tentando_em": None,
                        "erro": None,
                    })
            try:
                self.painel.gravar_itens(itens_db)
            except Exception as e:  # noqa: BLE001 - achado 15: linha sem itens não pode ficar viva
                log.error("tstauto-subida: falha ao gravar itens da subida %s (%s/%s): %s",
                          subida_id, plano.idioma, plano.conta, e)
                self._descartar_subida_sem_itens(subida_id, status_inicial, e)
                continue
            self._modelos_cache[(plano.conta, plano.modelo.campanha_id)] = plano.modelo
            self._falhas_planejamento.pop((plano.dia.isoformat(), plano.idioma, plano.conta), None)
            criadas += 1

        return criadas

    def _descartar_subida_sem_itens(self, subida_id: str, status_inicial: str, erro: Exception) -> None:
        """Apaga a linha recém-criada (itens vão junto por cascade) para replanejar no próximo ciclo; se nem
        o DELETE passar, cancela a linha (a montagem nunca cria campanha para ela)."""
        try:
            if self.painel.apagar_subida(subida_id, status_inicial):
                return
        except Exception as e2:  # noqa: BLE001
            log.error("tstauto-subida: não consegui apagar a subida %s: %s", subida_id, e2)
        try:
            if self.painel.atualizar_subida_se_status(subida_id, status_inicial, {
                "status": "cancelada",
                "detalhe": f"falha ao gravar itens: {erro}"[:500],
            }):
                # Itens do lote que chegou a gravar voltam ao pool (senão ficariam presos numa linha real).
                self.painel.cortar_itens_sem_anuncio(subida_id)
        except Exception as e3:  # noqa: BLE001
            log.error("tstauto-subida: não consegui cancelar a subida %s: %s", subida_id, e3)

    def _falha_transitoria(self, dia: date, grade: GradeIdioma, conta: str, prio: int, inicio_em: datetime,
                           agora: datetime, motivo: str, *, status_terminal: str = "erro") -> bool:
        """Conta uma falha transitória do planejamento (achado 8). Só grava a linha terminal depois de
        `MAX_FALHAS_PLANEJAMENTO` falhas ou quando faltar pouco para fechar a janela (início − 3 h).
        Devolve True se gravou a linha terminal."""
        chave = (dia.isoformat(), grade.idioma, conta)
        n = self._falhas_planejamento.get(chave, 0) + 1
        self._falhas_planejamento[chave] = n
        fechamento = inicio_em.astimezone(timezone.utc) - timedelta(hours=FOLGA_CATCHUP_H)
        perto_do_fim = agora.astimezone(timezone.utc) >= fechamento - timedelta(minutes=FOLGA_FECHAMENTO_JANELA_MIN)
        if n < MAX_FALHAS_PLANEJAMENTO and not perto_do_fim:
            log.warning("tstauto-subida: falha transitória %d/%d no planejamento de %s/%s (%s): %s",
                        n, MAX_FALHAS_PLANEJAMENTO, grade.idioma, conta, dia, motivo)
            return False
        self._gravar_subida_terminal(
            dia=dia, idioma=grade.idioma, conta=conta, prioridade=prio,
            inicio_em=inicio_em, status=status_terminal,
            detalhe=f"{motivo} (após {n} tentativa(s))"[:500],
        )
        self._falhas_planejamento.pop(chave, None)
        return True

    def _gravar_subida_terminal(
        self,
        *,
        dia: date,
        idioma: str,
        conta: str,
        prioridade: int,
        inicio_em: datetime,
        status: str,
        detalhe: str,
        page_id: str | None = None,
        modelo_campanha_id: str | None = None,
        campanha_nome: str | None = None,
        cortados: int = 0,
    ) -> dict[str, Any]:
        return self.painel.criar_subida({
            "dia": dia.isoformat(),
            "idioma": idioma,
            "conta": conta,
            "prioridade": prioridade,
            "page_id": page_id,
            "inicio_em": inicio_em.isoformat(),
            "campanha_id": None,
            "campanha_nome": campanha_nome,
            "modelo_campanha_id": modelo_campanha_id,
            "orcamento_centavos": 0,
            "conjuntos": 0,
            "anuncios": 0,
            "cortados": cortados,
            "status": status,
            "tentando_em": None,
            "detalhe": detalhe,
            "simulado": self.simulado,
        })

    # ── Montagem idempotente e Ativação ───────────────────────────────────────────────────────────

    def _carregar_modelo(self, conta: str, act: str, idioma: str, modelo_campanha_id: str | None,
                         agora: datetime) -> ModeloCampanha:
        chave = (conta, modelo_campanha_id or f"auto:{idioma}")
        if chave in self._modelos_cache:
            return self._modelos_cache[chave]
        modelo = self.meta.buscar_modelo(
            act, idioma, self.tag, agora - timedelta(days=JANELA_MODELO_DIAS),
            conta=conta, modelo_campanha_id=modelo_campanha_id,
        )
        if modelo is None:
            raise ErroDaMeta(f"modelo {modelo_campanha_id or idioma} não encontrado na {conta}")
        self._modelos_cache[chave] = modelo
        return modelo

    def _subida_ainda_montando(self, subida_id: str) -> dict[str, Any] | None:
        atual = self.painel.obter_subida(subida_id)
        if atual is None or atual.get("status") != "montando":
            return None
        return atual

    def montar_pendentes(self, agora: datetime) -> int:
        """Monta e ativa subidas reais em `montando`, com idempotência e orçamento por ciclo."""
        montando = self.painel.listar_subidas(statuses=("montando",), simulado=False)
        ativadas = 0
        agora_utc = agora.astimezone(timezone.utc)

        for subida in montando:
            self.meta.verificar_orcamento()
            sid = str(subida["id"])
            conta = str(subida.get("conta") or "")
            idioma = str(subida.get("idioma") or "")
            act = self.contas.get(conta)
            if not act:
                self.painel.atualizar_subida_se_status(
                    sid, "montando", {"status": "conta_inativa", "detalhe": "conta ausente em META_CONTAS"}
                )
                self.painel.cortar_itens_sem_anuncio(sid)
                continue

            inicio_em = ler_data(subida.get("inicio_em"))
            if inicio_em is None:
                # Achado 14: sem início válido nunca monta (start_time viraria "agora")
                self._encerrar_subida_com_erro(
                    subida, f"inicio_em inválido ({subida.get('inicio_em')!r}); montagem abortada",
                )
                continue
            if agora_utc > inicio_em.astimezone(timezone.utc) + timedelta(hours=LIMITE_ATIVACAO_DEPOIS_H):
                # A campanha pode ter sido ativada na Meta sem o banco registrar (Supabase fora): pausa de fato.
                campanha_id = str(subida.get("campanha_id") or "")
                if campanha_id and not self._pausar_e_conferir_campanha(campanha_id, conta):
                    self._avisar(
                        f"⚠ *Subida tstauto*: {idioma}/{conta} (dia {subida.get('dia')}) passou de início + 1h e "
                        f"NÃO consegui confirmar a pausa da campanha {campanha_id}. Confira no Gerenciador.",
                        f"tstauto-subida-pausa-falhou-{sid}",
                    )
                if self.painel.atualizar_subida_se_status(
                    sid, "montando",
                    {"status": "erro", "detalhe": "passou de início + 1h sem ativar; campanha mantida pausada"},
                ):
                    self.painel.cortar_itens_sem_anuncio(sid)
                    self._avisar(
                        f"⚠ *Subida tstauto*: {idioma}/{conta} (dia {subida.get('dia')}) passou de início + 1h "
                        f"sem ativar e foi marcada como erro.\nTela: {LINK_DA_TELA}",
                        f"tstauto-subida-ativacao-erro-{sid}",
                    )
                continue

            # Aviso se `montando` sem progresso há >= 60 min (achado 16: progresso real está nos itens)
            atualizado = self._ultimo_progresso(subida, agora_utc)
            if atualizado is not None and (agora_utc - atualizado.astimezone(timezone.utc)) >= timedelta(minutes=AVISO_SEM_PROGRESSO_MIN):
                bucket = int(agora_utc.timestamp() // 3600)
                self._avisar(
                    f"⚠ *Subida tstauto*: {idioma}/{conta} (dia {subida.get('dia')}) está em `montando` sem "
                    f"progresso há mais de {AVISO_SEM_PROGRESSO_MIN} min.\nTela: {LINK_DA_TELA}",
                    f"tstauto-subida-travada-{sid}-{bucket}",
                )

            if self.meta.conta_pausada(conta):
                continue

            try:
                ativou = self._montar_uma_subida(subida, act, agora, inicio_em)
                if ativou:
                    ativadas += 1
            except (LimiteDaMeta, ContaPausadaPorLimite) as e:
                log.warning("tstauto-subida: conta %s pausada por limite durante montagem: %s", conta, e)
                continue
            except OrcamentoCicloEsgotado:
                raise
            except Exception as e:  # noqa: BLE001
                log.exception("tstauto-subida: falha na subida %s (%s/%s)", sid, idioma, conta)
                self._avisar(
                    f"⚠ *Subida tstauto*: falha na montagem de {idioma}/{conta}: {e}",
                    f"tstauto-subida-erro-{sid}",
                )
        return ativadas

    def _ultimo_progresso(self, subida: dict[str, Any], agora_utc: datetime) -> datetime | None:
        """Maior `atualizado_em` entre a subida e os itens dela (os itens só são lidos se a subida em si
        estiver parada há >= 60 min, para não gastar uma leitura por ciclo)."""
        maior = ler_data(subida.get("atualizado_em")) or ler_data(subida.get("criado_em"))
        if maior is None or (agora_utc - maior.astimezone(timezone.utc)) < timedelta(minutes=AVISO_SEM_PROGRESSO_MIN):
            return maior
        try:
            itens = self.painel.listar_itens(str(subida["id"]))
        except Exception as e:  # noqa: BLE001 - aviso nunca derruba a montagem
            log.warning("tstauto-subida: não consegui ler itens para medir progresso: %s", e)
            return maior
        for it in itens:
            dt = ler_data(it.get("atualizado_em"))
            if dt is not None and dt > maior:
                maior = dt
        return maior

    def _encerrar_subida_com_erro(self, subida: dict[str, Any], detalhe: str) -> bool:
        """`montando` -> `erro` (PATCH condicional), devolve ao pool os itens sem anúncio e avisa no grupo."""
        sid = str(subida["id"])
        if not self.painel.atualizar_subida_se_status(sid, "montando", {"status": "erro", "detalhe": detalhe[:500]}):
            return False
        self.painel.cortar_itens_sem_anuncio(sid)
        self._avisar(
            f"⚠ *Subida tstauto*: {subida.get('idioma')}/{subida.get('conta')} (dia {subida.get('dia')}) "
            f"virou erro: {detalhe[:300]}\nTela: {LINK_DA_TELA}",
            f"tstauto-subida-erro-montagem-{sid}",
        )
        return True

    @staticmethod
    def _recente(tentando_em: Any, agora: datetime) -> bool:
        """True se `tentando_em` tem menos de `ESPERA_REPOSTAR_MIN`: a busca por nome logo depois de um
        timeout pode não achar o objeto recém-criado (atraso de indexação), então espera o próximo ciclo."""
        dt = ler_data(tentando_em) if not isinstance(tentando_em, datetime) else tentando_em
        if dt is None:
            return False
        return agora.astimezone(timezone.utc) - dt.astimezone(timezone.utc) < timedelta(minutes=ESPERA_REPOSTAR_MIN)

    def _garantir_campanha(self, atual: dict[str, Any], act: str, modelo: ModeloCampanha,
                           agora: datetime) -> str | None:
        """Acha a campanha pelo nome ou cria (POST sem retry, `tentando_em` gravado antes). Devolve o id ou
        None se é para esperar o próximo ciclo (ou se a subida virou erro depois de 3 POSTs falhos)."""
        sid = str(atual["id"])
        conta = str(atual["conta"])
        campanha_nome = str(atual.get("campanha_nome") or "")
        chave = f"camp:{sid}"

        existente = self.meta.buscar_campanha_por_nome(act, campanha_nome, conta=conta)
        if existente:
            campanha_id = str(existente["id"])
        else:
            if self._recente(atual.get("tentando_em"), agora):
                log.info("tstauto-subida: campanha de %s ainda não apareceu na busca; espero antes de repostar", sid)
                return None
            if not self.painel.atualizar_subida_se_status(sid, "montando", {"tentando_em": agora.isoformat()}):
                return None
            n = self._tentativas_obj.get(chave, 0) + 1
            self._tentativas_obj[chave] = n
            try:
                campanha_id = self.meta.criar_campanha(
                    act,
                    nome=campanha_nome,
                    orcamento_centavos=int(atual.get("orcamento_centavos") or TRAVA_CENTAVOS),
                    modelo=modelo,
                    conta=conta,
                )
            except (LimiteDaMeta, OrcamentoCicloEsgotado):
                # Recusado antes de criar (limite da Meta ou orçamento do ciclo, que barra antes do envio):
                # não gasta tentativa e libera a marca
                self._tentativas_obj[chave] = n - 1
                self.painel.atualizar_subida_se_status(sid, "montando", {"tentando_em": None})
                raise
            except ContaPausadaPorLimite:
                # Barrado antes do POST; a marca fica (a próxima rodada procura pelo nome)
                self._tentativas_obj[chave] = n - 1
                raise
            except ErroDaMeta as e:
                log.warning("tstauto-subida: POST da campanha de %s falhou (%d/%d): %s",
                            sid, n, MAX_TENTATIVAS_OBJETO, e)
                if n < MAX_TENTATIVAS_OBJETO:
                    return None
                # Última chance: pode ter criado sem responder
                try:
                    achada = self.meta.buscar_campanha_por_nome(act, campanha_nome, conta=conta)
                except ErroDaMeta:
                    achada = None
                if not achada:
                    self._encerrar_subida_com_erro(
                        atual, f"campanha não criada após {n} tentativas: {e}",
                    )
                    self._tentativas_obj.pop(chave, None)
                    return None
                campanha_id = str(achada["id"])
        if not self.painel.atualizar_subida_se_status(
            sid, "montando", {"campanha_id": campanha_id, "tentando_em": None}
        ):
            return None
        self._tentativas_obj.pop(chave, None)
        return campanha_id

    def _montar_uma_subida(self, subida: dict[str, Any], act: str, agora: datetime,
                           inicio_em: datetime) -> bool:
        sid = str(subida["id"])
        conta = str(subida["conta"])
        idioma = str(subida["idioma"])

        # Relê status antes de começar
        atual = self._subida_ainda_montando(sid)
        if atual is None:
            return False

        # Itens ANTES de qualquer POST: subida sem item vivo nunca cria campanha (achado 15)
        itens = self.painel.listar_itens(sid)
        if not atual.get("campanha_id") and not any(it.get("status") != "cortado" for it in itens):
            self._encerrar_subida_com_erro(atual, "subida sem itens; nenhuma campanha criada")
            return False

        modelo = self._carregar_modelo(conta, act, idioma, atual.get("modelo_campanha_id"), agora)

        # 1. Campanha (sempre procura pelo nome antes de criar!)
        campanha_id = atual.get("campanha_id")
        if not campanha_id:
            campanha_id = self._garantir_campanha(atual, act, modelo, agora)
            if not campanha_id:
                return False

        # 2. Itens agrupados por conjunto
        por_conjunto: dict[int, list[dict[str, Any]]] = {}
        for it in itens:
            if it.get("status") == "cortado":
                continue
            por_conjunto.setdefault(int(it["conjunto_ordem"]), []).append(it)

        conjuntos_na_meta: dict[str, dict[str, Any]] | None = None
        anuncios_na_meta: dict[tuple[str, str], dict[str, Any]] | None = None

        for ordem in sorted(por_conjunto):
            grupo_itens = por_conjunto[ordem]
            pendentes = [it for it in grupo_itens if it.get("status") == "pendente"]
            if not pendentes:
                continue

            self.meta.verificar_orcamento()

            # Relê `cancelar` antes de cada conjunto!
            if self._subida_ainda_montando(sid) is None:
                return False

            # 2a. Conjunto (#NN)
            adset_id = next((str(it["adset_id"]) for it in grupo_itens if it.get("adset_id")), None)
            conjunto_nome = str(grupo_itens[0]["conjunto_nome"])
            if not adset_id:
                if conjuntos_na_meta is None:
                    conjuntos_na_meta = self.meta.listar_conjuntos_campanha(str(campanha_id), conta=conta)
                if conjunto_nome in conjuntos_na_meta:
                    adset_id = str(conjuntos_na_meta[conjunto_nome]["id"])
                else:
                    if any(self._recente(it.get("tentando_em"), agora) for it in grupo_itens):
                        # POST recente sem id: espera a Meta indexar antes de repostar (achado 9)
                        continue
                    chave = f"conj:{sid}:{ordem}"
                    n = self._tentativas_obj.get(chave, 0) + 1
                    self._tentativas_obj[chave] = n
                    # Grava tentando_em antes do POST
                    self.painel.atualizar_itens_do_conjunto(sid, ordem, {"tentando_em": agora.isoformat()})
                    for it in grupo_itens:
                        it["tentando_em"] = agora.isoformat()
                    try:
                        adset_id = self.meta.criar_conjunto(
                            act,
                            campanha_id=str(campanha_id),
                            nome=conjunto_nome,
                            inicio_em=inicio_em,
                            modelo=modelo,
                            trava_centavos=TRAVA_CENTAVOS,
                            conta=conta,
                        )
                    except (LimiteDaMeta, OrcamentoCicloEsgotado):
                        self._tentativas_obj[chave] = n - 1
                        self.painel.atualizar_itens_do_conjunto(sid, ordem, {"tentando_em": None})
                        raise
                    except ContaPausadaPorLimite:
                        self._tentativas_obj[chave] = n - 1
                        raise
                    except ErroDaMeta as e:
                        log.warning("tstauto-subida: POST do conjunto %s (%s) falhou (%d/%d): %s",
                                    conjunto_nome, sid, n, MAX_TENTATIVAS_OBJETO, e)
                        if n < MAX_TENTATIVAS_OBJETO:
                            self.painel.atualizar_itens_do_conjunto(sid, ordem, {"erro": f"conjunto: {e}"[:500]})
                            continue
                        try:
                            achado_conj = self.meta.listar_conjuntos_campanha(
                                str(campanha_id), conta=conta).get(conjunto_nome)
                        except ErroDaMeta:
                            achado_conj = None
                        if not achado_conj:
                            # Desiste do conjunto: itens sem anúncio viram erro (na ativação voltam ao pool)
                            for it in pendentes:
                                self.painel.atualizar_item(it["id"], {
                                    "status": "erro", "tentando_em": None,
                                    "erro": f"conjunto não criado após {n} tentativas: {e}"[:500],
                                })
                                it["status"] = "erro"
                            self._tentativas_obj.pop(chave, None)
                            continue
                        adset_id = str(achado_conj["id"])
                    self._tentativas_obj.pop(chave, None)
                    conjuntos_na_meta[conjunto_nome] = {"id": adset_id, "name": conjunto_nome}
                self.painel.atualizar_itens_do_conjunto(sid, ordem, {"adset_id": adset_id, "tentando_em": None})
                for it in grupo_itens:
                    it["adset_id"] = adset_id
                    it["tentando_em"] = None

            # 2b. Anúncios do conjunto
            for it in pendentes:
                self.meta.verificar_orcamento()
                item_id = it["id"]
                nome_ad = sem_extensao(str(it["arquivo_nome"]))
                video_id = str(it.get("video_id") or "")

                # Item com marca tentando_em e sem ad_id -> procura pelo nome primeiro!
                if it.get("tentando_em") and not it.get("ad_id"):
                    if anuncios_na_meta is None:
                        anuncios_na_meta = self.meta.listar_anuncios_campanha(str(campanha_id), conta=conta)
                    achado = anuncios_na_meta.get((adset_id, nome_ad))
                    if achado:
                        self.painel.atualizar_item(item_id, {
                            "ad_id": str(achado["id"]),
                            "status": "criado",
                            "tentando_em": None,
                            "erro": None,
                        })
                        it["ad_id"] = str(achado["id"])
                        it["status"] = "criado"
                        continue
                    if self._recente(it.get("tentando_em"), agora):
                        # POST recente e o anúncio ainda não aparece: espera a indexação antes de repostar
                        continue

                # Miniatura preferida: se vazia, fica pendente e tenta no próximo ciclo (sem gastar tentativa)
                thumb_url = self._miniatura(video_id, conta)
                if not thumb_url:
                    if it.get("erro") != "miniatura ainda indisponível":
                        # Sem `atualizado_em`: esperar miniatura não é progresso (aviso de 60 min continua valendo)
                        self.painel.atualizar_item(item_id, {"erro": "miniatura ainda indisponível"}, progresso=False)
                        it["erro"] = "miniatura ainda indisponível"
                    continue

                tentativas_antes = int(it.get("tentativas") or 0)
                novas_tentativas = tentativas_antes + 1
                self.painel.atualizar_item(item_id, {
                    "tentando_em": agora.isoformat(),
                    "tentativas": novas_tentativas,
                })
                it["tentando_em"] = agora.isoformat()
                it["tentativas"] = novas_tentativas

                try:
                    payload_cr = montar_criativo_subida(
                        modelo.criativo, video_id=video_id, image_url=thumb_url, nome_anuncio=nome_ad,
                    )
                    cr_id = self.meta.criar_criativo(act, payload_cr, conta=conta)
                    ad_id = self.meta.criar_anuncio(
                        act,
                        adset_id=adset_id,
                        nome=nome_ad,
                        creative_id=cr_id,
                        status="ACTIVE",
                        tracking_specs=modelo.tracking_specs,
                        conversion_domain=modelo.conversion_domain,
                        conta=conta,
                    )
                except (LimiteDaMeta, OrcamentoCicloEsgotado):
                    # Recusado antes de criar o anúncio (o orçamento do ciclo barra antes do envio): não gasta
                    # tentativa e libera a marca
                    self.painel.atualizar_item(item_id, {
                        "tentativas": tentativas_antes,
                        "tentando_em": None,
                    })
                    it["tentativas"] = tentativas_antes
                    it["tentando_em"] = None
                    raise
                except ContaPausadaPorLimite:
                    # Não gasta tentativa, mas NUNCA zera `tentando_em` (achado 1): a próxima rodada procura
                    # pelo nome antes de repostar.
                    self.painel.atualizar_item(item_id, {"tentativas": tentativas_antes})
                    it["tentativas"] = tentativas_antes
                    raise
                except ErroDaMeta as e:
                    # Se foi erro 5xx/conexão após criar, mantém tentando_em para achar pelo nome na próxima!
                    if novas_tentativas >= MAX_TENTATIVAS_ITEM:
                        # Última chance: conferir se não chegou a criar pelo nome antes de marcar erro
                        try:
                            anuncios_check = self.meta.listar_anuncios_campanha(str(campanha_id), conta=conta)
                            achado = anuncios_check.get((adset_id, nome_ad))
                        except Exception:  # noqa: BLE001
                            achado = None
                        if achado:
                            self.painel.atualizar_item(item_id, {
                                "ad_id": str(achado["id"]),
                                "status": "criado",
                                "tentando_em": None,
                                "erro": None,
                            })
                            it["ad_id"] = str(achado["id"])
                            it["status"] = "criado"
                            continue
                        self.painel.atualizar_item(item_id, {
                            "status": "erro",
                            "erro": str(e)[:500],
                            "tentando_em": None,
                        })
                        it["status"] = "erro"
                    else:
                        self.painel.atualizar_item(item_id, {"erro": str(e)[:500]})
                    continue

                self.painel.atualizar_item(item_id, {
                    "ad_id": ad_id,
                    "status": "criado",
                    "tentando_em": None,
                    "erro": None,
                })
                it["ad_id"] = ad_id
                it["status"] = "criado"
                it["tentando_em"] = None
                if anuncios_na_meta is not None:
                    anuncios_na_meta[(adset_id, nome_ad)] = {"id": ad_id, "name": nome_ad, "adset_id": adset_id}

        # 3. Verifica se já pode ativar (todos os itens fora de pendente OU prazo início - 30 min)
        itens_finais = self.painel.listar_itens(sid)
        tem_pendente = any(it.get("status") == "pendente" for it in itens_finais)
        no_prazo = agora.astimezone(timezone.utc) >= (
            inicio_em.astimezone(timezone.utc) - timedelta(minutes=PRAZO_ATIVACAO_ANTES_MIN)
        )
        if tem_pendente and not no_prazo:
            return False

        return self._finalizar_e_ativar(atual, act, str(campanha_id), itens_finais, agora)

    def _finalizar_e_ativar(
        self,
        subida: dict[str, Any],
        act: str,
        campanha_id: str,
        itens: list[dict[str, Any]],
        agora: datetime,
    ) -> bool:
        sid = str(subida["id"])
        conta = str(subida["conta"])
        idioma = str(subida["idioma"])
        page_id = str(subida.get("page_id") or "")
        dia = date.fromisoformat(str(subida["dia"])[:10])
        grade = self.grade.get(idioma)
        teto_usd = grade.teto_usd if grade else 1000.0

        # Relê `cancelar` antes de ativar!
        if self._subida_ainda_montando(sid) is None:
            return False

        # Agrupa itens por conjunto_ordem
        por_conjunto: dict[int, list[dict[str, Any]]] = {}
        cortados_previos = int(subida.get("cortados") or 0)
        for it in itens:
            por_conjunto.setdefault(int(it["conjunto_ordem"]), []).append(it)

        # No prazo, itens ainda pendentes ou em erro (sem ad_id) viram cortado e voltam ao pool (achado 12)
        novos_cortados = 0
        for grupo in por_conjunto.values():
            for it in grupo:
                if it.get("status") in ("pendente", "erro") and not it.get("ad_id"):
                    self.painel.atualizar_item(it["id"], {"status": "cortado", "tentando_em": None})
                    it["status"] = "cortado"
                    novos_cortados += 1
        notas: list[str] = []

        conjuntos_com_ads: list[tuple[int, str, list[dict[str, Any]]]] = []
        conjuntos_vazios: list[tuple[int, str | None]] = []
        for ordem in sorted(por_conjunto):
            grupo = por_conjunto[ordem]
            criados = [it for it in grupo if it.get("status") == "criado" and it.get("ad_id")]
            adset_id = next((str(it["adset_id"]) for it in grupo if it.get("adset_id")), None)
            if criados and adset_id:
                conjuntos_com_ads.append((ordem, adset_id, criados))
            else:
                conjuntos_vazios.append((ordem, adset_id))

        # Conjuntos vazios -> PAUSED (obrigatório) e trava 0 em chamada separada tolerante (achado 4)
        for _, adset_id in conjuntos_vazios:
            if adset_id:
                nota = self._pausar_conjunto_e_zerar_trava(adset_id, conta)
                if nota:
                    notas.append(nota)

        # Modo `pausado`: não ativa nada, vai para status terminal `pausada`
        if self.modo == "pausado":
            n_conj = len(conjuntos_com_ads)
            n_ads = sum(len(c[2]) for c in conjuntos_com_ads)
            orc = orcamento_campanha_centavos(n_conj, teto_usd)
            self.painel.atualizar_subida_se_status(sid, "montando", {
                "status": "pausada",
                "conjuntos": n_conj,
                "anuncios": n_ads,
                "cortados": cortados_previos + novos_cortados,
                "orcamento_centavos": orc,
                "detalhe": _juntar_detalhe(subida.get("detalhe"), notas),
            })
            return False

        # Modo `1`: relê ads_volume + teto do dia e corta conjuntos do fim se preciso!
        outras = [
            r for r in self.painel.listar_subidas(statuses=tuple(sorted(STATUS_TETO_DIA)), simulado=False)
            if str(r["id"]) != sid
        ]
        cortou_por_espaco = False
        ads_em_conjunto_pausado = 0

        def _cortar_do_fim() -> None:
            # Conjunto já com anúncios: fica PAUSED; os itens continuam `criado` (têm ad_id e não voltam ao
            # pool, achado 11) e o corte vai para `cortados` e para o detalhe.
            nonlocal cortou_por_espaco, novos_cortados, ads_em_conjunto_pausado
            _, adset_rem, criados_rem = conjuntos_com_ads.pop()
            cortou_por_espaco = True
            nota_rem = self._pausar_conjunto_e_zerar_trava(adset_rem, conta)
            if nota_rem:
                notas.append(nota_rem)
            novos_cortados += len(criados_rem)
            ads_em_conjunto_pausado += len(criados_rem)

        # Re-checa reserva de página (só montando/agendada de outras linhas; o no_ar já está no ads_volume)
        if conjuntos_com_ads:
            if not page_id:
                raise ErroDaMeta("subida sem page_id: não dá para conferir o espaço da página")
            try:
                vol = self.meta.volume_pagina(act, page_id, conta=conta)
            except (LimiteDaMeta, ContaPausadaPorLimite):
                raise
            except ErroDaMeta as e:
                log.warning("tstauto-subida: ads_volume indisponível na ativação de %s: %s; tento no próximo ciclo",
                            sid, e)
                return False
            if vol is None:
                # Achado 6: sem saber o espaço da página não ativa (até início + 1 h, depois vira erro)
                self._avisar(
                    f"⚠ *Subida tstauto*: não achei a página {page_id} no ads_volume da {conta} na ativação de "
                    f"{idioma} ({dia:%d/%m}); a campanha segue pausada até a leitura voltar.",
                    f"tstauto-subida-volume-ativacao-{sid}",
                )
                return False
            rodando, limite = vol
            reservados_outras = sum(
                _contar_anuncios_linha_existente(r)
                for r in outras
                if r.get("status") in STATUS_RESERVADOS and str(r.get("page_id") or "") == page_id
            )
            livre = limite - rodando - self.margem_pagina - reservados_outras
            while conjuntos_com_ads and sum(len(c[2]) for c in conjuntos_com_ads) > livre:
                _cortar_do_fim()

        # Re-checa teto global do dia (montando/agendada/no_ar reais do mesmo dia, achado 5)
        if conjuntos_com_ads:
            teto_dia_centavos = max(0, int(round(self.teto_dia_usd * 100)))
            usado_outras = sum(
                _orcamento_linha_existente(r)
                for r in outras
                if str(r.get("dia") or "")[:10] == dia.isoformat()
            )
            saldo_dia = teto_dia_centavos - usado_outras
            while conjuntos_com_ads and orcamento_campanha_centavos(len(conjuntos_com_ads), teto_usd) > saldo_dia:
                _cortar_do_fim()
        if ads_em_conjunto_pausado:
            notas.append(f"{ads_em_conjunto_pausado} anúncio(s) já criado(s) ficaram em conjunto pausado "
                         f"(corte de página/teto na ativação)")

        if not conjuntos_com_ads:
            novo_status = "sem_espaco" if cortou_por_espaco else "erro"
            detalhe = "sem espaço na página ou teto do dia na ativação" if cortou_por_espaco else "nenhum anúncio criado para ativar"
            if self.painel.atualizar_subida_se_status(sid, "montando", {
                "status": novo_status,
                "conjuntos": 0,
                "anuncios": 0,
                "cortados": cortados_previos + novos_cortados,
                "orcamento_centavos": 0,
                "detalhe": _juntar_detalhe(detalhe, notas),
            }):
                self.painel.cortar_itens_sem_anuncio(sid)
                if novo_status == "erro":
                    self._avisar(
                        f"⚠ *Subida tstauto*: erro na ativação de {idioma}/{conta} ({dia:%d/%m}): {detalhe}.\n"
                        f"Tela: {LINK_DA_TELA}",
                        f"tstauto-subida-ativacao-erro-{sid}",
                    )
            return False

        # Relê `cancelar` uma última vez antes de ativar na Meta
        if self._subida_ainda_montando(sid) is None:
            return False

        # Ativa cada conjunto com anúncios. Começada a ativação, ela vai até o fim sem o freio de uso nem o
        # orçamento do ciclo: parar no meio deixaria conjuntos ACTIVE com a campanha PAUSED.
        for _, adset_id, _ in conjuntos_com_ads:
            self.meta.atualizar_objeto(adset_id, {"status": "ACTIVE"}, conta=conta,
                                       checar_orcamento=False, freio_uso=False)

        n_conj = len(conjuntos_com_ads)
        n_ads = sum(len(c[2]) for c in conjuntos_com_ads)
        orc = orcamento_campanha_centavos(n_conj, teto_usd)

        # Ajusta orçamento e ativa a campanha
        self.meta.atualizar_objeto(campanha_id, {"daily_budget": orc, "status": "ACTIVE"}, conta=conta,
                                   checar_orcamento=False, freio_uso=False)

        # PATCH condicional: se alguém clicou em cancelar nesse instante, pausa a campanha de volta!
        campos_fim: dict[str, Any] = {
            "status": "agendada",
            "conjuntos": n_conj,
            "anuncios": n_ads,
            "cortados": cortados_previos + novos_cortados,
            "orcamento_centavos": orc,
        }
        if notas:
            campos_fim["detalhe"] = _juntar_detalhe(subida.get("detalhe"), notas)
        ok = self.painel.atualizar_subida_se_status(sid, "montando", campos_fim)
        if not ok:
            log.warning("tstauto-subida: corrida com cancelamento ao ativar %s; pausando campanha %s de volta",
                        sid, campanha_id)
            self._pausar_e_conferir_campanha(campanha_id, conta)
            return False
        return True

    def _pausar_conjunto_e_zerar_trava(self, adset_id: str, conta: str) -> str | None:
        """`status: PAUSED` (obrigatório, levanta se falhar) e a trava 0 numa chamada separada que nunca
        derruba a ativação (achado 4): conjunto pausado não entrega, a trava 0 é só higiene.
        Devolve uma nota para o detalhe se a Meta recusou a trava 0."""
        self.meta.atualizar_objeto(adset_id, {"status": "PAUSED"}, conta=conta,
                                   checar_orcamento=False, freio_uso=False)
        try:
            self.meta.zerar_trava(adset_id, conta=conta, checar_orcamento=False, freio_uso=False)
        except ErroDaMeta as e:
            log.warning("tstauto-subida: Meta recusou trava 0 no conjunto %s (fica PAUSED): %s", adset_id, e)
            return f"trava 0 recusada no conjunto {adset_id} (pausado)"
        return None

    # ── Aviso consolidado do dia ──────────────────────────────────────────────────────────────────

    def _enviar_avisos_do_dia(self, agora: datetime) -> None:
        if self.simulado:
            return
        agora_brt = agora.astimezone(BRT)
        dias = [agora_brt.date(), agora_brt.date() + timedelta(days=1)]
        subidas = self.painel.listar_subidas(dias=dias, simulado=False)
        por_dia: dict[date, list[dict[str, Any]]] = {}
        for s in subidas:
            try:
                d = date.fromisoformat(str(s["dia"])[:10])
            except ValueError:
                continue
            por_dia.setdefault(d, []).append(s)

        for d, lista in por_dia.items():
            if d in self._dias_avisados:
                continue
            if not lista or any(s.get("status") == "montando" for s in lista):
                continue
            texto = texto_aviso_dia(d, lista)
            self._avisar(texto, f"tstauto-subida-{d.isoformat()}")
            self._dias_avisados.add(d)


# ── Fase 0: teste de fumaça ───────────────────────────────────────────────────────────────────────

def executar_fumaca(
    meta: MetaSubida,
    banco,
    clickup,
    contas: dict[str, str],
    *,
    conta: str,
    idioma: str,
    grade: dict[str, GradeIdioma] | None = None,
    tag: str = TAG_PADRAO,
    grupo: str = GRUPO_PADRAO,
    agora: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
) -> dict[str, Any]:
    """Fase 0 (`--fumaca CONTA IDIOMA`): cria campanha + 1 conjunto + 1 anúncio PAUSED com start_time
    amanhã, valida leitura de volta, mede `ads_volume` em dois estados (PAUSED; depois campanha e conjunto
    ACTIVE com start_time futuro) e apaga a campanha conferindo DELETED.
    """
    idioma_up = idioma.strip().upper()
    act = contas.get(conta)
    if not act:
        raise ValueError(f"conta {conta!r} não encontrada em META_CONTAS")

    info = meta.status_conta(act, conta=conta)
    if int(info.get("account_status") or 0) != 1:
        raise RuntimeError(f"conta {conta} inativa (account_status={info.get('account_status')})")

    g = (grade or ler_grade(None)).get(idioma_up)
    override = g.modelo_da_conta(conta) if g else None
    agora_dt = agora()
    modelo = meta.buscar_modelo(act, idioma_up, tag, agora_dt - timedelta(days=JANELA_MODELO_DIAS),
                                conta=conta, modelo_campanha_id=override)
    if modelo is None:
        raise RuntimeError(f"nenhum modelo válido encontrado em {conta} para {idioma_up}")

    # Escolhe vídeo do pool (preferindo vídeo de outra conta que já tem anúncio para não queimar o pool)
    enviados = _ler_enviados(banco)
    candidatos = [
        r for r in enviados
        if str(r.get("tipo") or "").lower() == "video"
        and len(idiomas_do_nome(str(r.get("arquivo_nome") or ""))) == 1
        and idiomas_do_nome(str(r.get("arquivo_nome") or ""))[0] == idioma_up
        and r.get("meta_id")
    ]
    if not candidatos:
        raise RuntimeError(f"nenhum vídeo {idioma_up} encontrado em enviados")

    com_anuncio: set[str] = set()
    if clickup is not None:
        dids = sorted({str(r["arquivo_drive_id"]) for r in candidatos if r.get("arquivo_drive_id")})
        for i in range(0, len(dids), 200):
            for item in clickup.anuncios_por_arquivo(dids[i:i + 200]):
                if item.get("arquivo_drive_id"):
                    com_anuncio.add(str(item["arquivo_drive_id"]))

    # Prioridade: (1) outra conta + já tem anúncio; (2) outra conta; (3) própria conta + já tem anúncio; (4) qualquer
    # Mais novos primeiro (vídeos antigos podem já não estar `ready` na biblioteca), depois a prioridade (sort estável).
    candidatos.sort(key=lambda r: str(r.get("enviado_em") or ""), reverse=True)
    candidatos.sort(key=lambda r: (
        0 if str(r.get("conta") or "") != conta else 1,
        0 if str(r.get("arquivo_drive_id") or "") in com_anuncio else 1,
    ))

    escolhido = None
    thumb_url = None
    for cand in candidatos[:30]:
        vid = str(cand["meta_id"])
        st = meta.estados_dos_videos([vid]).get(vid)
        if st != "ready":
            continue
        uri = meta.miniatura_preferida(vid, conta=conta)
        if uri:
            escolhido = cand
            thumb_url = uri
            break
    if escolhido is None or thumb_url is None:
        raise RuntimeError(f"nenhum vídeo {idioma_up} ready com miniatura encontrado para fumaça")

    video_id = str(escolhido["meta_id"])
    dia_amanha = agora_dt.astimezone(BRT).date() + timedelta(days=1)
    inicio_amanha = g.inicio_no_dia(dia_amanha) if g else datetime.combine(dia_amanha, hora_dia(9, 0), tzinfo=BRT)
    nome_camp = gerar_nome_campanha(modelo.campanha_nome, idioma=idioma_up, dia=dia_amanha,
                                    conta=conta, espelho=False, tag=tag, fumaca=True)
    nome_conj = f"FUMACA-{idioma_up} #01"
    nome_ad = f"{sem_extensao(str(escolhido['arquivo_nome']))} FUMACA"

    sem_freio = {"checar_orcamento": False, "freio_uso": False}

    def _medir_volume() -> tuple[tuple[int, int] | None, Any]:
        par = meta.volume_pagina(act, modelo.page_id, conta=conta, **sem_freio)
        return par, copy.deepcopy(getattr(meta, "ultimo_volume_bruto", None))

    vol_antes, bruto_antes = _medir_volume()
    campanha_id: str | None = None
    tentou_criar_campanha = False
    limpeza_ok = False
    relatorio: dict[str, Any] = {
        "conta": conta,
        "idioma": idioma_up,
        "modelo_campanha_id": modelo.campanha_id,
        "page_id": modelo.page_id,
        "video_id": video_id,
        "video_conta_origem": escolhido.get("conta"),
        "espelho_outra_conta": str(escolhido.get("conta") or "") != conta,
        "ads_volume_antes": vol_antes,
        "ads_volume_bruto_antes": bruto_antes,
    }

    try:
        tentou_criar_campanha = True
        campanha_id = meta.criar_campanha(
            act, nome=nome_camp, orcamento_centavos=TRAVA_CENTAVOS, modelo=modelo, conta=conta,
        )
        adset_id = meta.criar_conjunto(
            act, campanha_id=campanha_id, nome=nome_conj, inicio_em=inicio_amanha,
            modelo=modelo, trava_centavos=TRAVA_CENTAVOS, conta=conta,
        )
        payload_cr = montar_criativo_subida(
            modelo.criativo, video_id=video_id, image_url=thumb_url, nome_anuncio=nome_ad,
        )
        cr_id = meta.criar_criativo(act, payload_cr, conta=conta)
        ad_id = meta.criar_anuncio(
            act, adset_id=adset_id, nome=nome_ad, creative_id=cr_id, status="PAUSED",
            tracking_specs=modelo.tracking_specs, conversion_domain=modelo.conversion_domain, conta=conta,
        )

        # Leitura de volta e conferências
        adset_lido = meta.ler_objeto(adset_id, "id,name,status,start_time,daily_min_spend_target",
                                     conta=conta, **sem_freio)
        cr_lido = meta.ler_objeto(cr_id, "id,object_story_spec,asset_feed_spec", conta=conta, **sem_freio)
        videos_no_cr = extrair_videos_de_anuncio({"creative": cr_lido})
        afs_lido = cr_lido.get("asset_feed_spec") or {}
        inicio_lido = ler_data(adset_lido.get("start_time"))
        agora_conf = agora()
        start_futuro = inicio_lido is not None and inicio_lido > agora_conf + timedelta(hours=1)
        relatorio.update({
            "campanha_id": campanha_id,
            "adset_id": adset_id,
            "creative_id": cr_id,
            "ad_id": ad_id,
            "conferencia": {
                "start_time": adset_lido.get("start_time"),
                "start_time_futuro": start_futuro,
                "trava_centavos": int(adset_lido.get("daily_min_spend_target") or 0),
                "video_ok": video_id in videos_no_cr,
                "sem_video_do_modelo": (
                    modelo.video_id_modelo is None
                    or modelo.video_id_modelo == video_id
                    or modelo.video_id_modelo not in videos_no_cr
                ),
                "sem_asset_feed_videos": not bool(afs_lido.get("videos")),
                "ads_volume_legivel": vol_antes is not None,
            },
        })

        # Estado 1: tudo PAUSED
        relatorio["ads_volume_pausado"], relatorio["ads_volume_bruto_pausado"] = _medir_volume()

        # Antes de ativar qualquer coisa: o start_time lido TEM de ser futuro (> agora + 1 h), senão o anúncio
        # entregaria de verdade no estado 2.
        if not start_futuro:
            raise RuntimeError(
                f"fumaça abortada: start_time lido ({adset_lido.get('start_time')!r}) não é > agora + 1 h"
            )

        # Estado 2: anúncio, conjunto e campanha ACTIVE com start_time futuro (seguro: apagada em seguida)
        meta.atualizar_objeto(ad_id, {"status": "ACTIVE"}, conta=conta, **sem_freio)
        meta.atualizar_objeto(adset_id, {"status": "ACTIVE"}, conta=conta, **sem_freio)
        meta.atualizar_objeto(campanha_id, {"status": "ACTIVE"}, conta=conta, **sem_freio)
        relatorio["ads_volume_ativo_futuro"], relatorio["ads_volume_bruto_ativo_futuro"] = _medir_volume()

        # Trava 0 (o que a V2 manda nos conjuntos vazios/cortados): pausa e zera em chamadas separadas
        meta.atualizar_objeto(adset_id, {"status": "PAUSED"}, conta=conta, **sem_freio)
        try:
            meta.zerar_trava(adset_id, conta=conta, **sem_freio)
            lido_trava = meta.ler_objeto(adset_id, "id,daily_min_spend_target", conta=conta, **sem_freio)
            relatorio["conferencia"]["trava_zero_ok"] = int(lido_trava.get("daily_min_spend_target") or 0) == 0
        except ErroDaMeta as e:
            relatorio["conferencia"]["trava_zero_ok"] = False
            relatorio["trava_zero_erro"] = str(e)[:300]
    finally:
        if campanha_id is None and tentou_criar_campanha:
            # POST da campanha estourou o tempo / falhou: pode ter criado sem responder. Procura pelo nome.
            try:
                achada = meta.buscar_campanha_por_nome(act, nome_camp, conta=conta, aceitar_fumaca=True,
                                                       **sem_freio)
                if achada:
                    campanha_id = str(achada["id"])
                    relatorio["campanha_id"] = campanha_id
            except Exception as e:  # noqa: BLE001
                log.error("tstauto-subida --fumaca: não consegui procurar %r depois da falha: %s", nome_camp, e)
                campanha_id = f"(desconhecida: {nome_camp})"
        if campanha_id:
            try:
                if campanha_id.startswith("(desconhecida"):
                    raise RuntimeError("busca por nome falhou")
                meta.atualizar_objeto(campanha_id, {"status": "DELETED"}, conta=conta, **sem_freio)
                lida = meta.ler_objeto(campanha_id, "id,status,effective_status", conta=conta, **sem_freio)
                limpeza_ok = str(lida.get("status") or "").upper() == "DELETED" or str(
                    lida.get("effective_status") or ""
                ).upper() == "DELETED"
            except Exception as e:  # noqa: BLE001
                log.error("tstauto-subida --fumaca: falha ao apagar campanha %s: %s", campanha_id, e)
                limpeza_ok = False
            relatorio["limpeza_ok"] = limpeza_ok
            if not limpeza_ok:
                msg = (
                    f"⚠ *Fumaça tstauto V2*: NÃO consegui apagar/conferir DELETED da campanha {campanha_id} "
                    f"({conta}/{idioma_up}). Apague manualmente e NÃO ligue TSTAUTO_SUBIDA=1!"
                )
                if clickup is not None:
                    try:
                        clickup.avisar_grupo(grupo, msg, f"tstauto-subida-fumaca-limpeza-{campanha_id}")
                    except Exception:  # noqa: BLE001
                        log.warning("tstauto-subida --fumaca: falha ao avisar no grupo sobre limpeza")
                raise RuntimeError(msg)

    relatorio["falhas"] = conferir_fumaca(relatorio)
    relatorio["ok"] = not relatorio["falhas"]
    return relatorio


def conferir_fumaca(relatorio: dict[str, Any]) -> list[str]:
    """Lista as conferências da Fase 0 que falharam (vazia = tudo certo). O CLI sai com código 1 se houver."""
    conf = relatorio.get("conferencia") or {}
    falhas: list[str] = []
    for chave in ("start_time_futuro", "video_ok", "sem_video_do_modelo", "sem_asset_feed_videos",
                  "ads_volume_legivel", "trava_zero_ok"):
        if conf.get(chave) is not True:
            falhas.append(chave)
    if conf.get("trava_centavos") != TRAVA_CENTAVOS:
        falhas.append(f"trava_centavos={conf.get('trava_centavos')}")
    for chave in ("ads_volume_pausado", "ads_volume_ativo_futuro"):
        if relatorio.get(chave) is None:
            falhas.append(f"{chave}=None")
    if relatorio.get("limpeza_ok") is not True:
        falhas.append("limpeza_ok")
    return falhas


# ── Montagem e CLI ────────────────────────────────────────────────────────────────────────────────

def _limpo(env: dict[str, str], nome: str) -> str:
    v = (env.get(nome) or "").strip()
    return v[1:-1].strip() if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"" else v


def montar(cfg, env: dict[str, str], http, banco, triagem, clickup, *,
           modo_forca: str | None = None) -> AutomacaoSubida | None:
    """Monta `AutomacaoSubida` para a thread do serviço (ou None se desligado)."""
    from .reprovados import Painel

    modo = (modo_forca if modo_forca is not None else (_limpo(env, "TSTAUTO_SUBIDA") or "simular")).lower()
    if modo not in MODOS_VALIDOS:
        log.error("tstauto-subida: TSTAUTO_SUBIDA=%r inválido (use 0, simular, pausado ou 1); desligada", modo)
        return None
    if modo == "0":
        log.info("tstauto-subida: desligada (TSTAUTO_SUBIDA=0)")
        return None

    url = _limpo(env, "PAINEL_SUPABASE_URL").rstrip("/")
    chave = _limpo(env, "PAINEL_SUPABASE_SERVICE_ROLE_KEY")
    if not url or not chave:
        log.info("tstauto-subida: desligada (faltam PAINEL_SUPABASE_URL e/ou PAINEL_SUPABASE_SERVICE_ROLE_KEY)")
        return None

    # Achado 10: com até US$ 3.200/dia em jogo, configuração malformada DESLIGA a thread (nunca cai no padrão).
    try:
        grade = ler_grade(_limpo(env, "TSTAUTO_GRADE") or None)
    except (ValueError, TypeError) as e:
        log.error("tstauto-subida: TSTAUTO_GRADE malformada (%s); desligada", e)
        return None

    try:
        hora_p, min_p = _parsear_hora(_limpo(env, "TSTAUTO_SUBIDA_HORA") or str(HORA_PLANEJAMENTO_PADRAO))
    except ValueError as e:
        log.error("tstauto-subida: TSTAUTO_SUBIDA_HORA inválida (%s); desligada", e)
        return None

    try:
        teto_dia = float(_limpo(env, "TSTAUTO_SUBIDA_TETO_DIA_USD") or TETO_DIA_USD_PADRAO)
        if teto_dia != teto_dia or teto_dia in (float("inf"), float("-inf")):
            raise ValueError("não é um número finito")
    except ValueError as e:
        log.error("tstauto-subida: TSTAUTO_SUBIDA_TETO_DIA_USD inválido (%s); desligada", e)
        return None
    if teto_dia <= 0:
        log.warning("tstauto-subida: TSTAUTO_SUBIDA_TETO_DIA_USD=%s <= 0: nada sobe (tudo sai como sem_espaco)",
                    teto_dia)
        teto_dia = 0.0

    try:
        margem_pag = int(_limpo(env, "TSTAUTO_SUBIDA_MARGEM_PAGINA") or MARGEM_PAGINA_PADRAO)
    except ValueError as e:
        log.error("tstauto-subida: TSTAUTO_SUBIDA_MARGEM_PAGINA inválida (%s); desligada", e)
        return None
    if margem_pag < 0:
        log.warning("tstauto-subida: TSTAUTO_SUBIDA_MARGEM_PAGINA=%d negativa; uso 0", margem_pag)
        margem_pag = 0

    try:
        janela_dias = int(_limpo(env, "TSTAUTO_SUBIDA_JANELA_DIAS") or JANELA_DIAS_PADRAO)
    except ValueError as e:
        log.error("tstauto-subida: TSTAUTO_SUBIDA_JANELA_DIAS inválida (%s); desligada", e)
        return None
    janela_dias = max(1, janela_dias)

    auto = AutomacaoSubida(
        MetaSubida(Meta(http, cfg.meta_token, versao=cfg.meta_versao)),
        PainelSubida(Painel(http, url, chave)),
        banco,
        triagem,
        clickup,
        cfg.contas.por_nome,
        grade=grade,
        modo=modo,
        hora_planejamento=hora_p,
        minuto_planejamento=min_p,
        teto_dia_usd=teto_dia,
        margem_pagina=margem_pag,
        janela_dias=janela_dias,
        tag=_limpo(env, "TSTAUTO_TAG") or TAG_PADRAO,
        grupo=_limpo(env, "TSTAUTO_GRUPO") or GRUPO_PADRAO,
    )
    log.info(
        "tstauto-subida: ligada (modo=%s), planejamento às %02d:%02d BRT, teto US$ %.0f/dia, margem página %d",
        modo, hora_p, min_p, teto_dia, margem_pag,
    )
    return auto


def main(argv: list[str] | None = None) -> int:
    import os
    import httpx

    from .banco import Banco
    from .config import Config, ConfigInvalida
    from .supabase import Supabase
    from . import triagem as mod_triagem

    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = Config.do_ambiente()
    except ConfigInvalida as e:
        log.error("configuração: %s", e)
        return 2

    env = dict(os.environ)
    banco = Banco(cfg.banco)
    try:
        with httpx.Client() as http:
            clickup = Supabase(http, cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep) if cfg.supabase_url and cfg.supabase_chave else None

            if "--fumaca" in argv:
                idx = argv.index("--fumaca")
                if idx + 2 >= len(argv):
                    log.error("uso: python -m upload_meta.tstauto_subida --fumaca <CONTA> <IDIOMA>")
                    return 2
                conta_arg, idioma_arg = argv[idx + 1], argv[idx + 2]
                resolvida = cfg.contas.resolver(conta_arg)
                conta_oficial = resolvida[0] if resolvida else conta_arg
                meta_sub = MetaSubida(Meta(http, cfg.meta_token, versao=cfg.meta_versao))
                try:
                    grade = ler_grade(_limpo(env, "TSTAUTO_GRADE") or None)
                    rel = executar_fumaca(
                        meta_sub, banco, clickup, cfg.contas.por_nome,
                        conta=conta_oficial, idioma=idioma_arg, grade=grade,
                        tag=_limpo(env, "TSTAUTO_TAG") or TAG_PADRAO,
                        grupo=_limpo(env, "TSTAUTO_GRUPO") or GRUPO_PADRAO,
                    )
                except Exception as e:  # noqa: BLE001 - qualquer falha da fumaça = código de saída 1
                    log.error("tstauto-subida --fumaca: falhou: %s", e)
                    return 1
                print(json.dumps(rel, ensure_ascii=False, indent=2, default=str))
                if not rel.get("ok"):
                    log.error("tstauto-subida --fumaca: conferências falharam: %s", ", ".join(rel.get("falhas") or []))
                    return 1
                return 0

            triar = mod_triagem.montar(cfg, env, http)
            if triar is not None:
                triar.montar()
            modo_forca = "simular" if "--simular" in argv else None
            auto = montar(cfg, env, http, banco, triar, clickup, modo_forca=modo_forca)
            if auto is None:
                return 2
            resumo = auto.ciclo()
            print(json.dumps(resumo, ensure_ascii=False, indent=2))
            return 0
    finally:
        banco.fechar()


if __name__ == "__main__":
    sys.exit(main())
