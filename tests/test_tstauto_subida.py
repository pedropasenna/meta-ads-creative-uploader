"""Testes da subida automática agendada tstauto V2 (tstauto_subida.py), com falsos em memória."""

from __future__ import annotations

import copy
import json
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any

import httpx
import pytest

from upload_meta.corpo import creator, titulo_visivel
from upload_meta.meta import ErroDaMeta, LimiteDaMeta, Meta
from upload_meta.tstauto import BRT, Conjunto, _idioma, acao_do_conjunto, inicio_do_conjunto
from upload_meta.tstauto_subida import (
    AutomacaoSubida,
    ContaPausadaPorLimite,
    GradeIdioma,
    MetaSubida,
    ModeloCampanha,
    OrcamentoCicloEsgotado,
    PlanoConta,
    TRAVA_CENTAVOS,
    aplicar_reserva_e_teto,
    escolher_video_para_conta,
    executar_fumaca,
    extrair_videos_de_anuncio,
    gerar_nome_campanha,
    janela_de_planejamento_aberta,
    ler_grade,
    limpar_targeting,
    montar,
    montar_criativo_subida,
    orcamento_campanha_centavos,
    selecionar,
)

# 10/12/2026 17:30 BRT = 20:30 UTC (planejamento do dia 11/12/2026)
AGORA_1730_BRT = datetime(2026, 12, 10, 20, 30, tzinfo=timezone.utc)
CONTAS_TESTE = {
    "USD 01": "act_101",
    "USD 02": "act_102",
    "USD 04": "act_104",
    "USD 05": "act_105",
}


# ── Falsos em memória ─────────────────────────────────────────────────────────────────────────────

def _enviado(
    drive_id: str,
    nome: str,
    *,
    conta: str = "USD 01",
    meta_id: str | None = None,
    md5: str | None = None,
    horas_atras: float = 5.0,
    agora: datetime = AGORA_1730_BRT,
    tipo: str = "video",
) -> dict[str, Any]:
    return {
        "conta": conta,
        "arquivo_drive_id": drive_id,
        "md5": md5 if md5 is not None else f"md5-{drive_id}",
        "arquivo_nome": nome,
        "tipo": tipo,
        "meta_id": meta_id or f"vid-{drive_id}",
        "enviado_em": (agora - timedelta(hours=horas_atras)).astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
    }


def _modelo_padrao(campanha_id: str = "M1", nome: str = "Esp-Mundo-MUTRECA-09.12.2026-JOAO tstauto",
                   page_id: str = "990000000000025", video_modelo: str = "vid-modelo-01") -> ModeloCampanha:
    return ModeloCampanha(
        campanha_id=campanha_id,
        campanha_nome=nome,
        page_id=page_id,
        campanha={
            "objective": "OUTCOME_SALES",
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "special_ad_categories": [],
            "buying_type": "AUCTION",
        },
        conjunto={
            "targeting": {"geo_locations": {"countries": ["MX", "ES"]}, "age_min": 25},
            "promoted_object": {"pixel_id": "990000000000026", "custom_event_type": "PURCHASE"},
            "optimization_goal": "OFFSITE_CONVERSIONS",
            "billing_event": "IMPRESSIONS",
            "attribution_spec": [{"event_type": "CLICK_THROUGH", "window_days": 7}],
            "destination_type": "WEBSITE",
        },
        criativo={
            "object_story_spec": {
                "page_id": page_id,
                "instagram_user_id": "ig_123",
                "video_data": {
                    "video_id": video_modelo,
                    "image_hash": "hash_velho_proibido",
                    "image_url": "https://old.thumb/velha.jpg",
                    "call_to_action": {"type": "SEE_DETAILS", "value": {"link": "https://example.com/esp"}},
                    "message": "Texto modelo",
                },
            },
            "asset_feed_spec": {
                "bodies": [{"text": "Body 1"}, {"text": "Body 2"}],
                "videos": [{"video_id": video_modelo, "adlabels": [{"name": "vid_lbl"}]}],
                "images": [{"hash": "hash_velho_proibido", "adlabels": [{"name": "img_lbl"}]}],
                "adlabels": [{"name": "vid_lbl"}, {"name": "img_lbl"}, {"name": "txt_lbl"}],
            },
            "url_tags": "utm_source=fb",
            "degrees_of_freedom_spec": {"creative_features_spec": {}},
        },
        tracking_specs=[{"action.type": ["offsite_conversion"], "fb_pixel": ["990000000000026"]}],
        conversion_domain="example.com",
        video_id_modelo=video_modelo,
    )


class TriagemFalsa:
    def __init__(self, *, reprovados_substrings: Sequence[str] = (), pronta: bool = True):
        self.reprovados_substrings = tuple(reprovados_substrings)
        self.indice = object() if pronta else None
        self.pessoas = frozenset({"GUILHERME", "MORASKI", "ITALLO"})

    def verificar(self, nome: str, idioma: str | None = None):
        if self.indice is None:
            from upload_meta.triagem import TriagemIndisponivel
            raise TriagemIndisponivel("sem índice")
        for sub in self.reprovados_substrings:
            if sub.lower() in nome.lower():
                return {"motivo": f"reprovado:{sub}"}
        return None


class ClickUpFalso:
    def __init__(self, com_anuncio: Sequence[str] = ()):
        self.com_anuncio = set(com_anuncio)
        self.avisos: list[tuple[str, str, str]] = []

    def anuncios_por_arquivo(self, drive_ids: list[str]) -> list[dict[str, Any]]:
        return [{"arquivo_drive_id": d, "ad_id": f"ad-old-{d}"} for d in drive_ids if d in self.com_anuncio]

    def avisar_grupo(self, grupo_jid: str, texto: str, chave: str) -> str:
        if any(c == chave for _, _, c in self.avisos):
            return "ja-enviado"
        self.avisos.append((grupo_jid, texto, chave))
        return f"fila-{len(self.avisos)}"


class PainelFalso:
    """Falso completo em memória do `PainelSubida` (com PATCH condicional real)."""

    def __init__(self, *, ligada: bool = True, atualizado_por: str | None = None):
        self.config: dict[str, Any] = {
            "id": 1,
            "ligada": ligada,
            "podem_ligar": ["operator@example.com"],
            "atualizado_por": atualizado_por,
            "atualizado_em": "2026-12-10T18:00:00+00:00",
        }
        self.subidas: dict[str, dict[str, Any]] = {}
        self.itens: dict[int, dict[str, Any]] = {}
        self._seq_item = 0
        self.estados: list[dict[str, Any]] = []
        self.hook_antes_patch_subida: Any = None
        self.falhar_gravar_itens = False

    def ler_config(self) -> dict[str, Any]:
        return dict(self.config)

    def listar_subidas(self, *, dias=None, statuses=None, simulado=None) -> list[dict[str, Any]]:
        dias_set = {d.isoformat() for d in dias} if dias else None
        out = []
        for s in self.subidas.values():
            if dias_set is not None and str(s["dia"])[:10] not in dias_set:
                continue
            if statuses is not None and s["status"] not in statuses:
                continue
            if simulado is not None and bool(s.get("simulado")) != bool(simulado):
                continue
            out.append(copy.deepcopy(s))
        out.sort(key=lambda r: (str(r.get("inicio_em") or ""), int(r.get("prioridade") or 99), str(r["id"])))
        return out

    def obter_subida(self, subida_id: str) -> dict[str, Any] | None:
        s = self.subidas.get(str(subida_id))
        return copy.deepcopy(s) if s else None

    def criar_subida(self, dados: dict[str, Any]) -> dict[str, Any]:
        chave = (str(dados["dia"])[:10], str(dados["idioma"]), str(dados["conta"]), bool(dados.get("simulado")))
        for s in self.subidas.values():
            if (str(s["dia"])[:10], str(s["idioma"]), str(s["conta"]), bool(s.get("simulado"))) == chave:
                return copy.deepcopy(s)
        sid = str(uuid.uuid4())
        agora_iso = datetime.now(timezone.utc).isoformat()
        reg = {
            **copy.deepcopy(dados),
            "id": sid,
            "criado_em": dados.get("criado_em") or agora_iso,
            "atualizado_em": dados.get("atualizado_em") or agora_iso,
        }
        self.subidas[sid] = reg
        return copy.deepcopy(reg)

    def atualizar_subida_se_status(self, subida_id: str, status_esperado: str, campos: dict[str, Any]) -> bool:
        if self.hook_antes_patch_subida:
            self.hook_antes_patch_subida(subida_id, status_esperado, campos)
        s = self.subidas.get(str(subida_id))
        if s is None or s["status"] != status_esperado:
            return False
        s.update(copy.deepcopy(campos))
        s["atualizado_em"] = datetime.now(timezone.utc).isoformat()
        return True

    def listar_itens(self, subida_id: str) -> list[dict[str, Any]]:
        out = [copy.deepcopy(it) for it in self.itens.values() if str(it["subida_id"]) == str(subida_id)]
        out.sort(key=lambda it: (int(it["conjunto_ordem"]), int(it["id"])))
        return out

    def gravar_itens(self, itens: list[dict[str, Any]]) -> None:
        if self.falhar_gravar_itens:
            raise RuntimeError("painel: tstauto_subidas_itens respondeu 500")
        existentes = {(str(it["subida_id"]), str(it["arquivo_drive_id"])) for it in self.itens.values()}
        agora_iso = datetime.now(timezone.utc).isoformat()
        for it in itens:
            chave = (str(it["subida_id"]), str(it["arquivo_drive_id"]))
            if chave in existentes:
                continue
            self._seq_item += 1
            self.itens[self._seq_item] = {**copy.deepcopy(it), "id": self._seq_item, "atualizado_em": agora_iso}
            existentes.add(chave)

    def atualizar_item(self, item_id: Any, campos: dict[str, Any], *, progresso: bool = True) -> None:
        if int(item_id) in self.itens:
            self.itens[int(item_id)].update(copy.deepcopy(campos))
            if progresso:
                self.itens[int(item_id)]["atualizado_em"] = datetime.now(timezone.utc).isoformat()

    def atualizar_itens_do_conjunto(self, subida_id: str, conjunto_ordem: int, campos: dict[str, Any]) -> None:
        for it in self.itens.values():
            if str(it["subida_id"]) == str(subida_id) and int(it["conjunto_ordem"]) == int(conjunto_ordem):
                it.update(copy.deepcopy(campos))
                it["atualizado_em"] = datetime.now(timezone.utc).isoformat()

    def apagar_subida(self, subida_id: str, status_esperado: str) -> bool:
        s = self.subidas.get(str(subida_id))
        if s is None or s["status"] != status_esperado:
            return False
        del self.subidas[str(subida_id)]
        for iid in [i for i, it in self.itens.items() if str(it["subida_id"]) == str(subida_id)]:
            del self.itens[iid]
        return True

    def cortar_itens_sem_anuncio(self, subida_id: str) -> int:
        n = 0
        for it in self.itens.values():
            if str(it["subida_id"]) == str(subida_id) and not it.get("ad_id") and it.get("status") != "cortado":
                it["status"] = "cortado"
                it["tentando_em"] = None
                n += 1
        return n

    def arquivos_em_subidas_reais(self) -> set[str]:
        reais = {sid for sid, s in self.subidas.items() if not s.get("simulado")}
        return {
            str(it["arquivo_drive_id"])
            for it in self.itens.values()
            if str(it["subida_id"]) in reais and it.get("status") != "cortado"
        }

    def estado(self, agora: datetime, *, erro: str | None, cursor: str | None = None) -> None:
        self.estados.append({"agora": agora, "erro": erro, "cursor": cursor})


class MetaFalsaSubida:
    """Falso completo em memória de `MetaSubida`."""

    def __init__(self, *, relogio=None, max_chamadas_ciclo: int = 150, max_segundos_ciclo: float = 40.0):
        self._tempo = 0.0
        self._relogio = relogio or (lambda: self._tempo)
        self.max_chamadas_ciclo = max_chamadas_ciclo
        self.max_segundos_ciclo = max_segundos_ciclo
        self.pausada_ate: dict[str, float] = {}
        self.chamadas_no_ciclo = 0
        self.maior_uso_pct = 0.0
        self._inicio_ciclo = self._relogio()

        # Estado simulado da Meta
        self.contas_status: dict[str, dict[str, Any]] = {
            "act_101": {"account_status": 1, "timezone_name": "America/Sao_Paulo"},
            "act_102": {"account_status": 1, "timezone_name": "America/Los_Angeles"},
            "act_104": {"account_status": 1, "timezone_name": "America/Sao_Paulo"},
            "act_105": {"account_status": 1, "timezone_name": "America/Sao_Paulo"},
        }
        self.volumes: dict[str, tuple[int, int]] = {
            "990000000000025": (820, 1000),   # Esp: 130 livres com margem 50
            "990000000000019": (932, 5000),   # Ing/Fra: 4018 livres com margem 50
        }
        self.modelos: dict[tuple[str, str], ModeloCampanha | None] = {
            ("act_101", "ESP"): _modelo_padrao("M_ESP_01", "Esp-Mundo-MUTRECA-09.12.2026-JOAO tstauto", "990000000000025"),
            ("act_105", "ESP"): _modelo_padrao("M_ESP_05", "Esp-Mundo-MUTRECA-09.12.2026-JOAO tstauto", "990000000000025"),
            ("act_102", "ING"): _modelo_padrao("M_ING_02", "Ing-Mundo-BRAND-09.12.2026 tstauto", "990000000000019"),
            ("act_101", "FRA"): _modelo_padrao("M_FRA_01", "Fra-Mundo-09.12.2026 tstauto", "990000000000019"),
            ("act_104", "FRA"): _modelo_padrao("M_FRA_04", "Fra-Mundo-09.12.2026 tstauto", "990000000000019"),
        }
        self.modelos_por_id: dict[str, ModeloCampanha] = {}
        self.campanhas_tstauto_existentes: dict[str, list[dict[str, Any]]] = {}
        self.anuncios_existentes_por_camp: dict[str, list[dict[str, Any]]] = {}
        self.status_videos: dict[str, str] = {}   # default "ready"
        self.miniaturas: dict[str, str | None] = {}  # default "https://thumb/{vid}.jpg"

        self.campanhas: dict[str, dict[str, Any]] = {}
        self.conjuntos: dict[str, dict[str, Any]] = {}
        self.criativos: dict[str, dict[str, Any]] = {}
        self.anuncios: dict[str, dict[str, Any]] = {}
        self._seq = 0

        # Injeção de falhas para testes
        self.falhar_criar_anuncio_apos_criar: set[str] = set()   # cria na Meta e depois levanta 500
        self.limite_ao_criar_anuncio: list[str] = []             # levanta LimiteDaMeta uma vez
        self.erro_ao_criar_anuncio: dict[str, int] = {}          # levanta ErroDaMeta N vezes
        self.falhar_pausar_campanha: set[str] = set()
        self.falhar_deletar_campanha: set[str] = set()
        self.on_apos_criar_anuncio: Any = None
        self.on_antes_ativar_campanha: Any = None
        self.volume_incremento_ao_ativar: int = 0
        self.falhar_volume = False
        self.recusar_trava_zero = False
        self.erro_ao_criar_campanha = 0
        self.erro_ao_criar_conjunto = 0
        self.posts_campanha_falhos = 0
        self.posts_conjunto_falhos = 0
        self.escritas: list[tuple[str, dict[str, Any]]] = []
        self.ultimo_volume_bruto: Any = None
        self.pausa_antes_criar_anuncio: list[str] = []          # freio barra antes do POST do anúncio
        self.falhar_criar_campanha_apos_criar = False           # cria e depois "estoura o tempo"
        self.forcar_start_time: str | None = None               # start_time devolvido na leitura do conjunto
        self.erro_status_conta: dict[str, int] = {}             # ErroDaMeta transitório N vezes por act
        self.limite_no_status = False                           # estados_dos_videos levanta LimiteDaMeta
        self.leituras_advideos: list[tuple[str, list[str]]] = []  # (act, ids) lidos pela borda advideos
        self.leituras_no_video: list[str] = []                  # miniaturas lidas pelo nó do vídeo (limite do app)
        self.biblioteca: dict[str, set[str]] | None = None      # act -> vídeos da biblioteca (None = todos)
        self.erro_advideos_em: set[str] = set()                 # acts cujo advideos dá ErroDaMeta
        self.ids_conferidos: list[str] = []                     # ids pedidos a estados_dos_videos
        self.falhar_filtro_c_em: set[str] = set()               # acts cujo filtro (c) falha

    def iniciar_ciclo(self) -> None:
        self.chamadas_no_ciclo = 0
        self.maior_uso_pct = 0.0
        self._inicio_ciclo = self._relogio()

    def verificar_orcamento(self) -> None:
        if self.chamadas_no_ciclo >= self.max_chamadas_ciclo:
            raise OrcamentoCicloEsgotado("limite de chamadas")
        if (self._relogio() - self._inicio_ciclo) >= self.max_segundos_ciclo:
            raise OrcamentoCicloEsgotado("limite de tempo")

    def conta_pausada(self, conta: str) -> bool:
        ate = self.pausada_ate.get(conta)
        if ate is None:
            return False
        if self._relogio() >= ate:
            self.pausada_ate.pop(conta, None)
            return False
        return True

    def pausar_conta(self, conta: str, segundos: float = 600.0) -> None:
        self.pausada_ate[conta] = self._relogio() + segundos

    def _contar(self, checar: bool = True) -> None:
        if checar:
            self.verificar_orcamento()
        self.chamadas_no_ciclo += 1

    def status_conta(self, act: str, *, conta: str | None = None) -> dict[str, Any]:
        self._contar()
        if self.erro_status_conta.get(act, 0) > 0:
            self.erro_status_conta[act] -= 1
            raise ErroDaMeta("Meta: a Meta respondeu 503", codigo=2)
        return dict(self.contas_status.get(act, {"account_status": 1, "timezone_name": "America/Sao_Paulo"}))

    def volume_pagina(self, act: str, page_id: str, *, conta: str | None = None,
                      checar_orcamento: bool = True, freio_uso: bool = True) -> tuple[int, int] | None:
        self._contar(checar_orcamento)
        if self.falhar_volume:
            raise ErroDaMeta("Meta: ads_volume respondeu 500", codigo=2)
        self.ultimo_volume_bruto = {"data": [{"actor_id": page_id}]}
        return self.volumes.get(page_id)

    def campanhas_tstauto_recentes(self, act: str, tag: str, desde: datetime, *,
                                   conta: str | None = None) -> list[dict[str, Any]]:
        self._contar()
        if act in self.falhar_filtro_c_em:
            raise ErroDaMeta("Meta: a Meta respondeu 500", codigo=1)
        return list(self.campanhas_tstauto_existentes.get(act, []))

    def anuncios_das_campanhas(self, act: str, campaign_ids: list[str], *,
                               conta: str | None = None) -> list[dict[str, Any]]:
        self._contar()
        out: list[dict[str, Any]] = []
        for cid in campaign_ids:
            out += self.anuncios_existentes_por_camp.get(cid, [])
        return out

    def estados_dos_videos(self, ids: list[str]) -> dict[str, str]:
        self._contar()
        self.ids_conferidos.extend(ids)
        if self.limite_no_status:
            raise LimiteDaMeta("Meta: (#4) Application request limit reached", 4)
        return {vid: self.status_videos.get(vid, "ready") for vid in ids}

    def videos_da_conta(self, act: str, ids, *, conta: str | None = None) -> dict[str, tuple[str, str | None]]:
        """`/{act}/advideos` filtrado por id (limite da conta): status e miniatura preferida."""
        self._contar()
        self.ids_conferidos.extend(str(i) for i in ids)
        self.leituras_advideos.append((act, [str(i) for i in ids]))
        if self.limite_no_status:
            raise LimiteDaMeta("Meta: There have been too many calls to this ad-account", 80004)
        if act in self.erro_advideos_em:
            raise ErroDaMeta("Meta: erro qualquer na biblioteca", 100)
        if self.biblioteca is not None:
            ids = [v for v in ids if str(v) in self.biblioteca.get(act, set())]
        return {str(v): (self.status_videos.get(str(v), "ready"),
                         self.miniaturas[str(v)] if str(v) in self.miniaturas else f"https://thumb.meta/{v}.jpg")
                for v in ids}

    def miniatura_preferida(self, video_id: str, *, conta: str | None = None) -> str | None:
        self._contar()
        self.leituras_no_video.append(video_id)
        if video_id in self.miniaturas:
            return self.miniaturas[video_id]
        return f"https://thumb.meta/{video_id}.jpg"

    def buscar_modelo(self, act: str, idioma: str, tag: str, desde: datetime, *,
                      conta: str | None = None, modelo_campanha_id: str | None = None) -> ModeloCampanha | None:
        self._contar()
        if modelo_campanha_id:
            return self.modelos_por_id.get(modelo_campanha_id)
        return self.modelos.get((act, idioma.upper()))

    def buscar_campanha_por_nome(self, act: str, nome: str, *, conta: str | None = None,
                                 aceitar_fumaca: bool = False, freio_uso: bool = True,
                                 checar_orcamento: bool = True) -> dict[str, Any] | None:
        self._contar(checar_orcamento)
        for c in self.campanhas.values():
            if c["act"] == act and c["name"] == nome and c["status"] not in ("DELETED", "ARCHIVED"):
                if not aceitar_fumaca and "fumaca" in c["name"].lower():
                    continue
                return dict(c)
        return None

    def listar_conjuntos_campanha(self, campanha_id: str, *, conta: str | None = None,
                                  aceitar_fumaca: bool = False) -> dict[str, dict[str, Any]]:
        self._contar()
        return {
            s["name"]: dict(s)
            for s in self.conjuntos.values()
            if s["campaign_id"] == campanha_id and s["status"] not in ("DELETED", "ARCHIVED")
            and (aceitar_fumaca or "fumaca" not in s["name"].lower())
        }

    def listar_anuncios_campanha(self, campanha_id: str, *, conta: str | None = None,
                                 aceitar_fumaca: bool = False) -> dict[tuple[str, str], dict[str, Any]]:
        self._contar()
        sets_da_camp = {sid for sid, s in self.conjuntos.items() if s["campaign_id"] == campanha_id}
        return {
            (a["adset_id"], a["name"]): dict(a)
            for a in self.anuncios.values()
            if a["adset_id"] in sets_da_camp and a["status"] not in ("DELETED", "ARCHIVED")
            and (aceitar_fumaca or "fumaca" not in a["name"].lower())
        }

    def criar_campanha(self, act: str, *, nome: str, orcamento_centavos: int,
                       modelo: ModeloCampanha, conta: str | None = None) -> str:
        self._contar()
        if self.erro_ao_criar_campanha > 0:
            self.erro_ao_criar_campanha -= 1
            self.posts_campanha_falhos += 1
            raise ErroDaMeta("Meta: parâmetro inválido na campanha", codigo=100)
        self._seq += 1
        cid = f"camp_{self._seq}"
        self.campanhas[cid] = {
            "id": cid, "act": act, "name": nome, "daily_budget": int(orcamento_centavos),
            "status": "PAUSED", "effective_status": "PAUSED",
            "objective": modelo.campanha["objective"],
            "bid_strategy": modelo.campanha["bid_strategy"],
            "page_id": modelo.page_id,
        }
        if self.falhar_criar_campanha_apos_criar:
            self.falhar_criar_campanha_apos_criar = False
            raise ErroDaMeta("Meta: sem conexão (timeout de leitura)")
        return cid

    def criar_conjunto(self, act: str, *, campanha_id: str, nome: str, inicio_em: datetime,
                       modelo: ModeloCampanha, trava_centavos: int = TRAVA_CENTAVOS,
                       conta: str | None = None) -> str:
        self._contar()
        if self.erro_ao_criar_conjunto > 0:
            self.erro_ao_criar_conjunto -= 1
            self.posts_conjunto_falhos += 1
            raise ErroDaMeta("Meta: parâmetro inválido no conjunto", codigo=100)
        self._seq += 1
        sid = f"adset_{self._seq}"
        self.conjuntos[sid] = {
            "id": sid, "act": act, "campaign_id": campanha_id, "name": nome,
            "status": "PAUSED", "effective_status": "PAUSED",
            "start_time": self.forcar_start_time or inicio_em.astimezone(BRT).isoformat(),
            "daily_min_spend_target": int(trava_centavos),
            "targeting": copy.deepcopy(modelo.conjunto.get("targeting")),
        }
        return sid

    def criar_criativo(self, act: str, payload: dict[str, Any], *, conta: str | None = None) -> str:
        self._contar()
        self._seq += 1
        crid = f"cr_{self._seq}"
        self.criativos[crid] = {"id": crid, "act": act, **copy.deepcopy(payload)}
        return crid

    def criar_anuncio(self, act: str, *, adset_id: str, nome: str, creative_id: str,
                      status: str = "ACTIVE", tracking_specs=None, conversion_domain=None,
                      conta: str | None = None) -> str:
        self._contar()
        if nome in self.pausa_antes_criar_anuncio:
            self.pausa_antes_criar_anuncio.remove(nome)
            if conta:
                self.pausar_conta(conta)
            raise ContaPausadaPorLimite(f"{conta} pausada por limite de uso da Meta")
        if nome in self.limite_ao_criar_anuncio:
            self.limite_ao_criar_anuncio.remove(nome)
            if conta:
                self.pausar_conta(conta)
            raise LimiteDaMeta("Meta: (#4) Application request limit reached", codigo=4)
        if self.erro_ao_criar_anuncio.get(nome, 0) > 0:
            self.erro_ao_criar_anuncio[nome] -= 1
            raise ErroDaMeta("Meta: erro genérico na criação", codigo=100)

        self._seq += 1
        aid = f"ad_{self._seq}"
        self.anuncios[aid] = {
            "id": aid, "act": act, "adset_id": adset_id, "name": nome,
            "creative_id": creative_id, "creative": self.criativos.get(creative_id, {}),
            "status": status, "effective_status": status,
        }
        if nome in self.falhar_criar_anuncio_apos_criar:
            self.falhar_criar_anuncio_apos_criar.remove(nome)
            raise ErroDaMeta("Meta: a Meta respondeu 502 (criado mas sem resposta)", codigo=2)
        if self.on_apos_criar_anuncio:
            self.on_apos_criar_anuncio(aid, nome)
        return aid

    def zerar_trava(self, adset_id: str, *, conta: str | None = None, **opcoes) -> None:
        self.atualizar_objeto(adset_id, {"daily_min_spend_target": 0}, conta=conta, **opcoes)

    def atualizar_objeto(self, obj_id: str, dados: dict[str, Any], *, conta: str | None = None,
                         checar_orcamento: bool = True, freio_uso: bool = True) -> dict[str, Any]:
        self._contar(checar_orcamento)
        self.escritas.append((obj_id, dict(dados)))
        if obj_id in self.anuncios:
            self.anuncios[obj_id].update(dados)
            if "status" in dados:
                self.anuncios[obj_id]["effective_status"] = dados["status"]
            return {"success": True}
        if obj_id in self.campanhas:
            if dados.get("status") == "PAUSED" and obj_id in self.falhar_pausar_campanha:
                raise ErroDaMeta("Meta: falha ao pausar campanha", codigo=2)
            if dados.get("status") == "DELETED" and obj_id in self.falhar_deletar_campanha:
                raise ErroDaMeta("Meta: falha ao deletar campanha", codigo=2)
            if dados.get("status") == "ACTIVE" and self.on_antes_ativar_campanha:
                self.on_antes_ativar_campanha(obj_id)
            self.campanhas[obj_id].update(dados)
            if "status" in dados:
                self.campanhas[obj_id]["effective_status"] = dados["status"]
                if dados["status"] == "ACTIVE" and self.volume_incremento_ao_ativar:
                    pid = self.campanhas[obj_id].get("page_id")
                    if pid in self.volumes:
                        rod, lim = self.volumes[pid]
                        self.volumes[pid] = (rod + self.volume_incremento_ao_ativar, lim)
            return {"success": True}
        if obj_id in self.conjuntos:
            if "daily_min_spend_target" in dados and int(dados["daily_min_spend_target"]) == 0 and self.recusar_trava_zero:
                raise ErroDaMeta("Meta: daily_min_spend_target inválido", codigo=100)
            self.conjuntos[obj_id].update(dados)
            if "status" in dados:
                self.conjuntos[obj_id]["effective_status"] = dados["status"]
            return {"success": True}
        raise ErroDaMeta(f"objeto desconhecido: {obj_id}")

    def ler_objeto(self, obj_id: str, fields: str, *, conta: str | None = None,
                   checar_orcamento: bool = True, freio_uso: bool = True) -> dict[str, Any]:
        self._contar(checar_orcamento)
        for colecao in (self.campanhas, self.conjuntos, self.criativos, self.anuncios):
            if obj_id in colecao:
                return copy.deepcopy(colecao[obj_id])
        raise ErroDaMeta(f"objeto desconhecido: {obj_id}")


# ── 1. corpo.py: titulo_visivel e creator ─────────────────────────────────────────────────────────

def test_corpo_titulo_visivel_e_creator():
    assert titulo_visivel("ESP-TresMinutos-PréGancho02-Guilherme-Moraski-WILLIAMCOELHOXYZ169-25-11-2026.mp4") == "TRES-MINUTOS"
    assert titulo_visivel("BRAND-ESP-LEAD-EL-MECÁNICO-C1G4-JOAOXYZ064-1411.mp4") == "EL-MECANICO"
    assert titulo_visivel("FRA-BRAND-LA-ANIMACAO-C1G4-GUILHERME-EMILLYMANSURXYZ035-24-09-2026") == ""

    assert creator("ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064-1411.mp4") == "JOAO"
    assert creator("P-Ganchos-2-capacete-ING-2-Moraski-EmanuelMonteiroxyz004-20-10-2026.mp4") == "EMANUELMONTEIRO"
    assert creator("ESP-EL-MECANICO-C1G4-XYZ064-1411.mp4") == ""
    assert creator("ESP-EL-MECANICO-C1G4-SEMCREATOR-1411.mp4") == ""


# ── 2. Seleção pura ───────────────────────────────────────────────────────────────────────────────

def test_selecao_exclusoes_a_b_c_d_e_e_idioma_unico():
    enviados = [
        _enviado("D_OK", "ESP-EL-MECANICO-C1G1-JOAOXYZ001-1012.mp4"),
        _enviado("D_A", "ESP-HISTORIA-A-C1G1-JOAOXYZ001-1012.mp4"),          # excluído por (a)
        _enviado("D_B", "ESP-HISTORIA-B-C1G1-JOAOXYZ001-1012.mp4"),          # excluído por (b)
        _enviado("D_C_01", "ESP-HISTORIA-C-C1G1-JOAOXYZ001-1012.mp4", conta="USD 01", meta_id="vid-c-01", md5="md5-c"),
        _enviado("D_C_05", "ESP-HISTORIA-C-C1G1-JOAOXYZ001-1012.mp4", conta="USD 05", meta_id="vid-c-05", md5="md5-c"),
        _enviado("D_D", "ESP-HISTORIA-REPROVADA-C1G1-JOAOXYZ001-1012.mp4"),  # excluído por (d)
        _enviado("D_E", "ESP-HISTORIA-E-C1G1-JOAOXYZ001-1012.mp4", meta_id="vid-nao-ready"),  # excluído por (e)
        _enviado("D_2ID", "ESP-ING-DOIS-IDIOMAS-C1G1-JOAOXYZ001-1012.mp4"),  # dois idiomas
        _enviado("D_ING", "ING-OUTRO-IDIOMA-C1G1-JOAOXYZ001-1012.mp4"),      # outro idioma
        _enviado("D_ANTIGO", "ESP-MUITO-ANTIGO-C1G1-JOAOXYZ001-0112.mp4", horas_atras=24 * 10),  # > 7 dias
        _enviado("D_IMG", "ESP-SO-IMAGEM-C1G1-JOAOXYZ001-1012.jpg", tipo="imagem"),
    ]
    triagem = TriagemFalsa(reprovados_substrings=["REPROVADA"])
    # Filtro (c): vídeo da USD 05 usado em tstauto -> exclui tanto D_C_05 quanto D_C_01 (mesmo md5)!
    res = selecionar(
        enviados,
        idioma="ESP",
        agora=AGORA_1730_BRT,
        ja_em_subidas_reais={"D_A"},
        ja_com_anuncio_clickup={"D_B"},
        videos_em_tstauto={"vid-c-05"},
        verificar_triagem=triagem.verificar,
        videos_prontos={"vid-D_OK", "vid-D_A", "vid-D_B", "vid-c-01", "vid-c-05", "vid-D_D", "vid-D_2ID", "vid-D_ING", "vid-D_ANTIGO"},
    )
    assert len(res.conjuntos) == 1
    assert res.conjuntos[0].nome == "EL-MECANICO-JOAO #01"
    assert [a.arquivo_drive_id for a in res.conjuntos[0].arquivos] == ["D_OK"]


def test_selecao_dedup_md5_sem_titulo_creator_2h_split_fifo_teto_e_video_conta():
    enviados = [
        # Mesmo arquivo (mesmo md5) upado em USD 01 e USD 05 -> vira 1 só, preferindo vídeo da própria conta
        _enviado("D1_01", "ESP-PRIMEIRO-C1G1-ANAXYZ010.mp4", conta="USD 01", meta_id="v1_01", md5="md5-1", horas_atras=10),
        _enviado("D1_05", "ESP-PRIMEIRO-C1G1-ANAXYZ010.mp4", conta="USD 05", meta_id="v1_05", md5="md5-1", horas_atras=9.5),
        # Grupo com 7 vídeos (split > 5 -> 5 + 2)
        *[_enviado(f"D2_{i}", f"ESP-SEGUNDO-C1G{i}-PEDROXYZ020.mp4", conta="USD 01", meta_id=f"v2_{i}",
                   horas_atras=8 - i * 0.2) for i in range(1, 8)],
        # Grupo novo (< 2h no arquivo mais novo) -> fica fora inteiro
        _enviado("D3_1", "ESP-NOVO-C1G1-LUCASXYZ030.mp4", horas_atras=5.0),
        _enviado("D3_2", "ESP-NOVO-C1G2-LUCASXYZ030.mp4", horas_atras=1.0),
        # Sem creator e sem título -> ficam fora
        _enviado("D4", "ESP-SEM-CREATOR-C1G1.mp4", horas_atras=6.0),
        _enviado("D5", "ESP-BRAND-C1G1-JOAOXYZ001.mp4", horas_atras=6.0),
        # Terceiro grupo elegível (vai sobrar no pool por causa de max_conjuntos=3)
        _enviado("D6", "ESP-TERCEIRO-C1G1-MARIAXYZ040.mp4", horas_atras=3.0),
    ]
    res = selecionar(
        enviados,
        idioma="ESP",
        agora=AGORA_1730_BRT,
        max_conjuntos=3,
        max_anuncios=5,
        videos_prontos=None,
    )
    assert [c.nome for c in res.conjuntos] == [
        "PRIMEIRO-ANA #01",
        "SEGUNDO-PEDRO #02",
        "SEGUNDO-PEDRO #03",
    ]
    assert [len(c.arquivos) for c in res.conjuntos] == [1, 5, 2]
    assert res.aguardando_2h == 1
    assert res.sobra_pool == 1
    assert set(res.sem_titulo_ou_creator) == {"ESP-SEM-CREATOR-C1G1.mp4", "ESP-BRAND-C1G1-JOAOXYZ001.mp4"}

    # Preferência de vídeo por conta
    arq1 = res.conjuntos[0].arquivos[0]
    assert escolher_video_para_conta(arq1, "USD 01", ["USD 01", "USD 05"]) == "v1_01"
    assert escolher_video_para_conta(arq1, "USD 05", ["USD 01", "USD 05"]) == "v1_05"
    # Só existe em USD 01 -> espelho USD 05 usa o da USD 01
    arq2 = res.conjuntos[1].arquivos[0]
    assert escolher_video_para_conta(arq2, "USD 05", ["USD 01", "USD 05"]) == "v2_1"


# ── 3. Orçamento, teto global e reserva de página ─────────────────────────────────────────────────

def test_orcamento_20xn_teto_grade_e_teto_global_e_reserva_pagina():
    assert orcamento_campanha_centavos(0, 1000) == 0
    assert orcamento_campanha_centavos(5, 1000) == 10000
    assert orcamento_campanha_centavos(60, 1000) == 100000  # limitado ao teto da grade

    dia = date(2026, 12, 11)
    grade = ler_grade(None)

    def _conjs(n: int, ads_por_conj: int = 5):
        out = []
        for i in range(1, n + 1):
            arqs = tuple(
                escolher for escolher in [
                    type("A", (), {"arquivo_drive_id": f"f{i}_{j}"})() for j in range(ads_por_conj)
                ]
            )
            out.append(type("C", (), {"ordem": i, "nome": f"C #{i:02d}", "arquivos": arqs})())
        return out

    # Página compartilhada entre FRA (03:00, 990000000000019) e ING (10:00, 990000000000019)
    # Limite 100, rodando 10, margem 50 -> 40 livres!
    # Existe também 1 linha simulada (10 ads) e 1 pausada (10 ads) que NÃO devem contar!
    # Existe 1 linha agendada real (5 ads) na mesma página -> sobra 35 livres!
    # FRA pede 3 conj × 5 = 15 ads -> fica com 15 (sobra 20 livres)
    # ING pede 6 conj × 5 = 30 ads -> cortado para 4 conj × 5 = 20 ads (corta 2 conjuntos inteiros = 10 ads)!
    p_fra = PlanoConta(dia=dia, idioma="FRA", conta="USD 04", prioridade=2,
                       inicio_em=grade["FRA"].inicio_no_dia(dia), teto_usd=100,
                       page_id="PAG_ING_FRA", modelo=_modelo_padrao(page_id="PAG_ING_FRA"),
                       conjuntos=_conjs(3, 5))
    p_ing = PlanoConta(dia=dia, idioma="ING", conta="USD 02", prioridade=1,
                       inicio_em=grade["ING"].inicio_no_dia(dia), teto_usd=1000,
                       page_id="PAG_ING_FRA", modelo=_modelo_padrao(page_id="PAG_ING_FRA"),
                       conjuntos=_conjs(6, 5))

    linhas_existentes = [
        {"dia": "2026-12-11", "page_id": "PAG_ING_FRA", "status": "agendada", "simulado": False, "anuncios": 5, "orcamento_centavos": 2000},
        {"dia": "2026-12-11", "page_id": "PAG_ING_FRA", "status": "agendada", "simulado": True, "anuncios": 50, "orcamento_centavos": 90000},
        {"dia": "2026-12-11", "page_id": "PAG_ING_FRA", "status": "pausada", "simulado": False, "anuncios": 50, "orcamento_centavos": 90000},
        {"dia": "2026-12-11", "page_id": "PAG_ING_FRA", "status": "no_ar", "simulado": False, "anuncios": 50, "orcamento_centavos": 90000},
    ]

    aplicar_reserva_e_teto(
        [p_ing, p_fra],  # ordem propositalmente invertida para testar ordenação
        volume_por_pagina={"PAG_ING_FRA": (10, 100)},
        linhas_reservadas_existentes=linhas_existentes,
        margem_pagina=50,
        teto_dia_usd=3200,
    )
    assert p_fra.num_conjuntos == 3 and p_fra.cortados == 0
    assert p_ing.num_conjuntos == 4 and p_ing.cortados == 10

    # Agora testa teto global do dia: teto US$ 100 (10000 centavos) -> FRA (3 conj = 6000) fica, ING (4 conj = 8000) corta para 2 conj (4000)
    p_fra2 = PlanoConta(dia=dia, idioma="FRA", conta="USD 04", prioridade=2,
                        inicio_em=grade["FRA"].inicio_no_dia(dia), teto_usd=100,
                        page_id="PAG_LIVRE", modelo=_modelo_padrao(page_id="PAG_LIVRE"),
                        conjuntos=_conjs(3, 5))
    p_ing2 = PlanoConta(dia=dia, idioma="ING", conta="USD 02", prioridade=1,
                        inicio_em=grade["ING"].inicio_no_dia(dia), teto_usd=1000,
                        page_id="PAG_LIVRE", modelo=_modelo_padrao(page_id="PAG_LIVRE"),
                        conjuntos=_conjs(4, 5))
    aplicar_reserva_e_teto(
        [p_ing2, p_fra2],
        volume_por_pagina={"PAG_LIVRE": (0, 5000)},
        linhas_reservadas_existentes=[],
        margem_pagina=50,
        teto_dia_usd=100,
    )
    assert p_fra2.num_conjuntos == 3 and p_fra2.orcamento_centavos == 6000
    assert p_ing2.num_conjuntos == 2 and p_ing2.orcamento_centavos == 4000 and p_ing2.cortados == 10


def test_reserva_prioridade_contas_mesmo_idioma_espelho_sem_espaco():
    dia = date(2026, 12, 11)
    grade = ler_grade(None)
    conjs = [type("C", (), {"ordem": i, "nome": f"C #{i:02d}", "arquivos": (1, 2, 3, 4, 5)})() for i in range(1, 3)]
    # Livre = 100 - 40 - 50 = 10 ads -> USD 01 (prio 1) pega os 2 conjuntos (10 ads), USD 05 (prio 2) fica com 0 (sem_espaco)!
    p1 = PlanoConta(dia=dia, idioma="ESP", conta="USD 01", prioridade=1, inicio_em=grade["ESP"].inicio_no_dia(dia),
                    teto_usd=1000, page_id="PAG_ESP", modelo=_modelo_padrao(page_id="PAG_ESP"), conjuntos=list(conjs))
    p2 = PlanoConta(dia=dia, idioma="ESP", conta="USD 05", prioridade=2, inicio_em=grade["ESP"].inicio_no_dia(dia),
                    teto_usd=1000, page_id="PAG_ESP", modelo=_modelo_padrao(page_id="PAG_ESP"), conjuntos=list(conjs))
    aplicar_reserva_e_teto([p2, p1], volume_por_pagina={"PAG_ESP": (40, 100)}, linhas_reservadas_existentes=[], margem_pagina=50)
    assert p1.num_conjuntos == 2 and p1.cortados == 0
    assert p2.num_conjuntos == 0 and p2.cortados == 10


# ── 4. Conta inativa, sem modelo, modelo override e limpeza de criativo/targeting ────────────────

def test_conta_inativa_nao_impede_espelho_e_sem_modelo_e_override():
    meta = MetaFalsaSubida()
    meta.contas_status["act_101"] = {"account_status": 2, "disable_reason": 1, "timezone_name": "America/Sao_Paulo"}
    # USD 02 sem modelo -> vira erro; USD 04 com modelo override explícito
    meta.modelos[("act_102", "ING")] = None
    modelo_override = _modelo_padrao("MOD_OVERRIDE_FRA", "Fra-Especial-09.12.2026 tstauto", "990000000000019")
    meta.modelos_por_id["MOD_OVERRIDE_FRA"] = modelo_override
    meta.modelos[("act_104", "FRA")] = None  # só funciona via override!

    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [
        _enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 01"),
        _enviado("I1", "ING-THE-DRIVER-C1G1-JOAOXYZ001.mp4", conta="USD 02"),
        _enviado("F1", "FRA-LE-LAIT-C1G1-JOAOXYZ001.mp4", conta="USD 01"),
    ]
    grade = ler_grade({
        "ESP": {"hora": "09:00", "conjuntos": 50, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 01", "USD 05"]},
        "ING": {"hora": "10:00", "conjuntos": 50, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 02"]},
        "FRA": {"hora": "03:00", "conjuntos": 5, "anuncios": 5, "teto_usd": 100, "contas": ["USD 01", "USD 04"],
                "modelos": {"USD 04": "MOD_OVERRIDE_FRA"}},
    })

    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()

    por_chave = {(s["idioma"], s["conta"]): s for s in painel.listar_subidas(simulado=False)}
    assert por_chave[("ESP", "USD 01")]["status"] == "conta_inativa"
    assert por_chave[("ESP", "USD 05")]["status"] == "agendada"
    assert por_chave[("ING", "USD 02")]["status"] == "erro"
    assert por_chave[("FRA", "USD 01")]["status"] == "conta_inativa"
    assert por_chave[("FRA", "USD 04")]["status"] == "agendada"
    assert por_chave[("FRA", "USD 04")]["modelo_campanha_id"] == "MOD_OVERRIDE_FRA"


def test_montar_criativo_e_limpar_targeting():
    modelo = _modelo_padrao()
    payload = montar_criativo_subida(modelo.criativo, video_id="vid_novo_99",
                                     image_url="https://thumb/99.jpg", nome_anuncio="ESP-EL-MECANICO")
    vd = payload["object_story_spec"]["video_data"]
    assert vd["video_id"] == "vid_novo_99"
    assert vd["image_url"] == "https://thumb/99.jpg"
    assert "image_hash" not in vd
    assert payload["object_story_spec"]["page_id"] == "990000000000025"
    assert payload["object_story_spec"]["instagram_user_id"] == "ig_123"
    assert vd["call_to_action"] == {"type": "SEE_DETAILS", "value": {"link": "https://example.com/esp"}}
    # asset_feed_spec copiado SEM videos, images e adlabels de mídia
    afs = payload["asset_feed_spec"]
    assert "videos" not in afs
    assert "images" not in afs
    assert afs["bodies"] == [{"text": "Body 1"}, {"text": "Body 2"}]
    assert afs["adlabels"] == [{"name": "txt_lbl"}]
    assert payload["url_tags"] == "utm_source=fb"

    t = limpar_targeting({
        "geo_locations": {"countries": ["MX"]},
        "effective_audience_network_positions": ["classic"],
        "approximate_count_lower_bound": 1000,
        "custom_audiences": None,
    })
    assert t == {"geo_locations": {"countries": ["MX"]}}


# ── 5. POST sem retry (meta.py tentativas=1) e idempotência completa ──────────────────────────────

def test_meta_post_criacao_nao_faz_retry_com_tentativas_1():
    chamadas = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal chamadas
        chamadas += 1
        return httpx.Response(503, text="indisponivel")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    m = Meta(http, "tk", dormir=lambda _: None)
    with pytest.raises(ErroDaMeta):
        m._pedir("POST", "act_101/campaigns", data={"name": "X"}, tentativas=1)
    assert chamadas == 1  # nenhum retry!

    # GET padrão continua fazendo 4 tentativas
    chamadas = 0
    with pytest.raises(ErroDaMeta):
        m._pedir("GET", "act_101/campaigns")
    assert chamadas == 4


def test_idempotencia_5xx_apos_criar_queda_e_reinicio_com_tentando_em():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    # 1) 502 APÓS criar o anúncio na Meta!
    meta.falhar_criar_anuncio_apos_criar.add("ESP-EL-MECANICO-C1G1-JOAOXYZ001")
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()

    # Anúncio foi criado na Meta mas o banco ainda está pendente com tentando_em preenchido
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "montando"
    [item] = painel.listar_itens(sub["id"])
    assert item["status"] == "pendente" and item["ad_id"] is None and item["tentando_em"] is not None
    assert len(meta.anuncios) == 1

    # 2) Próximo ciclo (simulando reinício): procura pelo nome, ACHA o anúncio existente, NÃO duplica e ativa!
    auto.ciclo()
    [sub2] = painel.listar_subidas(simulado=False)
    assert sub2["status"] == "agendada"
    assert len(meta.campanhas) == 1
    assert len(meta.conjuntos) == 1
    assert len(meta.anuncios) == 1  # zero duplicação!

    # 3) Rodada extra não duplica nada
    auto.ciclo()
    assert len(meta.campanhas) == 1 and len(meta.anuncios) == 1


def test_idempotencia_campanha_ja_criada_sem_campanha_id_no_banco():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    # Pré-cria a campanha na Meta como se o serviço tivesse caído logo após o POST da campanha
    nome_esperado = gerar_nome_campanha("Esp-Mundo-MUTRECA-09.12.2026-JOAO tstauto",
                                        idioma="ESP", dia=date(2026, 12, 11), conta="USD 05", espelho=False)
    cid_existente = meta.criar_campanha("act_105", nome=nome_esperado, orcamento_centavos=2000, modelo=_modelo_padrao())
    # Também cria uma campanha DELETED e uma FUMACA com o mesmo prefixo para garantir que são ignoradas
    meta.campanhas["camp_del"] = {"id": "camp_del", "act": "act_105", "name": nome_esperado, "status": "DELETED", "effective_status": "DELETED"}
    meta.campanhas["camp_fum"] = {"id": "camp_fum", "act": "act_105", "name": nome_esperado + " FUMACA", "status": "PAUSED", "effective_status": "PAUSED"}

    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["campanha_id"] == cid_existente
    assert sub["status"] == "agendada"
    assert len([c for c in meta.campanhas.values() if c["status"] != "DELETED" and "FUMACA" not in c["name"]]) == 1


# ── 6. LimiteDaMeta, uso > 75% e orçamento por ciclo ──────────────────────────────────────────────

def test_limite_da_meta_nao_gasta_tentativa_e_pausa_conta_10_min():
    relogio_t = [100.0]
    meta = MetaFalsaSubida(relogio=lambda: relogio_t[0])
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})
    meta.limite_ao_criar_anuncio.append("ESP-EL-MECANICO-C1G1-JOAOXYZ001")

    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT, relogio=lambda: relogio_t[0])
    auto.ciclo()

    [sub] = painel.listar_subidas(simulado=False)
    [item] = painel.listar_itens(sub["id"])
    assert item["status"] == "pendente"
    assert item["tentativas"] == 0  # NÃO gastou tentativa!
    assert meta.conta_pausada("USD 05")

    # 5 min depois ainda pausada
    relogio_t[0] += 300.0
    assert meta.conta_pausada("USD 05")
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "montando"

    # 10 min depois retoma e conclui!
    relogio_t[0] += 310.0
    assert not meta.conta_pausada("USD 05")
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "agendada"


def test_uso_meta_acima_75_pausa_conta():
    relogio_t = [50.0]

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"x-app-usage": json.dumps({"call_count": 78})}, json={"id": "act_105"})

    http = httpx.Client(transport=httpx.MockTransport(handler))
    ms = MetaSubida(Meta(http, "tk", dormir=lambda _: None), relogio=lambda: relogio_t[0])
    with pytest.raises(ContaPausadaPorLimite):
        ms.status_conta("act_105", conta="USD 05")
    assert ms.conta_pausada("USD 05")
    assert ms.maior_uso_pct == 78.0


def test_orcamento_por_ciclo_retoma_no_proximo():
    # Limita a 12 chamadas por ciclo para forçar retomada em vários ciclos
    meta = MetaFalsaSubida(max_chamadas_ciclo=12)
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado(f"E{i}", f"ESP-HISTORIA{i}-C1G1-JOAOXYZ001.mp4", conta="USD 05") for i in range(1, 5)]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    # Ainda montando após 1 ciclo com orçamento apertado
    assert painel.listar_subidas(simulado=False)[0]["status"] == "montando"

    for _ in range(10):
        auto.ciclo()
        if painel.listar_subidas(simulado=False)[0]["status"] == "agendada":
            break
    assert painel.listar_subidas(simulado=False)[0]["status"] == "agendada"
    assert len(meta.anuncios) == 4


# ── 7. Ativação, prazo, pós início+1h, modo pausado e releitura ads_volume ───────────────────────

def test_prazo_30min_zera_trava_conjunto_vazio_e_ativa_prontos():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    # 2 conjuntos: conj 1 ok, conj 2 com miniatura vazia (fica pendente até o prazo!)
    enviados = [
        _enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05", horas_atras=8),
        _enviado("E2", "ESP-SEGUNDO-C1G1-MARIAXYZ002.mp4", conta="USD 05", horas_atras=6),
    ]
    meta.miniaturas["vid-E2"] = None  # miniatura indisponível
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: agora_ref[0])
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "montando"
    # Campanha ainda PAUSED antes do fim/prazo!
    assert meta.campanhas[sub["campanha_id"]]["status"] == "PAUSED"
    # E2 pendente sem gastar tentativa
    itens = painel.listar_itens(sub["id"])
    it_e2 = next(i for i in itens if i["arquivo_drive_id"] == "E2")
    assert it_e2["status"] == "pendente" and it_e2["tentativas"] == 0

    # Avança para 08:35 BRT de 11/12 (25 min antes de 09:00 = dentro do prazo início - 30 min)
    agora_ref[0] = datetime(2026, 12, 11, 11, 35, tzinfo=timezone.utc)
    auto.ciclo()

    [sub2] = painel.listar_subidas(simulado=False)
    assert sub2["status"] == "agendada"
    assert sub2["conjuntos"] == 1
    assert sub2["orcamento_centavos"] == 2000
    assert meta.campanhas[sub2["campanha_id"]]["status"] == "ACTIVE"
    assert meta.campanhas[sub2["campanha_id"]]["daily_budget"] == 2000

    # Conjunto 1 ACTIVE, conjunto 2 PAUSED com trava 0, item E2 cortado (volta ao pool)
    c1 = next(s for s in meta.conjuntos.values() if "#01" in s["name"])
    c2 = next(s for s in meta.conjuntos.values() if "#02" in s["name"])
    assert c1["status"] == "ACTIVE"
    assert c2["status"] == "PAUSED" and c2["daily_min_spend_target"] == 0
    it_e2_fim = next(i for i in painel.listar_itens(sub2["id"]) if i["arquivo_drive_id"] == "E2")
    assert it_e2_fim["status"] == "cortado"


def test_apos_inicio_mais_1h_nunca_ativa_vira_erro_e_devolve_sem_anuncio():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    meta.miniaturas["vid-E1"] = None
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: agora_ref[0])
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "montando"

    # Pula direto para 10:05 BRT de 11/12 (início 09:00 + 1h05)
    agora_ref[0] = datetime(2026, 12, 11, 13, 5, tzinfo=timezone.utc)
    auto.ciclo()

    [sub2] = painel.listar_subidas(simulado=False)
    assert sub2["status"] == "erro"
    assert meta.campanhas[sub2["campanha_id"]]["status"] == "PAUSED"
    assert painel.listar_itens(sub2["id"])[0]["status"] == "cortado"
    assert any("ativacao-erro" in chave for _, _, chave in clickup.avisos)


def test_modo_pausado_terminal_fora_reserva_e_nao_ativa():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="pausado", agora=lambda: agora_ref[0])
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "pausada"
    assert meta.campanhas[sub["campanha_id"]]["status"] == "PAUSED"
    assert len(meta.anuncios) == 1
    # Item criado NÃO volta ao pool!
    assert "E1" in painel.arquivos_em_subidas_reais()

    # Mesmo depois do horário de início, `pausada` é terminal (não vira `no_ar`)
    agora_ref[0] = datetime(2026, 12, 11, 13, 0, tzinfo=timezone.utc)
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "pausada"


def test_releitura_ads_volume_na_ativacao_corta_conjunto_do_fim():
    meta = MetaFalsaSubida()
    # No planejamento há bastante espaço: 1000 - 800 - 50 = 150 livres
    meta.volumes["990000000000025"] = (800, 1000)
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [
        _enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05", horas_atras=8),
        _enviado("E2", "ESP-SEGUNDO-C1G1-MARIAXYZ002.mp4", conta="USD 05", horas_atras=6),
    ]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    # Assim que os 2 anúncios são criados, simulamos outra campanha enchendo a página: sobra espaço só para 1 anúncio!
    def encher_pagina(aid, nome):
        if len(meta.anuncios) == 2:
            meta.volumes["990000000000025"] = (949, 1000)  # livre = 1000 - 949 - 50 = 1

    meta.on_apos_criar_anuncio = encher_pagina
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()

    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "agendada"
    assert sub["conjuntos"] == 1
    assert sub["anuncios"] == 1
    assert sub["cortados"] == 1
    assert sub["orcamento_centavos"] == 2000
    c2 = next(s for s in meta.conjuntos.values() if "#02" in s["name"])
    assert c2["status"] == "PAUSED" and c2["daily_min_spend_target"] == 0


# ── 8. Interruptor, cancelamento, corrida e retorno ao pool ───────────────────────────────────────

def test_interruptor_desligado_cancela_montando_mantem_agendada_e_avisa_mudanca():
    meta = MetaFalsaSubida()
    painel = PainelFalso(ligada=True)
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [
        _enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05", horas_atras=8),
        _enviado("E2", "ESP-SEGUNDO-C1G1-MARIAXYZ002.mp4", conta="USD 05", horas_atras=6),
        _enviado("F1", "FRA-LE-LAIT-C1G1-JOAOXYZ001.mp4", conta="USD 04", horas_atras=8),
    ]
    meta.miniaturas["vid-E2"] = None  # ESP fica em montando; FRA fica agendada!
    grade = ler_grade({
        "ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]},
        "FRA": {"hora": "03:00", "conjuntos": 5, "anuncios": 5, "teto_usd": 100, "contas": ["USD 04"]},
    })
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()

    subs = {s["idioma"]: s for s in painel.listar_subidas(simulado=False)}
    assert subs["FRA"]["status"] == "agendada"
    assert subs["ESP"]["status"] == "montando"

    # Desliga interruptor no banco
    painel.config["ligada"] = False
    painel.config["atualizado_por"] = "operator@example.com"
    painel.config["atualizado_em"] = "2026-12-10T21:00:00+00:00"
    auto.ciclo()

    subs2 = {s["idioma"]: s for s in painel.listar_subidas(simulado=False)}
    assert subs2["ESP"]["status"] == "cancelada"
    assert subs2["FRA"]["status"] == "agendada"  # agendada continua!
    # E1 já tinha ad_id -> NÃO volta ao pool; E2 não tinha ad_id -> vira cortado e VOLTA ao pool!
    itens_esp = {i["arquivo_drive_id"]: i for i in painel.listar_itens(subs2["ESP"]["id"])}
    assert itens_esp["E1"]["status"] == "criado"
    assert itens_esp["E2"]["status"] == "cortado"
    assert "E1" in painel.arquivos_em_subidas_reais()
    assert "E2" not in painel.arquivos_em_subidas_reais()
    assert any("DESLIGADA" in txt and "operator@example.com" in txt for _, txt, _ in clickup.avisos)


def test_cancelamento_corrida_patch_condicional_e_falha_avisada():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    # Simula corrida: exatamente quando a campanha é ativada, o usuário muda o banco para `cancelar`!
    def usuario_cancela_na_corrida(camp_id):
        for s in painel.subidas.values():
            if s.get("campanha_id") == camp_id:
                s["status"] = "cancelar"

    meta.on_antes_ativar_campanha = usuario_cancela_na_corrida
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()

    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "cancelar"  # PATCH condicional impediu sobrescrever para agendada!
    assert meta.campanhas[sub["campanha_id"]]["status"] == "PAUSED"  # pausou de volta imediatamente!

    # Agora testa falha ao pausar no processamento do cancelamento -> mantém cancelar e avisa no grupo!
    meta.on_antes_ativar_campanha = None
    meta.falhar_pausar_campanha.add(sub["campanha_id"])
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "cancelar"
    assert any("cancelar-erro" in chave for _, _, chave in clickup.avisos)

    # Remove a falha -> pausa, confere e fecha como cancelada
    meta.falhar_pausar_campanha.clear()
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "cancelada"


# ── 9. Filtro (c) tstauto2 pausada + asset_feed_spec.videos ──────────────────────────────────────

def test_filtro_c_campanha_tstauto2_pausada_e_asset_feed_spec_videos():
    ad_afs = {
        "id": "ad_999",
        "creative": {
            "asset_feed_spec": {"videos": [{"video_id": "vid-usado-afs"}]},
        },
    }
    assert extrair_videos_de_anuncio(ad_afs) == {"vid-usado-afs"}

    meta = MetaFalsaSubida()
    # Campanha tstauto2 PAUSED na USD 05 com anúncio usando vídeo em asset_feed_spec.videos
    meta.campanhas_tstauto_existentes["act_105"] = [
        {"id": "C_MANUAL_PAUSED", "name": "Esp-Mundo-JOAO tstauto2", "status": "PAUSED",
         "effective_status": "PAUSED", "created_time": "2026-12-09T12:00:00-0300"},
    ]
    meta.anuncios_existentes_por_camp["C_MANUAL_PAUSED"] = [ad_afs]

    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [
        _enviado("E_BLOQ", "ESP-JA-USADO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="vid-usado-afs"),
        _enviado("E_LIVRE", "ESP-NOVO-LIVRE-C1G1-MARIAXYZ002.mp4", conta="USD 01", meta_id="vid-livre"),
    ]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()

    [sub] = painel.listar_subidas(simulado=False)
    itens = painel.listar_itens(sub["id"])
    assert [i["arquivo_drive_id"] for i in itens] == ["E_LIVRE"]


# ── 10. Simulado e real no mesmo dia, triagem indisponível, horários e nome gerado ───────────────

def test_simulado_e_real_no_mesmo_dia_e_triagem_indisponivel():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    enviados = [_enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})

    # Triagem indisponível -> não seleciona e não grava erro
    triagem_off = TriagemFalsa(pronta=False)
    auto_off = AutomacaoSubida(meta, painel, enviados, triagem_off, clickup, CONTAS_TESTE,
                               grade=grade, modo="simular", agora=lambda: AGORA_1730_BRT)
    res_off = auto_off.ciclo()
    assert res_off["planejadas"] == 0 and not res_off["erros"]
    assert painel.listar_subidas() == []

    # Triagem pronta: roda simulado (nada criado na Meta!)
    triagem_ok = TriagemFalsa(pronta=True)
    auto_sim = AutomacaoSubida(meta, painel, enviados, triagem_ok, clickup, CONTAS_TESTE,
                               grade=grade, modo="simular", agora=lambda: AGORA_1730_BRT)
    auto_sim.ciclo()
    assert len(meta.campanhas) == 0
    assert len(painel.listar_subidas(simulado=True)) == 1

    # Agora roda real no mesmo dia -> coexiste sem conflito e cria na Meta!
    auto_real = AutomacaoSubida(meta, painel, enviados, triagem_ok, clickup, CONTAS_TESTE,
                                grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto_real.ciclo()
    assert len(painel.listar_subidas(simulado=True)) == 1
    assert len(painel.listar_subidas(simulado=False)) == 1
    assert len(meta.campanhas) == 1
    # Aviso consolidado do dia enviado e heartbeat gravado
    assert any(chave == "tstauto-subida-2026-12-11" for _, _, chave in clickup.avisos)
    assert painel.estados[-1]["erro"] is None


def test_horarios_janela_17h_catchup_e_nome_gera_idioma_certo():
    grade = ler_grade(None)
    dia = date(2026, 12, 11)
    ini_esp = grade["ESP"].inicio_no_dia(dia)  # 11/12 09:00 BRT
    ini_fra = grade["FRA"].inicio_no_dia(dia)  # 11/12 03:00 BRT

    # 10/12 16:59 BRT -> ainda não abriu
    assert not janela_de_planejamento_aberta(dia, ini_esp, datetime(2026, 12, 10, 19, 59, tzinfo=timezone.utc))
    # 10/12 17:00 BRT -> abriu
    assert janela_de_planejamento_aberta(dia, ini_esp, datetime(2026, 12, 10, 20, 0, tzinfo=timezone.utc))
    # 11/12 04:00 BRT -> catch-up vale para ESP (falta 5h > 3h), não vale para FRA (já passou)
    t_catchup = datetime(2026, 12, 11, 7, 0, tzinfo=timezone.utc)
    assert janela_de_planejamento_aberta(dia, ini_esp, t_catchup)
    assert not janela_de_planejamento_aberta(dia, ini_fra, t_catchup)
    # 11/12 06:05 BRT -> falta 2h55 (< 3h) para ESP -> não abre mais
    assert not janela_de_planejamento_aberta(dia, ini_esp, datetime(2026, 12, 11, 9, 5, tzinfo=timezone.utc))

    # Nome gerado sempre dá o idioma certo no `_idioma` da V1
    n1 = gerar_nome_campanha("Esp-Mundo-MUTRECA-09.12.2026-JOAO tstauto", idioma="ESP", dia=dia, conta="USD 05", espelho=True)
    assert n1 == "Esp-Mundo-MUTRECA-AUTO-11.12.2026 tstauto USD05"
    assert _idioma(n1, "", []) == "ESP"

    # Modelo com nome sem sigla de idioma -> cai no fallback {Esp|Ing|Fra}-AUTO-...
    n2 = gerar_nome_campanha("Campanha-Sem-Sigla-09.12.2026 tstauto", idioma="FRA", dia=dia, conta="USD 04", espelho=True)
    assert n2 == "Fra-AUTO-11.12.2026 tstauto USD04"
    assert _idioma(n2, "", []) == "FRA"

    # Ciclo de vida: agendada -> no_ar ao passar o início
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    g_esp = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})
    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=g_esp, modo="1", agora=lambda: agora_ref[0])
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "agendada"
    # Passa das 09:00 BRT de 11/12 -> no_ar
    agora_ref[0] = datetime(2026, 12, 11, 12, 1, tzinfo=timezone.utc)
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "no_ar"


# ── 11. Fase 0 (--fumaca) ─────────────────────────────────────────────────────────────────────────

def test_fase_0_fumaca_cria_mede_apaga_e_aborta_se_limpeza_falhar():
    meta = MetaFalsaSubida()
    meta.volume_incremento_ao_ativar = 1
    clickup = ClickUpFalso(com_anuncio=["D_JA_USADO_01"])
    enviados = [
        _enviado("D_POOL_05", "ESP-POOL-NOVO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_pool_05"),
        _enviado("D_JA_USADO_01", "ESP-JA-ANUNCIADO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v_usado_01"),
    ]
    rel = executar_fumaca(meta, enviados, clickup, CONTAS_TESTE, conta="USD 05", idioma="ESP",
                          agora=lambda: AGORA_1730_BRT)
    assert rel["limpeza_ok"] is True
    assert rel["video_id"] == "v_usado_01"  # preferiu vídeo de outra conta que já tem anúncio!
    assert rel["espelho_outra_conta"] is True
    assert rel["conferencia"]["trava_centavos"] == 2000
    assert rel["conferencia"]["video_ok"] is True
    assert rel["conferencia"]["sem_video_do_modelo"] is True
    assert rel["conferencia"]["sem_asset_feed_videos"] is True
    assert rel["ads_volume_antes"] == (820, 1000)
    assert rel["ads_volume_pausado"] == (820, 1000)
    assert rel["ads_volume_ativo_futuro"] == (821, 1000)
    assert "FUMACA" in meta.campanhas[rel["campanha_id"]]["name"]
    assert meta.campanhas[rel["campanha_id"]]["status"] == "DELETED"

    # Falha na limpeza -> avisa no grupo e levanta erro!
    meta2 = MetaFalsaSubida()
    meta2.falhar_deletar_campanha.add("camp_1")
    with pytest.raises(RuntimeError, match="NÃO consegui apagar"):
        executar_fumaca(meta2, enviados, clickup, CONTAS_TESTE, conta="USD 05", idioma="ESP",
                        agora=lambda: AGORA_1730_BRT)
    assert any("fumaca-limpeza" in chave for _, _, chave in clickup.avisos)


# ── 12. Integração V1: campanha agendada não sofre ação antes do início e entra nas regras depois ─

def test_v1_campanha_agendada_nao_sofre_acao_antes_do_inicio_e_entra_depois():
    # Conjunto criado às 17:30 BRT de 10/12 com start_time 09:00 BRT de 11/12
    adset_meta = {
        "created_time": "2026-12-10T17:30:00-0300",
        "start_time": "2026-12-11T09:00:00-0300",
    }
    inicio = inicio_do_conjunto(adset_meta)
    assert inicio == datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)

    c = Conjunto(
        adset_id="S_V2", nome="EL-MECANICO-JOAO #01", conta="USD 05",
        campanha_id="C_V2", campanha_nome="Esp-Mundo-MUTRECA-AUTO-11.12.2026 tstauto USD05",
        idioma="ESP", criado_em=inicio, status="ACTIVE", efetivo="ACTIVE",
        trava_centavos=2000, vendas=0, valor=0, gasto=0,
    )
    # Antes do início (10/12 22:00 BRT): idade negativa -> nenhuma regra dispara
    antes = datetime(2026, 12, 11, 1, 0, tzinfo=timezone.utc)
    assert c.idade_h(antes) < 0
    assert acao_do_conjunto(c, antes) is None

    # 10h depois do início: ainda < 24h -> nada
    assert acao_do_conjunto(c, inicio + timedelta(hours=10)) is None
    # 25h depois do início, sem venda -> V1 tira trava!
    assert acao_do_conjunto(c, inicio + timedelta(hours=25)) == "tirar_trava_24h"
    # 49h depois do início, sem venda -> V1 pausa!
    assert acao_do_conjunto(c, inicio + timedelta(hours=49)) == "pausar_48h"


# ── 13. montar() respeita modos e env ─────────────────────────────────────────────────────────────

def test_montar_respeita_modos_e_variaveis():
    cfg = type("Cfg", (), {
        "meta_token": "tk",
        "meta_versao": "v23.0",
        "contas": type("C", (), {"por_nome": CONTAS_TESTE})(),
    })()
    http = httpx.Client()
    try:
        assert montar(cfg, {"TSTAUTO_SUBIDA": "0"}, http, [], None, None) is None
        assert montar(cfg, {"TSTAUTO_SUBIDA": "simular"}, http, [], None, None) is None  # sem PAINEL_SUPABASE_*
        auto = montar(cfg, {
            "TSTAUTO_SUBIDA": "pausado",
            "TSTAUTO_SUBIDA_HORA": "18:30",
            "TSTAUTO_SUBIDA_TETO_DIA_USD": "2500",
            "TSTAUTO_SUBIDA_MARGEM_PAGINA": "80",
            "TSTAUTO_SUBIDA_JANELA_DIAS": "10",
            "PAINEL_SUPABASE_URL": "https://dash.exemplo.supabase.co",
            "PAINEL_SUPABASE_SERVICE_ROLE_KEY": "chave-secreta",
        }, http, [], None, None)
        assert auto is not None
        assert auto.modo == "pausado"
        assert (auto.hora_planejamento, auto.minuto_planejamento) == (18, 30)
        assert auto.teto_dia_usd == 2500.0
        assert auto.margem_pagina == 80
        assert auto.janela_dias == 10
    finally:
        http.close()


# ── 14. Testes extras: 3 tentativas, conjunto idempotente, Banco real, aviso 60min, HTTP real ────

def test_item_vira_erro_apos_3_tentativas_e_conjunto_nao_duplica_apos_queda():
    meta = MetaFalsaSubida()
    painel = PainelFalso()
    clickup = ClickUpFalso()
    triagem = TriagemFalsa()
    enviados = [_enviado("E1", "ESP-FALHA-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})
    meta.erro_ao_criar_anuncio["ESP-FALHA-C1G1-JOAOXYZ001"] = 3

    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, triagem, clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: agora_ref[0])
    # 1ª tentativa -> pendente (1)
    auto.ciclo()
    sub = painel.listar_subidas(simulado=False)[0]
    it = painel.listar_itens(sub["id"])[0]
    assert it["status"] == "pendente" and it["tentativas"] == 1
    # Simula perda do adset_id no banco (queda entre POST do conjunto e gravação)
    painel.atualizar_itens_do_conjunto(sub["id"], 1, {"adset_id": None, "tentando_em": AGORA_1730_BRT.isoformat()})
    # 2ª tentativa -> acha o conjunto existente pelo nome (não duplica!) e falha anúncio (tentativas=2)
    auto.ciclo()
    assert len(meta.conjuntos) == 1
    it = painel.listar_itens(sub["id"])[0]
    assert it["status"] == "pendente" and it["tentativas"] == 2 and it["adset_id"] is not None
    # Mesmo ciclo de relógio: tentando_em recente e anúncio não achado -> espera (não reposta)
    auto.ciclo()
    assert painel.listar_itens(sub["id"])[0]["tentativas"] == 2
    # 3ª tentativa (4 min depois) -> item vira erro, nenhum anúncio -> subida vira erro e devolve o item (cortado)
    agora_ref[0] = AGORA_1730_BRT + timedelta(minutes=4)
    auto.ciclo()
    sub_fim = painel.listar_subidas(simulado=False)[0]
    it_fim = painel.listar_itens(sub["id"])[0]
    assert sub_fim["status"] == "erro"
    assert it_fim["status"] == "cortado" and it_fim["tentativas"] == 3


def test_banco_sqlite_real_e_aviso_sem_progresso_60min():
    from upload_meta.banco import Banco

    banco = Banco(":memory:")
    try:
        banco.registrar_envio(
            conta="USD 05", arquivo_drive_id="SQL1", md5="md5-sql1",
            arquivo_nome="ESP-SQLITE-REAL-C1G1-JOAOXYZ001.mp4", tipo="video", meta_id="vid-sql1",
        )
        # Ajusta enviado_em para 5h atrás (passar da regra de 2h)
        banco._c.execute("UPDATE enviados SET enviado_em = ?", (
            (AGORA_1730_BRT - timedelta(hours=5)).strftime("%Y-%m-%d %H:%M:%S"),
        ))
        meta = MetaFalsaSubida()
        meta.miniaturas["vid-sql1"] = None  # força ficar em montando
        painel = PainelFalso()
        clickup = ClickUpFalso()
        triagem = TriagemFalsa()
        grade = ler_grade({"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}})
        agora_ref = [AGORA_1730_BRT]
        auto = AutomacaoSubida(meta, painel, banco, triagem, clickup, CONTAS_TESTE,
                               grade=grade, modo="1", agora=lambda: agora_ref[0])
        auto.ciclo()
        [sub] = painel.listar_subidas(simulado=False)
        assert sub["status"] == "montando"
        # Item com progresso recente (atualizado_em há 10 min): a subida parada há 65 min NÃO avisa
        velho = (AGORA_1730_BRT - timedelta(minutes=65)).isoformat()
        clickup.avisos.clear()   # o falso grava atualizado_em com o relógio real; só vale o que vem daqui
        painel.subidas[sub["id"]]["atualizado_em"] = velho
        for it in painel.itens.values():
            it["atualizado_em"] = (AGORA_1730_BRT - timedelta(minutes=10)).isoformat()
        auto.ciclo()
        assert not any("travada" in chave for _, _, chave in clickup.avisos)
        # Subida e itens parados há 65 min (esperar miniatura não conta como progresso) -> avisa
        painel.subidas[sub["id"]]["atualizado_em"] = velho
        for it in painel.itens.values():
            it["atualizado_em"] = velho
        auto.ciclo()
        assert any("travada" in chave for _, _, chave in clickup.avisos)
        assert all(it["atualizado_em"] == velho for it in painel.itens.values())
    finally:
        banco.fechar()


def test_http_real_meta_subida_e_painel_patch_condicional():
    from upload_meta.reprovados import Painel
    from upload_meta.tstauto_subida import PainelSubida

    reqs: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        reqs.append(req)
        url = str(req.url)
        if "graph.facebook.com" in url:
            if url.endswith("/thumbnails") or "/thumbnails?" in url:
                return httpx.Response(200, json={"data": [
                    {"uri": "https://thumb/1.jpg", "is_preferred": False},
                    {"uri": "https://thumb/pref.jpg", "is_preferred": True},
                ]})
            if "/ads_volume" in url:
                return httpx.Response(200, json={"data": [
                    {"actor_id": "990000000000025", "ads_running_or_in_review_count": 820,
                     "limit_on_ads_running_or_in_review": 1000},
                ]})
            if "/campaigns" in url and req.method == "POST":
                corpo = req.read().decode()
                assert "start_time" not in corpo
                assert "status=PAUSED" in corpo
                return httpx.Response(200, json={"id": "c_real_1"})
            if "/adsets" in url and req.method == "POST":
                corpo = req.read().decode()
                assert "start_time=" in corpo
                assert "daily_min_spend_target=2000" in corpo
                assert "status=PAUSED" in corpo
                return httpx.Response(200, json={"id": "s_real_1"})
        if "dash.exemplo.supabase.co" in url:
            if "tstauto_subidas" in url and req.method == "PATCH":
                assert req.url.params["status"] == "eq.montando"
                assert req.headers.get("prefer") == "return=representation"
                return httpx.Response(200, json=[{"id": "sub-1", "status": "agendada"}])
        return httpx.Response(404, text="nao mapeado")

    http = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        ms = MetaSubida(Meta(http, "tk", dormir=lambda _: None))
        assert ms.miniatura_preferida("v1") == "https://thumb/pref.jpg"
        assert ms.volume_pagina("act_105", "990000000000025") == (820, 1000)
        mod = _modelo_padrao()
        assert ms.criar_campanha("act_105", nome="Camp", orcamento_centavos=2000, modelo=mod) == "c_real_1"
        assert ms.criar_conjunto("act_105", campanha_id="c_real_1", nome="TIT-CR #01",
                                 inicio_em=datetime(2026, 12, 11, 9, 0, tzinfo=BRT), modelo=mod) == "s_real_1"

        ps = PainelSubida(Painel(http, "https://dash.exemplo.supabase.co", "chave", dormir=lambda _: None))
        assert ps.atualizar_subida_se_status("sub-1", "montando", {"status": "agendada"}) is True
    finally:
        http.close()


# ── 15. Revisão Red Team (achados 1–18) ───────────────────────────────────────────────────────────

# Resposta real de /{act}/ads_volume?show_breakdown_by_actor=true (igual em todas as contas)
ADS_VOLUME_REAL = {"data": [
    {"actor_id": "990000000000025", "actor_name": "Brand App AI",
     "ads_running_or_in_review_count": 820, "limit_on_ads_running_or_in_review": 1000},
    {"actor_id": "990000000000019", "actor_name": "Brand",
     "ads_running_or_in_review_count": 932, "limit_on_ads_running_or_in_review": 5000},
]}
USO_ALTO = {"x-app-usage": json.dumps({"call_count": 90})}
GRADE_ESP_05 = {"ESP": {"hora": "09:00", "conjuntos": 10, "anuncios": 5, "teto_usd": 1000, "contas": ["USD 05"]}}


def _partes(req: httpx.Request) -> list[str]:
    """Caminho da Graph sem a versão: '/v23.0/act_105/ads' -> ['act_105', 'ads']."""
    return [p for p in req.url.path.split("/") if p][1:]


def _form(req: httpx.Request) -> dict[str, str]:
    from urllib.parse import parse_qs
    return {k: v[0] for k, v in parse_qs(req.content.decode()).items()}


def _meta_http(handler) -> tuple[MetaSubida, httpx.Client]:
    http = httpx.Client(transport=httpx.MockTransport(handler))
    return MetaSubida(Meta(http, "tk", dormir=lambda _: None)), http


def test_achado1_post_com_uso_alto_devolve_id_e_so_pausa_a_conta():
    reqs: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        reqs.append(req)
        p = _partes(req)
        if req.method == "POST" and p == ["act_105", "campaigns"]:
            return httpx.Response(200, headers=USO_ALTO, json={"id": "c_criada"})
        if req.method == "POST" and p == ["act_105", "ads"]:
            return httpx.Response(200, headers=USO_ALTO, json={"id": "ad_criado"})
        return httpx.Response(200, headers=USO_ALTO, json={"account_status": 1})

    ms, http = _meta_http(handler)
    try:
        # POST aceito com uso de 90%: o id volta (nada de exceção depois da escrita) e a conta fica pausada
        assert ms.criar_campanha("act_105", nome="X", orcamento_centavos=2000,
                                 modelo=_modelo_padrao(), conta="USD 05") == "c_criada"
        assert ms.conta_pausada("USD 05")
        # Com a conta pausada, o freio barra ANTES de chamar: nenhuma requisição sai
        n = len(reqs)
        with pytest.raises(ContaPausadaPorLimite):
            ms.status_conta("act_105", conta="USD 05")
        with pytest.raises(ContaPausadaPorLimite):
            ms.criar_anuncio("act_105", adset_id="s1", nome="AD", creative_id="cr1", conta="USD 05")
        assert len(reqs) == n
        # Outra conta: o anúncio criado com uso alto também devolve o id
        assert ms.criar_anuncio("act_105", adset_id="s1", nome="AD", creative_id="cr1", conta="USD 01") == "ad_criado"
        # GET com uso alto continua levantando (freio antes da próxima escrita)
        with pytest.raises(ContaPausadaPorLimite):
            ms.status_conta("act_105", conta="USD 04")
    finally:
        http.close()


def test_achado1_freio_antes_do_anuncio_nao_zera_tentando_em_nem_duplica():
    relogio_t = [100.0]
    meta = MetaFalsaSubida(relogio=lambda: relogio_t[0])
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    meta.pausa_antes_criar_anuncio.append("ESP-EL-MECANICO-C1G1-JOAOXYZ001")
    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: agora_ref[0],
                           relogio=lambda: relogio_t[0])
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    [item] = painel.listar_itens(sub["id"])
    assert item["status"] == "pendente" and item["tentativas"] == 0
    assert item["tentando_em"] is not None      # a marca fica: a próxima rodada procura pelo nome
    # 11 min depois: procura pelo nome, não acha, reposta uma vez só
    relogio_t[0] += 660.0
    agora_ref[0] = AGORA_1730_BRT + timedelta(minutes=11)
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "agendada"
    assert len(meta.anuncios) == 1


def test_achado2_filtro_c_pede_so_subcampos_de_video_com_limit_100():
    reqs: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        reqs.append(req)
        return httpx.Response(200, json={"data": [
            {"id": "a1", "creative": {"object_story_spec": {"video_data": {"video_id": "v1"}}}},
            {"id": "a2", "creative": {"asset_feed_spec": {"videos": [{"video_id": "v2"}]}}},
        ]})

    ms, http = _meta_http(handler)
    try:
        ads = ms.anuncios_das_campanhas("act_105", ["c1", "c2"], conta="USD 05")
        assert set().union(*(extrair_videos_de_anuncio(a) for a in ads)) == {"v1", "v2"}
        [req] = reqs
        campos = req.url.params["fields"]
        assert "object_story_spec{video_data{video_id}" in campos
        assert "asset_feed_spec{videos{video_id}}" in campos
        assert "object_story_spec," not in campos and "url_tags" not in campos and "tracking_specs" not in campos
        assert req.url.params["limit"] == "100"
    finally:
        http.close()

    # 500 numa página sobe para quem chamou (sem engolir)
    ms2, http2 = _meta_http(lambda req: httpx.Response(500, json={"error": {"message": "x", "code": 1}}))
    try:
        with pytest.raises(ErroDaMeta):
            ms2.anuncios_das_campanhas("act_105", ["c1"], conta="USD 05")
    finally:
        http2.close()


def test_achado2_falha_de_leitura_do_filtro_c_aborta_planejamento_sem_gravar():
    meta = MetaFalsaSubida()
    meta.falhar_filtro_c_em.update({"act_104", "act_105"})   # todas as contas da grade falham
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    grade = ler_grade({**GRADE_ESP_05,
                       "FRA": {"hora": "03:00", "conjuntos": 5, "anuncios": 5, "teto_usd": 100, "contas": ["USD 04"]}})
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    res = auto.ciclo()
    assert painel.subidas == {} and painel.itens == {}
    assert "filtro (c)" in res["adiado"]
    assert len(meta.campanhas) == 0
    # Conta pausada por limite também conta como falha (fail-closed), não pula a conta
    meta.falhar_filtro_c_em.clear()
    meta.pausar_conta("USD 04")
    meta.pausar_conta("USD 05")
    auto._planejar_apos = 0.0   # pula a espera de 5 min depois do adiamento
    res2 = auto.ciclo()
    assert painel.subidas == {} and "pausada" in res2["adiado"]


def test_filtro_c_falha_numa_conta_adia_so_o_idioma_dela():
    """10/12/2026: a USD 02 a 164% de uso da Meta segurava ESP e FRA. A falha na USD 04 (FRA) não pode
    impedir a ESP da USD 05; a FRA fica para o próximo ciclo e nada dela é gravado."""
    meta = MetaFalsaSubida()
    meta.falhar_filtro_c_em.add("act_104")
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05"),
                _enviado("F1", "FRA-LE-MECANICIEN-C1G1-JOAOXYZ001.mp4", conta="USD 04")]
    grade = ler_grade({**GRADE_ESP_05,
                       "FRA": {"hora": "03:00", "conjuntos": 5, "anuncios": 5, "teto_usd": 100, "contas": ["USD 04"]}})
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    res = auto.ciclo()
    idiomas = {str(s["idioma"]) for s in painel.listar_subidas(simulado=False)}
    assert "ESP" in idiomas and "FRA" not in idiomas
    assert "FRA" in res["adiado"] and "USD 04" in res["adiado"]
    # Quando a USD 04 volta a ler, a FRA é planejada
    meta.falhar_filtro_c_em.clear()
    # Logo depois do adiamento espera ESPERA_PLANEJAMENTO_ADIADO_S (não relê a Meta a cada 30 s)
    res_espera = auto.ciclo()
    assert "FRA" not in {str(s["idioma"]) for s in painel.listar_subidas(simulado=False)}
    assert "espera" in res_espera["adiado"]
    auto._planejar_apos = 0.0
    res2 = auto.ciclo()
    assert "FRA" in {str(s["idioma"]) for s in painel.listar_subidas(simulado=False)}
    assert "adiado" not in res2   # o parcial do ciclo anterior não vaza


def test_achado3_cancelamento_ignora_freio_de_uso_e_orcamento():
    reqs: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        reqs.append(req)
        if req.method == "POST" and _partes(req) == ["camp_x"]:
            assert _form(req)["status"] == "PAUSED"
            return httpx.Response(200, headers=USO_ALTO, json={"success": True})
        if req.method == "GET" and _partes(req) == ["camp_x"]:
            return httpx.Response(200, headers=USO_ALTO, json={"id": "camp_x", "status": "PAUSED"})
        return httpx.Response(404, text="nao mapeado")

    ms, http = _meta_http(handler)
    try:
        ms.pausar_conta("USD 05")               # uso alto da V1 já pausou a conta
        ms.max_chamadas_ciclo = 0               # e o orçamento do ciclo acabou
        painel, clickup = PainelFalso(), ClickUpFalso()
        sub = painel.criar_subida({"dia": "2026-12-11", "idioma": "ESP", "conta": "USD 05", "prioridade": 1,
                                   "page_id": "990000000000025", "inicio_em": "2026-12-11T09:00:00-03:00",
                                   "campanha_id": "camp_x", "status": "cancelar", "simulado": False,
                                   "anuncios": 5, "orcamento_centavos": 2000})
        # 09:00 BRT de 10/12: nenhuma janela de planejamento aberta (só o cancelamento roda)
        auto = AutomacaoSubida(ms, painel, [], TriagemFalsa(), clickup, CONTAS_TESTE,
                               grade=ler_grade(GRADE_ESP_05), modo="1",
                               agora=lambda: datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
        auto.ciclo()
        assert painel.obter_subida(sub["id"])["status"] == "cancelada"
        assert [r.method for r in reqs] == ["POST", "GET"]
        assert not any("cancelar-erro" in c for _, _, c in clickup.avisos)
    finally:
        http.close()


def test_achado4_trava_zero_recusada_nao_impede_ativacao():
    meta = MetaFalsaSubida()
    meta.recusar_trava_zero = True
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [
        _enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05", horas_atras=8),
        _enviado("E2", "ESP-SEGUNDO-C1G1-MARIAXYZ002.mp4", conta="USD 05", horas_atras=6),
    ]
    meta.miniaturas["vid-E2"] = None
    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: agora_ref[0])
    auto.ciclo()
    agora_ref[0] = datetime(2026, 12, 11, 11, 35, tzinfo=timezone.utc)   # prazo início − 30 min
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "agendada"
    assert meta.campanhas[sub["campanha_id"]]["status"] == "ACTIVE"
    c2 = next(s for s in meta.conjuntos.values() if "#02" in s["name"])
    assert c2["status"] == "PAUSED" and c2["daily_min_spend_target"] == 2000   # trava ficou, mas pausado
    assert "trava 0 recusada" in sub["detalhe"]
    # PAUSED e trava 0 vão em chamadas separadas
    escritas_c2 = [d for oid, d in meta.escritas if oid == c2["id"]]
    assert {"status": "PAUSED"} in escritas_c2 and {"daily_min_spend_target": 0} in escritas_c2


def test_achado4_trava_zero_em_chamada_separada_tolerante_http():
    corpos: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        corpo = _form(req)
        corpos.append(corpo)
        if "daily_min_spend_target" in corpo:
            return httpx.Response(400, json={"error": {"message": "Invalid parameter", "code": 100}})
        return httpx.Response(200, json={"success": True})

    ms, http = _meta_http(handler)
    try:
        auto = AutomacaoSubida(ms, PainelFalso(), [], TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE,
                               grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
        nota = auto._pausar_conjunto_e_zerar_trava("s_1", "USD 05")
        assert nota and "trava 0 recusada" in nota
        assert corpos[0]["status"] == "PAUSED" and "daily_min_spend_target" not in corpos[0]
        assert corpos[1]["daily_min_spend_target"] == "0" and "status" not in corpos[1]
    finally:
        http.close()


def _tres_grupos_esp() -> list[dict[str, Any]]:
    return [
        _enviado("E1", "ESP-PRIMEIRO-C1G1-ANAXYZ010.mp4", conta="USD 05", horas_atras=8),
        _enviado("E2", "ESP-SEGUNDO-C1G1-PEDROXYZ020.mp4", conta="USD 05", horas_atras=7),
        _enviado("E3", "ESP-TERCEIRO-C1G1-MARIAXYZ040.mp4", conta="USD 05", horas_atras=6),
    ]


def test_achado5_teto_do_dia_conta_no_ar_de_ponta_a_ponta():
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    # FRA já no ar no mesmo dia, gastando US$ 3.150 de um teto de US$ 3.200 -> sobram US$ 50 = 2 conjuntos
    painel.criar_subida({"dia": "2026-12-11", "idioma": "FRA", "conta": "USD 04", "prioridade": 1,
                         "page_id": "990000000000019", "inicio_em": "2026-12-11T03:00:00-03:00",
                         "status": "no_ar", "simulado": False, "anuncios": 5, "orcamento_centavos": 315000})
    enviados = _tres_grupos_esp()
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", teto_dia_usd=3200,
                           agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    esp = next(s for s in painel.listar_subidas(simulado=False) if s["idioma"] == "ESP")
    assert esp["status"] == "agendada"
    assert esp["conjuntos"] == 2 and esp["orcamento_centavos"] == 4000 and esp["cortados"] == 1


def test_achado5_e_11_releitura_do_teto_na_ativacao_mantem_itens_criados():
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = _tres_grupos_esp()

    # Depois do planejamento (3 conjuntos = US$ 60), outra linha do mesmo dia vai ao ar com US$ 3.150
    def outra_linha_no_ar(aid, nome):
        if len(meta.anuncios) == 1:
            painel.criar_subida({"dia": "2026-12-11", "idioma": "FRA", "conta": "USD 04", "prioridade": 1,
                                 "page_id": "990000000000019", "inicio_em": "2026-12-11T03:00:00-03:00",
                                 "status": "no_ar", "simulado": False, "anuncios": 5,
                                 "orcamento_centavos": 315000})

    meta.on_apos_criar_anuncio = outra_linha_no_ar
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", teto_dia_usd=3200,
                           agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    esp = next(s for s in painel.listar_subidas(simulado=False) if s["idioma"] == "ESP")
    assert esp["status"] == "agendada"
    assert esp["conjuntos"] == 2 and esp["orcamento_centavos"] == 4000 and esp["cortados"] == 1
    assert "conjunto pausado" in esp["detalhe"]
    c3 = next(s for s in meta.conjuntos.values() if "#03" in s["name"])
    assert c3["status"] == "PAUSED"
    # Achado 11: o item do conjunto cortado já tem ad_id -> continua `criado` e NÃO volta ao pool
    it3 = next(i for i in painel.listar_itens(esp["id"]) if i["conjunto_ordem"] == 3)
    assert it3["status"] == "criado" and it3["ad_id"]
    assert it3["arquivo_drive_id"] in painel.arquivos_em_subidas_reais()


def test_achado6_formato_real_do_ads_volume_e_sem_fallback_errado():
    from upload_meta.tstauto_subida import _extrair_volume_pagina

    assert _extrair_volume_pagina(ADS_VOLUME_REAL, "990000000000025") == (820, 1000)
    assert _extrair_volume_pagina(ADS_VOLUME_REAL, "990000000000019") == (932, 5000)
    assert _extrair_volume_pagina(ADS_VOLUME_REAL, "999") is None          # página fora da resposta
    # Entrada sem actor_id ao lado de outras: pode ser o total da conta -> não usa
    misturado = {"data": [{"ads_running_or_in_review_count": 10, "limit_on_ads_running_or_in_review": 6000},
                          ADS_VOLUME_REAL["data"][0]]}
    assert _extrair_volume_pagina(misturado, "990000000000019") is None
    # Única entrada sem actor_id: aceita
    assert _extrair_volume_pagina({"data": [{"ads_running_or_in_review_count": 3,
                                             "limit_on_ads_running_or_in_review": 250}]}, "x") == (3, 250)

    ms, http = _meta_http(lambda req: httpx.Response(200, json=ADS_VOLUME_REAL))
    try:
        assert ms.volume_pagina("act_105", "990000000000019", conta="USD 05") == (932, 5000)
        assert ms.ultimo_volume_bruto == ADS_VOLUME_REAL
    finally:
        http.close()


def test_achado6_e_8_ads_volume_sem_pagina_adia_avisa_e_fecha_sem_espaco():
    meta = MetaFalsaSubida()
    meta.volumes.pop("990000000000025")      # a página do modelo ESP não vem no ads_volume
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    auto.ciclo()
    assert painel.subidas == {}                                  # 2 falhas: ainda adia
    assert any("tstauto-subida-volume-" in c for _, _, c in clickup.avisos)
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "sem_espaco" and "ads_volume" in sub["detalhe"]
    assert len(meta.campanhas) == 0


def test_achado8_erro_transitorio_no_planejamento_nao_vira_erro_antes_de_3():
    meta = MetaFalsaSubida()
    meta.erro_status_conta["act_105"] = 2              # 2 x 503 e depois responde
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    auto.ciclo()
    assert painel.subidas == {}
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "agendada"

    # Falha persistente -> erro só na 3ª
    meta2 = MetaFalsaSubida()
    meta2.erro_status_conta["act_105"] = 99
    painel2 = PainelFalso()
    auto2 = AutomacaoSubida(meta2, painel2, enviados, TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE,
                            grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto2.ciclo()
    auto2.ciclo()
    assert painel2.subidas == {}
    auto2.ciclo()
    [sub] = painel2.listar_subidas(simulado=False)
    assert sub["status"] == "erro" and "3 tentativa" in sub["detalhe"]

    # Perto do fechamento da janela (início − 3 h − 10 min), uma falha já fecha como erro
    meta3 = MetaFalsaSubida()
    meta3.erro_status_conta["act_105"] = 99
    painel3 = PainelFalso()
    perto = datetime(2026, 12, 11, 8, 50, tzinfo=timezone.utc)      # 05:50 BRT, janela fecha 06:00
    auto3 = AutomacaoSubida(meta3, painel3, enviados, TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE,
                            grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: perto)
    auto3.ciclo()
    assert painel3.listar_subidas(simulado=False)[0]["status"] == "erro"


def test_achado2_e_8_http_503_na_leitura_adia_sem_gravar():
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": {"message": "indisponível", "code": 2, "is_transient": True}})

    ms, http = _meta_http(handler)
    try:
        painel = PainelFalso()
        auto = AutomacaoSubida(ms, painel, [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")],
                               TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE,
                               grade=ler_grade({"ESP": {**GRADE_ESP_05["ESP"]}}), modo="1",
                               agora=lambda: AGORA_1730_BRT)
        # Sem campanhas tstauto lidas (o filtro (c) também dá 503) -> adia sem gravar nada
        res = auto.ciclo()
        assert painel.subidas == {} and "filtro (c)" in res["adiado"]
    finally:
        http.close()


def test_achado9_erro_persistente_na_campanha_vira_erro_depois_de_3_e_espera_3_min():
    meta = MetaFalsaSubida()
    meta.erro_ao_criar_campanha = 99
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: agora_ref[0])
    auto.ciclo()
    auto.ciclo()                                   # mesmo minuto: tentando_em recente -> não reposta
    assert meta.posts_campanha_falhos == 1
    for i in range(1, 5):
        agora_ref[0] = AGORA_1730_BRT + timedelta(minutes=4 * i)
        auto.ciclo()
    assert meta.posts_campanha_falhos == 3        # para em 3
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "erro" and "campanha não criada" in sub["detalhe"]
    assert painel.listar_itens(sub["id"])[0]["status"] == "cortado"
    assert any("erro-montagem" in c for _, _, c in clickup.avisos)


def test_achado9_e_12_erro_persistente_no_conjunto_devolve_itens_ao_pool():
    meta = MetaFalsaSubida()
    meta.erro_ao_criar_conjunto = 99
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: agora_ref[0])
    for i in range(6):
        agora_ref[0] = AGORA_1730_BRT + timedelta(minutes=4 * i)
        auto.ciclo()
    assert meta.posts_conjunto_falhos == 3
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "erro"
    [it] = painel.listar_itens(sub["id"])
    assert it["status"] == "cortado" and "E1" not in painel.arquivos_em_subidas_reais()
    assert meta.campanhas[sub["campanha_id"]]["status"] == "PAUSED"


def test_achado12_item_em_erro_sem_ad_id_vira_cortado_na_ativacao():
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [
        _enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05", horas_atras=8),
        _enviado("E2", "ESP-SEGUNDO-C1G1-MARIAXYZ002.mp4", conta="USD 05", horas_atras=6),
    ]
    meta.erro_ao_criar_anuncio["ESP-SEGUNDO-C1G1-MARIAXYZ002"] = 99
    agora_ref = [AGORA_1730_BRT]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: agora_ref[0])
    for i in range(4):
        agora_ref[0] = AGORA_1730_BRT + timedelta(minutes=4 * i)
        auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "agendada" and sub["anuncios"] == 1
    it2 = next(i for i in painel.listar_itens(sub["id"]) if i["arquivo_drive_id"] == "E2")
    assert it2["status"] == "cortado" and it2["tentativas"] == 3
    assert "E2" not in painel.arquivos_em_subidas_reais()


def test_achado13_simular_nunca_faz_post_na_meta_http():
    reqs: list[httpx.Request] = []
    modelo_ad = {
        "id": "ad_m", "name": "ESP-MODELO", "adset_id": "S_M1", "status": "ACTIVE", "effective_status": "ACTIVE",
        "creative": {"id": "cr_m", "object_story_spec": {
            "page_id": "990000000000025", "video_data": {"video_id": "vid-modelo", "image_hash": "h"}}},
    }

    def handler(req: httpx.Request) -> httpx.Response:
        reqs.append(req)
        p = _partes(req)
        if req.method != "GET":
            return httpx.Response(500, text="escrita proibida em simular")
        if p == []:
            ids = req.url.params["ids"].split(",")
            return httpx.Response(200, json={i: {"status": {"video_status": "ready"}} for i in ids})
        if p == ["act_105"]:
            return httpx.Response(200, json={"account_status": 1, "timezone_name": "America/Sao_Paulo"})
        if len(p) == 1 and req.url.params.get("fields") == "status":  # estado de 1 vídeo pelo GET direto
            return httpx.Response(200, json={"id": p[0], "status": {"video_status": "ready"}})
        if p == ["act_105", "campaigns"]:
            return httpx.Response(200, json={"data": [{
                "id": "M1", "name": "Esp-Mundo-MUTRECA-09.12.2026-JOAO tstauto", "status": "ACTIVE",
                "effective_status": "ACTIVE", "created_time": "2026-12-09T12:00:00-0300",
                "objective": "OUTCOME_SALES"}]})
        if p == ["act_105", "ads"]:
            return httpx.Response(200, json={"data": []})
        if p == ["M1", "ads"]:
            return httpx.Response(200, json={"data": [modelo_ad]})
        if p == ["S_M1"]:
            return httpx.Response(200, json={"id": "S_M1", "targeting": {"age_min": 25}})
        if p == ["act_105", "ads_volume"]:
            return httpx.Response(200, json=ADS_VOLUME_REAL)
        if p == ["act_105", "advideos"]:
            filtro = json.loads(req.url.params["filtering"])
            assert filtro[0]["field"] == "id" and filtro[0]["operator"] == "IN"
            return httpx.Response(200, json={"data": [
                {"id": v, "status": {"video_status": "ready"},
                 "thumbnails": {"data": [{"uri": f"https://thumb/{v}.jpg", "is_preferred": True}]}}
                for v in filtro[0]["value"]]})
        return httpx.Response(404, text="nao mapeado")

    ms, http = _meta_http(handler)
    try:
        painel = PainelFalso()
        # Linha simulada que alguém mandou cancelar: fecha sem tocar na Meta
        cancel = painel.criar_subida({"dia": "2026-12-10", "idioma": "ESP", "conta": "USD 05", "prioridade": 1,
                                      "inicio_em": "2026-12-10T09:00:00-03:00", "campanha_id": None,
                                      "status": "cancelar", "simulado": True})
        enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
        auto = AutomacaoSubida(ms, painel, enviados, TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE,
                               grade=ler_grade(GRADE_ESP_05), modo="simular", agora=lambda: AGORA_1730_BRT)
        res = auto.ciclo()
        assert not res["erros"] and "adiado" not in res
        sim = [s for s in painel.listar_subidas(simulado=True) if s["dia"] == "2026-12-11"]
        assert [s["status"] for s in sim] == ["agendada"]
        assert painel.obter_subida(cancel["id"])["status"] == "cancelada"
        assert reqs and all(r.method == "GET" for r in reqs)
        # Status do vídeo pela borda advideos da conta (limite da conta), nunca pelo nó do vídeo (limite do app)
        assert any(_partes(r) == ["act_105", "advideos"] for r in reqs)
        assert not any(_partes(r) == [] for r in reqs)
    finally:
        http.close()


def test_cancelar_linha_agendada_ja_active():
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-PRIMEIRO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    [sub] = painel.listar_subidas(simulado=False)
    assert sub["status"] == "agendada" and meta.campanhas[sub["campanha_id"]]["status"] == "ACTIVE"
    painel.subidas[sub["id"]]["status"] = "cancelar"          # tela: tstauto_cancelar_subida
    auto.ciclo()
    fim = painel.obter_subida(sub["id"])
    assert fim["status"] == "cancelada"
    assert meta.campanhas[sub["campanha_id"]]["status"] == "PAUSED"
    [it] = painel.listar_itens(sub["id"])
    assert it["status"] == "criado"                         # tinha ad_id: não volta ao pool


def test_achado14_inicio_invalido_aborta_sem_criar_campanha():
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    sub = painel.criar_subida({"dia": "2026-12-11", "idioma": "ESP", "conta": "USD 05", "prioridade": 1,
                               "page_id": "990000000000025", "inicio_em": "lixo", "campanha_nome": "X tstauto",
                               "modelo_campanha_id": "M_ESP_05", "status": "montando", "simulado": False})
    painel.gravar_itens([{"subida_id": sub["id"], "conjunto_ordem": 1, "conjunto_nome": "A-B #01",
                          "arquivo_drive_id": "E1", "arquivo_nome": "ESP-A-C1G1-BXYZ001.mp4",
                          "video_id": "v1", "status": "pendente", "tentativas": 0}])
    auto = AutomacaoSubida(meta, painel, [], TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1",
                           agora=lambda: datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    auto.ciclo()
    assert painel.obter_subida(sub["id"])["status"] == "erro"
    assert len(meta.campanhas) == 0 and len(meta.conjuntos) == 0
    assert painel.listar_itens(sub["id"])[0]["status"] == "cortado"


def test_achado15_falha_ao_gravar_itens_apaga_linha_e_sem_itens_nao_cria_campanha():
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    painel.falhar_gravar_itens = True
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert painel.subidas == {} and len(meta.campanhas) == 0
    painel.falhar_gravar_itens = False
    auto.ciclo()                                  # chave única livre: replaneja e sobe
    assert painel.listar_subidas(simulado=False)[0]["status"] == "agendada"

    # Linha `montando` sem nenhum item (ex.: gravada à mão) nunca cria campanha
    meta2, painel2 = MetaFalsaSubida(), PainelFalso()
    sub = painel2.criar_subida({"dia": "2026-12-11", "idioma": "ESP", "conta": "USD 05", "prioridade": 1,
                                "page_id": "990000000000025", "inicio_em": "2026-12-11T09:00:00-03:00",
                                "campanha_nome": "X tstauto", "status": "montando", "simulado": False})
    auto2 = AutomacaoSubida(meta2, painel2, [], TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE,
                            grade=ler_grade(GRADE_ESP_05), modo="1",
                            agora=lambda: datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc))
    auto2.ciclo()
    assert painel2.obter_subida(sub["id"])["status"] == "erro"
    assert len(meta2.campanhas) == 0


def test_achado10_config_malformada_desliga_e_teto_margem():
    cfg = type("Cfg", (), {"meta_token": "tk", "meta_versao": "v23.0",
                           "contas": type("C", (), {"por_nome": CONTAS_TESTE})()})()
    base = {"TSTAUTO_SUBIDA": "1", "PAINEL_SUPABASE_URL": "https://dash.exemplo.supabase.co",
            "PAINEL_SUPABASE_SERVICE_ROLE_KEY": "chave"}
    http = httpx.Client()
    try:
        assert montar(cfg, {**base, "TSTAUTO_GRADE": "{\"ESP\": {\"hora\": \"9h\""}, http, [], None, None) is None
        assert montar(cfg, {**base, "TSTAUTO_GRADE": "{\"ESP\": {\"contas\": []}}"}, http, [], None, None) is None
        assert montar(cfg, {**base, "TSTAUTO_SUBIDA_TETO_DIA_USD": "3,2k"}, http, [], None, None) is None
        assert montar(cfg, {**base, "TSTAUTO_SUBIDA_MARGEM_PAGINA": "cinquenta"}, http, [], None, None) is None
        auto = montar(cfg, {**base, "TSTAUTO_SUBIDA_TETO_DIA_USD": "0", "TSTAUTO_SUBIDA_MARGEM_PAGINA": "-5"},
                      http, [], None, None)
        assert auto is not None and auto.teto_dia_usd == 0.0 and auto.margem_pagina == 0
    finally:
        http.close()

    # Teto 0 = nada sobe (sem_espaco), sem tocar na Meta
    meta, painel = MetaFalsaSubida(), PainelFalso()
    auto = AutomacaoSubida(meta, painel, [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05")],
                           TriagemFalsa(), ClickUpFalso(), CONTAS_TESTE, grade=ler_grade(GRADE_ESP_05),
                           modo="1", teto_dia_usd=0, agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert painel.listar_subidas(simulado=False)[0]["status"] == "sem_espaco"
    assert len(meta.campanhas) == 0


def test_achado7_fumaca_ativa_anuncio_confere_trava_zero_e_falhas_dao_ok_false():
    from upload_meta.tstauto_subida import conferir_fumaca

    meta = MetaFalsaSubida()
    enviados = [_enviado("D1", "ESP-POOL-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v1")]
    rel = executar_fumaca(meta, enviados, ClickUpFalso(), CONTAS_TESTE, conta="USD 05", idioma="ESP",
                          agora=lambda: AGORA_1730_BRT)
    assert rel["ok"] is True and rel["falhas"] == []
    assert rel["conferencia"]["start_time_futuro"] is True
    assert rel["conferencia"]["trava_zero_ok"] is True
    assert rel["ads_volume_bruto_antes"] is not None
    # Estado 2 ativou também o anúncio
    assert (rel["ad_id"], {"status": "ACTIVE"}) in meta.escritas
    assert meta.campanhas[rel["campanha_id"]]["status"] == "DELETED"

    # Conferência falha -> ok False (o CLI sai com código 1)
    ruim = copy.deepcopy(rel)
    ruim["conferencia"]["trava_centavos"] = 0
    ruim["conferencia"]["video_ok"] = False
    assert set(conferir_fumaca(ruim)) == {"trava_centavos=0", "video_ok"}


def test_achado7_fumaca_aborta_se_start_time_nao_for_futuro_e_apaga():
    meta = MetaFalsaSubida()
    meta.forcar_start_time = "2026-12-10T18:00:00-0300"          # 30 min depois de agora: não é > agora + 1 h
    enviados = [_enviado("D1", "ESP-POOL-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v1")]
    with pytest.raises(RuntimeError, match="start_time"):
        executar_fumaca(meta, enviados, ClickUpFalso(), CONTAS_TESTE, conta="USD 05", idioma="ESP",
                        agora=lambda: AGORA_1730_BRT)
    [camp] = meta.campanhas.values()
    assert camp["status"] == "DELETED"
    assert not any(d.get("status") == "ACTIVE" for _, d in meta.escritas)   # nada foi ativado


def test_achado7_fumaca_timeout_ao_criar_campanha_busca_por_nome_e_apaga():
    meta = MetaFalsaSubida()
    meta.falhar_criar_campanha_apos_criar = True
    enviados = [_enviado("D1", "ESP-POOL-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v1")]
    with pytest.raises(ErroDaMeta, match="sem conexão"):
        executar_fumaca(meta, enviados, ClickUpFalso(), CONTAS_TESTE, conta="USD 05", idioma="ESP",
                        agora=lambda: AGORA_1730_BRT)
    [camp] = meta.campanhas.values()
    assert "FUMACA" in camp["name"] and camp["status"] == "DELETED"


def test_achado18_log_de_triagem_ausente_no_maximo_1x_por_hora(caplog):
    relogio_t = [0.0]
    auto = AutomacaoSubida(MetaFalsaSubida(), PainelFalso(), [_enviado("E1", "ESP-A-C1G1-BXYZ001.mp4")],
                           TriagemFalsa(pronta=False), ClickUpFalso(), CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="simular", agora=lambda: AGORA_1730_BRT,
                           relogio=lambda: relogio_t[0])
    with caplog.at_level("INFO", logger="upload_meta.tstauto_subida"):
        for _ in range(3):
            auto.ciclo()
        relogio_t[0] += 3601
        auto.ciclo()
    assert sum("aguardando índice da triagem" in r.getMessage() for r in caplog.records) == 2


def test_conjunto_copia_beneficiario_e_pagador_do_modelo():
    """Fase 0 (10/12/2026): sem dsa_beneficiary/dsa_payor a Meta recusa o conjunto (100/3858081)."""
    enviados: list[dict[str, str]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and _partes(req) == ["act_105", "adsets"]:
            enviados.append(_form(req))
            return httpx.Response(200, json={"id": "S_NOVO"})
        return httpx.Response(404, json={"error": {"message": "inesperado"}})

    meta_sub, _ = _meta_http(handler)
    modelo = ModeloCampanha(
        campanha_id="M1", campanha_nome="Esp-Mundo-MUTRECA tstauto", page_id="P1", campanha={},
        conjunto={"targeting": {"geo_locations": {"country_groups": ["worldwide"]}},
                  "optimization_goal": "OFFSITE_CONVERSIONS", "dsa_beneficiary": "BRAND", "dsa_payor": "BRAND",
                  "regional_regulated_categories": ["MALAYSIA_UNIVERSAL"],
                  "regional_regulation_identities": {"universal_beneficiary": "150", "universal_payer": "150"}},
        criativo={},
    )
    sid = meta_sub.criar_conjunto("act_105", campanha_id="C1", nome="X #01",
                                  inicio_em=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc), modelo=modelo)
    assert sid == "S_NOVO"
    f = enviados[0]
    assert f["dsa_beneficiary"] == "BRAND" and f["dsa_payor"] == "BRAND"
    assert json.loads(f["regional_regulated_categories"]) == ["MALAYSIA_UNIVERSAL"]
    assert json.loads(f["regional_regulation_identities"])["universal_payer"] == "150"
    assert f["status"] == "PAUSED" and f["daily_min_spend_target"] == "2000"


def test_zerar_trava_espera_e_repete_no_613():
    """Fase 0 (10/12/2026): #613 'concurrent request rate limit of 1 calls per 30 seconds' no mesmo conjunto."""
    chamadas: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        chamadas.append(_form(req).get("daily_min_spend_target", ""))
        if len(chamadas) == 1:
            return httpx.Response(400, json={"error": {"message": "Calls to this API have exceeded the concurrent "
                                                       "request rate limit of 1 calls per 30 seconds.",
                                                       "code": 613, "error_subcode": 4841018}})
        return httpx.Response(200, json={"success": True})

    esperas: list[float] = []
    http = httpx.Client(transport=httpx.MockTransport(handler))
    meta_sub = MetaSubida(Meta(http, "tk", dormir=esperas.append))
    meta_sub.zerar_trava("S1", conta="USD 05", checar_orcamento=False, freio_uso=False)
    assert chamadas[-1] == "0" and len(chamadas) >= 2
    assert 31 in esperas


def test_grade_padrao_sem_usd_01():
    """10/12/2026: USD 01 bloqueada; ESP só na USD 05, FRA só na USD 04 (a grade não lê mais a USD 01)."""
    grade = ler_grade(None)
    assert grade["ESP"].contas == ("USD 05",)
    assert grade["FRA"].contas == ("USD 04",)
    assert grade["ING"].contas == ("USD 02",)
    assert all("USD 01" not in g.contas for g in grade.values())


def test_status_dos_videos_so_dos_escolhidos_e_nao_ready_sai_sem_repor():
    """10/12/2026: conferir o status do pool inteiro (~3.800 vídeos) estourava o limite do app (#4). Só os
    vídeos dos conjuntos escolhidos na 1ª passada são conferidos; o que não está `ready` sai na 2ª passada."""
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [
        _enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_e1", horas_atras=30),
        _enviado("E2", "ESP-EL-MECANICO-C1G2-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_e2", horas_atras=30),
        _enviado("E3", "ESP-LA-TARIFA-C1G1-DIMASXYZ002.mp4", conta="USD 05", meta_id="v_e3", horas_atras=10),
        _enviado("I1", "ING-THE-NURSE-C1G1-LUIZXYZ003.mp4", conta="USD 02", meta_id="v_i1", horas_atras=10),
    ]
    meta.status_videos["v_e2"] = "processing"
    grade = ler_grade({"ESP": {**GRADE_ESP_05["ESP"], "conjuntos": 1}})
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert sorted(set(meta.ids_conferidos)) == ["v_e1", "v_e2"]   # nem a outra ESP nem a ING
    reais = painel.listar_subidas(simulado=False)
    assert [s["idioma"] for s in reais] == ["ESP"]
    assert {str(i["arquivo_drive_id"]) for i in painel.itens.values()} == {"E1"}


def test_filtro_e_repoe_quem_nao_esta_pronto():
    """Red Team (10/12/2026, M1): o vídeo escolhido que não está `ready` sai e o próximo grupo do FIFO entra."""
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [
        _enviado("A1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_a1", horas_atras=30),
        _enviado("B1", "ESP-LA-TARIFA-C1G1-DIMASXYZ002.mp4", conta="USD 05", meta_id="v_b1", horas_atras=10),
    ]
    meta.status_videos["v_a1"] = "processing"
    grade = ler_grade({"ESP": {**GRADE_ESP_05["ESP"], "conjuntos": 1}})
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=grade, modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert meta.ids_conferidos == ["v_a1", "v_b1"]
    assert {str(i["arquivo_drive_id"]) for i in painel.itens.values()} == {"B1"}


def test_filtro_e_limite_da_meta_adia_sem_gravar():
    meta = MetaFalsaSubida()
    meta.limite_no_status = True
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_e1")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    res = auto.ciclo()
    assert painel.subidas == {} and painel.itens == {} and len(meta.campanhas) == 0
    assert "limite da Meta" in res["adiado"]
    # Logo em seguida não tenta de novo (espera de 5 min), então não chama a Meta de novo
    n = len(meta.ids_conferidos)
    auto.ciclo()
    assert len(meta.ids_conferidos) == n


def test_miniatura_vem_do_planejamento_ou_da_conta_de_origem_nunca_do_no_do_video():
    """10/12/2026: o nó do vídeo (`/{id}/thumbnails`) entra no limite do app (#4); a miniatura vem do cache do
    planejamento (borda advideos da conta de origem do vídeo)."""
    meta = MetaFalsaSubida()
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v_usd01")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert ("act_101", ["v_usd01"]) in meta.leituras_advideos      # lido na biblioteca da USD 01
    assert meta.leituras_no_video == []
    itens = list(painel.itens.values())
    assert itens and all(i.get("ad_id") for i in itens)
    # Sem cache (ex.: reinício), a miniatura é relida na conta de origem; limite lá = item só espera
    auto._cache_miniatura.clear()
    meta.limite_no_status = True
    assert auto._miniatura("v_usd01", "USD 05") is None
    assert meta.leituras_no_video == []


def test_filtro_e_limite_na_conta_de_origem_adia_sem_gravar():
    meta = MetaFalsaSubida()
    meta.limite_no_status = True
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v_usd01")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    res = auto.ciclo()
    assert painel.subidas == {} and len(meta.campanhas) == 0
    assert "limite da Meta" in res["adiado"]


def test_filtro_e_video_ausente_na_primeira_origem_e_procurado_na_proxima():
    """Red Team (10/12/2026): `meta_id` em duas contas de `enviados`; a 1ª não tem o vídeo na biblioteca."""
    meta = MetaFalsaSubida()
    meta.biblioteca = {"act_101": set(), "act_105": {"v_dup"}}
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v_dup"),
                _enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_dup")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert [a for a, _ in meta.leituras_advideos][:2] == ["act_101", "act_105"]
    assert {str(i["arquivo_drive_id"]) for i in painel.itens.values()} == {"E1"}


def test_filtro_e_video_que_nao_volta_de_nenhuma_origem_nao_e_usado():
    meta = MetaFalsaSubida()
    meta.biblioteca = {"act_105": set()}
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_sumiu")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert painel.itens == {} and len(meta.campanhas) == 0
    assert [s["status"] for s in painel.listar_subidas(simulado=False)] == ["sem_criativos"]


def test_filtro_e_erro_numa_origem_nao_para_as_outras():
    meta = MetaFalsaSubida()
    meta.erro_advideos_em = {"act_101"}
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [
        _enviado("A1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v_a1", horas_atras=30),
        _enviado("B1", "ESP-LA-TARIFA-C1G1-DIMASXYZ002.mp4", conta="USD 05", meta_id="v_b1", horas_atras=10),
    ]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    res = auto.ciclo()
    assert "adiado" not in res
    assert {str(i["arquivo_drive_id"]) for i in painel.itens.values()} == {"B1"}


def test_videos_da_conta_http_uma_pagina_status_e_miniatura():
    reqs: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        reqs.append(req)
        assert _partes(req) == ["act_105", "advideos"]
        filtro = json.loads(req.url.params["filtering"])
        assert filtro == [{"field": "id", "operator": "IN", "value": ["v1", "v2", "v3"]}]
        return httpx.Response(200, json={"data": [
            {"id": "v1", "status": {"video_status": "ready"},
             "thumbnails": {"data": [{"uri": "u1a", "is_preferred": False}, {"uri": "u1b", "is_preferred": True}]}},
            {"id": "v2", "status": "processing", "thumbnails": {"data": [{"uri": "u2a"}]}},
        ], "paging": {"next": "https://graph.facebook.com/v23.0/proxima"}})

    ms, http = _meta_http(handler)
    try:
        lido = ms.videos_da_conta("act_105", ["v1", "v2", "v3", "v1"], conta="USD 05")
    finally:
        http.close()
    assert lido == {"v1": ("ready", "u1b"), "v2": ("processing", "u2a")}   # v3 omitido pela Meta
    assert len(reqs) == 1                                                   # não segue a paginação


def test_filtro_e_erro_na_primeira_origem_tenta_a_proxima():
    """Red Team (10/12/2026): erro determinístico na USD 01 não pode deixar não pronto um vídeo que também
    está na biblioteca da USD 05."""
    meta = MetaFalsaSubida()
    meta.erro_advideos_em = {"act_101"}
    painel, clickup = PainelFalso(), ClickUpFalso()
    enviados = [_enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 01", meta_id="v_dup"),
                _enviado("E1", "ESP-EL-MECANICO-C1G1-JOAOXYZ001.mp4", conta="USD 05", meta_id="v_dup")]
    auto = AutomacaoSubida(meta, painel, enviados, TriagemFalsa(), clickup, CONTAS_TESTE,
                           grade=ler_grade(GRADE_ESP_05), modo="1", agora=lambda: AGORA_1730_BRT)
    auto.ciclo()
    assert ("act_105", ["v_dup"]) in meta.leituras_advideos
    assert {str(i["arquivo_drive_id"]) for i in painel.itens.values()} == {"E1"}
