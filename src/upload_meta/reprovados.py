"""Funil da "Central de Reprovados" no Drive (pedido do Carlos, 23/11/2026).

A Central (pasta 1MOHPwi-PyhCGLtj1UQOIkH4gIlDae7fU) tem uma subpasta por estágio. Cada criativo reprovado
entra lá como UMA cópia, e essa cópia é que anda; nada é apagado nem baixado:

    1 Falta Editor colocar Disclaimer    falta_disc         subpastas pelo desempenho D30 (ver `faixa`)
    2 Entregaveis Editor que falta subir entregue           o editor põe aqui a versão "disc" (à mão)
    3 Ja foi subido no trafego           no_trafego         a mídia do "disc" já está num anúncio
    4 Reprovou com Disclaimer            reprovado_disc     fim da linha
    _Originais que já ganharam DISC      original_com_disc  a cópia do original, quando o "disc" chega

Uma rodada (a cada REPROVADOS_FUNIL_INTERVALO_S, padrão 15 min):

 1. Relê a Central inteira. O estágio de um arquivo é sempre a pasta onde ele está, inclusive quando
    alguém o move à mão.
 2. Anúncios DISAPPROVED abertos em meta_disapproved_ads (Supabase da dash), vistos pela 1ª vez depois
    de REPROVADOS_FUNIL_DESDE (só daqui pra frente) e ainda não tratados:
      - acha o arquivo de origem: mídia do anúncio na Meta -> criativos_arquivos_por_midia (clickup);
        sem registro do upload, busca no Drive pelo nome do anúncio;
      - "disc" em qualquer lugar do nome do anúncio ou do arquivo (sem diferenciar maiúscula; falso
        positivo é aceito): o "disc" que já está na Central vai para a 4; se não está, a origem é copiada
        para a 4;
      - sem "disc": se o criativo já está na Central (mesmo md5 ou mesmo nome normalizado, ver `chave`),
        nada muda; senão a origem é copiada para a 1, na subpasta do desempenho D30.
 3. Pasta 2: para cada "disc", a cópia do original que está na 1 (mesma chave) vai para _Originais; e o
    "disc" cuja mídia já aparece num anúncio (criativos_anuncios_por_arquivo) vai para a 3.
 4. Grava o retrato da Central (reprovados_funil), o que fez com cada anúncio (reprovados_funil_anuncios)
    e a saúde (ingest_state, feeder 'reprovados-funil').

REPROVADOS_FUNIL_SIMULAR=1 (o padrão): só registra no log o que faria; não mexe no Drive nem no banco.
Nunca derruba o serviço do upload: roda em thread própria e todo erro vira log.

    python -m upload_meta.reprovados            # uma rodada com a configuração do ambiente
    python -m upload_meta.reprovados --simular  # uma rodada em simulação, mesmo com a escrita ligada
"""

from __future__ import annotations

import json
import logging
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Callable
from zoneinfo import ZoneInfo

import httpx

from .anuncios import ids_do_criativo
from .drive import MIME_PASTA, ErroDoDrive
from .meta import ErroDaMeta
from .rede import com_tentativas
from .supabase import ErroDoSupabase

log = logging.getLogger(__name__)

BRT = ZoneInfo("America/Sao_Paulo")
FEEDER = "reprovados-funil"
LIMIAR_ROAS = 0.65
JANELA_DIAS = 30
MAX_TENTATIVAS = 96  # anúncio sem arquivo achado: tenta por ~24 h (a 15 min) e desiste
ATRASO_INICIAL_S = 60
SITUACOES_FINAIS = frozenset({"copiado", "movido", "ja_estava"})
TIMEOUT = httpx.Timeout(30.0)


# ── Pastas ────────────────────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Pastas:
    raiz: str
    falta: str
    roas_alto: str
    roas_baixo: str
    sem_vendas: str
    entregue: str
    trafego: str
    reprovado_disc: str
    originais: str

    def estagios(self) -> list[tuple[str, str, str | None]]:
        """(pasta_id, estágio, subpasta) de cada pasta da Central, as subpastas da 1 antes da própria 1."""
        return [(self.roas_alto, "falta_disc", "roas_alto"), (self.roas_baixo, "falta_disc", "roas_baixo"),
                (self.sem_vendas, "falta_disc", "sem_vendas"), (self.falta, "falta_disc", None),
                (self.entregue, "entregue", None), (self.trafego, "no_trafego", None),
                (self.reprovado_disc, "reprovado_disc", None), (self.originais, "original_com_disc", None)]

    def da_faixa(self, faixa_: str) -> str:
        return {"roas_alto": self.roas_alto, "roas_baixo": self.roas_baixo, "sem_vendas": self.sem_vendas}[faixa_]


# Lidas do Drive em 23/11/2026. REPROVADOS_FUNIL_PASTAS (JSON com as mesmas chaves) sobrepõe.
PASTAS_PADRAO = Pastas(
    raiz="1MOHPwi-PyhCGLtj1UQOIkH4gIlDae7fU",
    falta="1fKn9SLZNEFk0eRUPoqHFi6mcOm9YcKtH",
    roas_alto="1LEu1XFjNpNO5U6CCQby2cokWiIGdqusr",
    roas_baixo="1gvJl9YnR_6kFN6lLIPt5_X_Rzg_W4VeB",
    sem_vendas="1zvgFTzSw5bsGV_ZlLCTHrecl4JzQWnq8",
    entregue="1Gc47LHlXTwbhhla09wI_OZUtMdO2Kses",
    trafego="1N1QGCACCEC_KEVbv9kghPvufBqWADxyy",
    reprovado_disc="1941FywpSFtIXBpyBqKBzfv0UratvBjnM",
    originais="1SD5K9CdBS0ixv1q8Ats72t6H6pgnTVsG",
)


# ── Regras puras ──────────────────────────────────────────────────────────────────────────────────

def tem_disc(nome: str | None) -> bool:
    """"disc" em qualquer posição, sem diferenciar maiúscula (fail open: "disco" também conta)."""
    return "disc" in (nome or "").lower()


_EXTENSAO = re.compile(r"\.+(mp4|mov|m4v|webm|avi|mkv|jpe?g|png|gif|webp|bmp|tiff?)$")
_RUIDO = re.compile(r"\b(?:disc|top\d+|copia de|copy of)\b")


def chave(nome: str | None) -> str:
    """Nome para comparar criativos: sem acento, extensão, "disc", "TOPnnn", "cópia de" e sem separadores.
    'DISC TOP238-ESP-Peão-14-11-2026.mp4' e 'ESP-PEAO-14112026' dão a mesma chave."""
    s = unicodedata.normalize("NFKD", nome or "").encode("ascii", "ignore").decode().lower().strip()
    s = _EXTENSAO.sub("", s)
    s = re.sub(r"[^a-z0-9]+", " ", s)
    s = _RUIDO.sub(" ", s)
    return re.sub(r"[^a-z0-9]", "", s)


def faixa(vendas: float, valor: float, gasto: float) -> str:
    """Subpasta da 1: 'roas_alto' (1+ venda e ROAS >= 0,65), 'roas_baixo' (1+ venda) ou 'sem_vendas'.
    Venda sem gasto registrado conta como ROAS alto."""
    if (vendas or 0) < 1:
        return "sem_vendas"
    if not gasto or gasto <= 0:
        return "roas_alto"
    return "roas_alto" if (valor or 0) / gasto >= LIMIAR_ROAS else "roas_baixo"


def janela_d30(agora: datetime) -> tuple[date, date]:
    """De ontem-29 até ontem, no dia de Brasília (a mesma régua da dash)."""
    ontem = agora.astimezone(BRT).date() - timedelta(days=1)
    return ontem - timedelta(days=JANELA_DIAS - 1), ontem


@dataclass
class NaCentral:
    id: str
    nome: str
    md5: str | None
    pasta_id: str
    estagio: str
    subpasta: str | None

    @property
    def chave(self) -> str:
        return chave(self.nome)

    @property
    def disc(self) -> bool:
        return tem_disc(self.nome)


def indexar(drive, pastas: Pastas, profundidade: int = 2) -> list[NaCentral]:
    """Todos os arquivos da Central com o estágio da pasta de cima. Subpastas que não são de estágio
    (alguém organizou dentro da 2, da 3…) herdam o estágio, até `profundidade` níveis."""
    conhecidas = {p for p, _, _ in pastas.estagios()}
    saida: list[NaCentral] = []
    for pasta_id, estagio, subpasta in pastas.estagios():
        pendentes = [(pasta_id, 0)]
        while pendentes:
            pid, nivel = pendentes.pop(0)
            for f in drive.filhos(pid):
                if f.get("mimeType") == MIME_PASTA:
                    if f["id"] not in conhecidas and nivel + 1 <= profundidade:
                        pendentes.append((f["id"], nivel + 1))
                    continue
                saida.append(NaCentral(id=f["id"], nome=f.get("name") or f["id"], md5=f.get("md5Checksum"),
                                       pasta_id=pid, estagio=estagio, subpasta=subpasta))
    return saida


# ── Supabase da dash ──────────────────────────────────────────────────────────────────────────────

class Painel:
    """O Supabase da dash (your-dashboard-project): lê meta_disapproved_ads e grava as tabelas do funil.
    Tabelas da migration 20261123160000_reprovados_funil.sql do ads-dashboard."""

    PAGINA = 1000

    def __init__(self, http: httpx.Client, url: str, chave_: str, *, dormir: Callable[[float], None] = time.sleep):
        self._http = http
        self._url = url.rstrip("/")
        self._cab = {"apikey": chave_, "Authorization": f"Bearer {chave_}", "Content-Type": "application/json"}
        self._dormir = dormir

    def _pedir(self, metodo: str, caminho: str, *, params: dict | None = None, corpo=None,
               prefer: str | None = None):
        cab = dict(self._cab)
        if prefer:
            cab["Prefer"] = prefer
        try:
            r = com_tentativas(lambda: self._http.request(metodo, f"{self._url}/rest/v1/{caminho}", params=params,
                                                          json=corpo, headers=cab, timeout=TIMEOUT),
                               dormir=self._dormir)
        except httpx.TransportError as e:
            raise ErroDoSupabase(f"painel: sem conexão com o Supabase da dash: {e}") from e
        if r.status_code >= 400:
            raise ErroDoSupabase(f"painel: {caminho} respondeu {r.status_code}: {r.text[:300]}",
                                 ausente=r.status_code == 404 or "PGRST202" in r.text or "PGRST205" in r.text)
        return r.json() if r.content else None

    def _todas(self, tabela: str, params: dict) -> list[dict]:
        linhas: list[dict] = []
        while True:
            pagina = self._pedir("GET", tabela, params={**params, "limit": str(self.PAGINA),
                                                        "offset": str(len(linhas))}) or []
            linhas += pagina
            if len(pagina) < self.PAGINA:
                return linhas

    def reprovados_abertos(self, desde: datetime) -> list[dict]:
        return self._todas("meta_disapproved_ads", {
            "select": "ad_id,ad_name,account_name,first_seen_at", "effective_status": "eq.DISAPPROVED",
            "resolved_at": "is.null", "first_seen_at": f"gte.{desde.isoformat()}", "order": "ad_id"})

    def anuncios_tratados(self) -> dict[str, dict]:
        return {r["ad_id"]: r for r in self._todas("reprovados_funil_anuncios",
                                                   {"select": "ad_id,drive_id,situacao,tentativas", "order": "ad_id"})}

    def arquivos(self) -> dict[str, dict]:
        return {r["drive_id"]: r for r in self._todas("reprovados_funil", {"select": "*", "order": "drive_id"})}

    def desempenho(self, nomes: list[str], de: date, ate: date) -> dict[str, tuple[float, float, float]]:
        if not nomes:
            return {}
        linhas = self._pedir("POST", "rpc/reprovados_desempenho",
                             corpo={"p_nomes": sorted(set(nomes)), "p_from": de.isoformat(), "p_to": ate.isoformat()})
        return {r["ad_name"]: (float(r.get("vendas") or 0), float(r.get("valor") or 0), float(r.get("gasto") or 0))
                for r in linhas or []}

    def _upsert(self, tabela: str, linhas: list[dict], conflito: str) -> None:
        for i in range(0, len(linhas), 200):
            self._pedir("POST", tabela, params={"on_conflict": conflito}, corpo=linhas[i:i + 200],
                        prefer="resolution=merge-duplicates,return=minimal")

    def gravar_anuncios(self, linhas: list[dict]) -> None:
        self._upsert("reprovados_funil_anuncios", linhas, "ad_id")

    def gravar_arquivos(self, linhas: list[dict]) -> None:
        self._upsert("reprovados_funil", linhas, "drive_id")

    def estado(self, agora: datetime, *, erro: str | None, cursor: str | None = None) -> None:
        linha = {"feeder": FEEDER, "last_run_at": agora.isoformat(), "last_error": erro}
        if erro is None:
            linha["last_ok_at"] = agora.isoformat()
            linha["cursor"] = cursor
        self._upsert("ingest_state", [linha], "feeder")


# ── A rodada ──────────────────────────────────────────────────────────────────────────────────────

@dataclass
class Origem:
    id: str
    nome: str
    md5: str | None


@dataclass
class Resumo:
    reprovados_novos: int = 0
    copiados: int = 0
    movidos: int = 0
    ja_estavam: int = 0
    nao_encontrados: int = 0
    erros: int = 0
    acoes: list[str] = field(default_factory=list)

    def texto(self) -> str:
        return (f"{self.reprovados_novos} reprovado(s) novo(s), {self.copiados} cópia(s), {self.movidos} "
                f"movido(s), {self.ja_estavam} já na Central, {self.nao_encontrados} sem arquivo, {self.erros} erro(s)")


class Funil:
    def __init__(self, drive, meta, clickup, painel: Painel, pastas: Pastas, desde: datetime, *,
                 simular: bool = True, max_copias: int = 30, max_anuncios: int = 150,
                 agora: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.drive, self.meta, self.clickup, self.painel = drive, meta, clickup, painel
        self.pastas, self.desde = pastas, desde
        self.simular, self.max_copias, self.max_anuncios = simular, max_copias, max_anuncios
        self._agora = agora

    # --- escrita no Drive (ou só o log, na simulação) ---

    def _copiar(self, origem: Origem, destino: str, estagio: str, subpasta: str | None, res: Resumo) -> NaCentral:
        res.acoes.append(f"copiar '{origem.nome}' ({origem.id}) -> {estagio}{'/' + subpasta if subpasta else ''}")
        novo_id = f"simulado-{origem.id}" if self.simular else self.drive.copiar(origem.id, destino, origem.nome)
        res.copiados += 1
        return NaCentral(id=novo_id, nome=origem.nome, md5=origem.md5, pasta_id=destino, estagio=estagio,
                         subpasta=subpasta)

    def _mover(self, item: NaCentral, destino: str, estagio: str, res: Resumo) -> None:
        res.acoes.append(f"mover '{item.nome}' ({item.id}) {item.estagio} -> {estagio}")
        if not self.simular:
            self.drive.mover(item.id, item.pasta_id, destino)
        item.pasta_id, item.estagio, item.subpasta = destino, estagio, None
        res.movidos += 1

    # --- origem de um anúncio ---

    def _origens_pela_midia(self, ad_ids: list[str]) -> dict[str, list[str]]:
        """{ad_id: [ids do Drive]} pelo vínculo do upload_meta. Falha na Meta ou no clickup: {} (a busca
        por nome ainda pode achar)."""
        try:
            criativos = self.meta.criativos_dos_anuncios(ad_ids)
        except ErroDaMeta as e:
            log.warning("reprovados: não li os criativos na Meta (%s); sigo pela busca por nome", e)
            return {}
        midias_do_ad = {ad: [*v, *i] for ad, (v, i) in ((ad, ids_do_criativo(c)) for ad, c in criativos.items())}
        todas = sorted({m for ms in midias_do_ad.values() for m in ms})
        try:
            linhas = self.clickup.arquivos_por_midia(todas)
        except ErroDoSupabase as e:
            log.warning("reprovados: criativos_arquivos_por_midia falhou (%s); sigo pela busca por nome", e)
            return {}
        por_midia: dict[str, list[str]] = {}
        for linha in linhas:
            por_midia.setdefault(str(linha["meta_id"]), []).append(str(linha["arquivo_drive_id"]))
        return {ad: list(dict.fromkeys(d for m in ms for d in por_midia.get(m, []))) for ad, ms in midias_do_ad.items()}

    def _origem(self, ad: dict, ids_drive: list[str], central_ids: set[str]) -> Origem | None:
        for did in ids_drive:
            if did in central_ids:
                continue
            try:
                info = self.drive.info(did)
                return Origem(id=info.id, nome=info.nome, md5=info.md5)
            except ErroDoDrive as e:
                log.info("reprovados: arquivo %s do upload não está acessível (%s)", did, e)
        nome = (ad.get("ad_name") or "").strip()
        alvo = chave(nome)
        if not alvo:
            return None
        try:
            achados = self.drive.buscar_por_nome(nome)
        except ErroDoDrive as e:
            log.info("reprovados: busca por nome de '%s' falhou (%s)", nome, e)
            return None
        for f in achados:
            if f["id"] not in central_ids and chave(f.get("name")) == alvo:
                return Origem(id=f["id"], nome=f.get("name") or f["id"], md5=f.get("md5Checksum"))
        return None

    # --- passos ---

    def _tratar_reprovados(self, central: list[NaCentral], res: Resumo, extras: dict[str, dict],
                           agora: datetime) -> list[dict]:
        try:
            tratados = self.painel.anuncios_tratados()
        except ErroDoSupabase as e:
            if not (self.simular and e.ausente):
                raise
            log.info("reprovados: SIMULAÇÃO sem a tabela reprovados_funil_anuncios (migration não aplicada)")
            tratados = {}
        abertos = self.painel.reprovados_abertos(self.desde)
        pendentes = [a for a in abertos
                     if tratados.get(a["ad_id"], {}).get("situacao") not in SITUACOES_FINAIS
                     and int(tratados.get(a["ad_id"], {}).get("tentativas") or 0) < MAX_TENTATIVAS]
        # Pico de reprovações: no máximo `max_anuncios` por rodada, os nunca tentados e mais antigos antes
        # (cada anúncio sem registro do upload custa uma busca no Drive).
        pendentes.sort(key=lambda a: (int(tratados.get(a["ad_id"], {}).get("tentativas") or 0),
                                      a.get("first_seen_at") or "", a["ad_id"]))
        if len(pendentes) > self.max_anuncios:
            log.info("reprovados: %d anúncios pendentes; trato %d nesta rodada", len(pendentes), self.max_anuncios)
            pendentes = pendentes[:self.max_anuncios]
        res.reprovados_novos = len(pendentes)
        if not pendentes:
            return []
        pela_midia = self._origens_pela_midia([a["ad_id"] for a in pendentes])
        por_id = {c.id: c for c in central}
        registros: list[dict] = []

        # Cada anúncio cai num grupo: o arquivo da Central que a própria mídia dele aponta (o "disc" que foi
        # subido a partir da pasta 2), ou a origem fora da Central. Mesmo grupo = uma cópia só.
        grupos: dict[str, tuple[NaCentral | None, Origem | None, list[dict]]] = {}
        for ad in pendentes:
            ids_drive = pela_midia.get(ad["ad_id"], [])
            direto = next((por_id[d] for d in ids_drive if d in por_id), None)
            origem = None if direto else self._origem(ad, ids_drive, set(por_id))
            k = f"central:{direto.id}" if direto else origem.id if origem else f"sem-origem:{ad['ad_id']}"
            grupos.setdefault(k, (direto, origem, []))[2].append(ad)

        def eh_disc(direto: NaCentral | None, origem: Origem | None, ads: list[dict]) -> bool:
            nome = direto.nome if direto else origem.nome if origem else None
            return tem_disc(nome) or any(tem_disc(a.get("ad_name")) for a in ads)

        # Desempenho D30 só de quem pode precisar de cópia na 1 (sem "disc").
        de, ate = janela_d30(agora)
        nomes = [ad.get("ad_name") or "" for direto, origem, ads in grupos.values() for ad in ads
                 if origem and not eh_disc(direto, origem, ads)]
        try:
            desempenho = self.painel.desempenho([n for n in nomes if n], de, ate)
        except ErroDoSupabase as e:
            log.warning("reprovados: desempenho D30 indisponível (%s); tudo vai para 'sem vendas'", e)
            desempenho = {}

        def registrar(ads: list[dict], situacao: str, drive_id: str | None, detalhe: str | None = None) -> None:
            for ad in ads:
                anterior = tratados.get(ad["ad_id"], {})
                registros.append({"ad_id": ad["ad_id"], "drive_id": drive_id, "situacao": situacao,
                                  "detalhe": detalhe, "processado_em": agora.isoformat(),
                                  "tentativas": int(anterior.get("tentativas") or 0) + 1})

        for direto, origem, ads in grupos.values():
            disc = eh_disc(direto, origem, ads)
            chaves = {chave(a.get("ad_name")) for a in ads} | ({chave(origem.nome)} if origem else set())
            chaves.discard("")
            md5 = origem.md5 if origem else None

            def casa(c: NaCentral) -> bool:
                return bool((md5 and c.md5 == md5) or c.chave in chaves)

            try:
                if disc:
                    na_central = direto or next((c for c in central if c.disc and casa(c)), None)
                    if na_central and na_central.estagio == "reprovado_disc":
                        res.ja_estavam += len(ads)
                        registrar(ads, "ja_estava", na_central.id)
                    elif na_central:
                        self._mover(na_central, self.pastas.reprovado_disc, "reprovado_disc", res)
                        extras.setdefault(na_central.id, {})["por"] = "automacao"
                        registrar(ads, "movido", na_central.id)
                    elif origem and res.copiados < self.max_copias:
                        novo = self._copiar(origem, self.pastas.reprovado_disc, "reprovado_disc", None, res)
                        central.append(novo)
                        extras[novo.id] = {"por": "automacao", "origem": origem.id}
                        registrar(ads, "copiado", novo.id)
                    elif origem:
                        continue  # teto de cópias da rodada: fica para a próxima, sem registro
                    else:
                        res.nao_encontrados += len(ads)
                        registrar(ads, "nao_encontrado", None, "arquivo de origem não achado no Drive")
                else:
                    na_central = direto or next((c for c in central if casa(c)), None)
                    if na_central:
                        res.ja_estavam += len(ads)
                        registrar(ads, "ja_estava", na_central.id)
                    elif origem and res.copiados < self.max_copias:
                        soma = [desempenho.get(a.get("ad_name") or "", (0.0, 0.0, 0.0)) for a in ads]
                        vendas, valor, gasto = (sum(x[i] for x in soma) for i in range(3))
                        sub = faixa(vendas, valor, gasto)
                        novo = self._copiar(origem, self.pastas.da_faixa(sub), "falta_disc", sub, res)
                        central.append(novo)
                        extras[novo.id] = {"por": "automacao", "origem": origem.id, "vendas_d30": vendas,
                                           "valor_d30": valor, "gasto_d30": gasto}
                        registrar(ads, "copiado", novo.id)
                    elif origem:
                        continue
                    else:
                        res.nao_encontrados += len(ads)
                        registrar(ads, "nao_encontrado", None, "arquivo de origem não achado no Drive")
            except ErroDoDrive as e:
                res.erros += len(ads)
                log.warning("reprovados: %s: %s", ", ".join(a["ad_id"] for a in ads), e)
                registrar(ads, "erro", None, str(e)[:500])
        return registros

    def _andar_entregues(self, central: list[NaCentral], res: Resumo, extras: dict[str, dict]) -> None:
        entregues = [c for c in central if c.estagio == "entregue"]
        if not entregues:
            return
        # O "disc" chegou: a cópia do original sai da 1.
        for e in entregues:
            for o in [c for c in central if c.estagio == "falta_disc" and not c.disc and c.chave == e.chave]:
                try:
                    self._mover(o, self.pastas.originais, "original_com_disc", res)
                    extras.setdefault(o.id, {})["por"] = "automacao"
                except ErroDoDrive as err:
                    res.erros += 1
                    log.warning("reprovados: não movi '%s' para _Originais: %s", o.nome, err)
        # A mídia do "disc" já está num anúncio: subiu no tráfego.
        try:
            com_anuncio = {str(r["arquivo_drive_id"]) for r in self.clickup.anuncios_por_arquivo([e.id for e in entregues])}
        except ErroDoSupabase as err:
            log.warning("reprovados: criativos_anuncios_por_arquivo falhou (%s); a pasta 2 espera a próxima", err)
            return
        for e in entregues:
            if e.id in com_anuncio:
                try:
                    self._mover(e, self.pastas.trafego, "no_trafego", res)
                    extras.setdefault(e.id, {})["por"] = "automacao"
                except ErroDoDrive as err:
                    res.erros += 1
                    log.warning("reprovados: não movi '%s' para a 3: %s", e.nome, err)

    def _retrato(self, central: list[NaCentral], antes: dict[str, dict], extras: dict[str, dict],
                 agora: datetime) -> list[dict]:
        quando = agora.isoformat()
        linhas: list[dict] = []
        vistos: set[str] = set()
        for c in central:
            if c.id.startswith("simulado-"):
                continue
            vistos.add(c.id)
            prev, extra = antes.get(c.id), extras.get(c.id, {})
            historico = list((prev or {}).get("historico") or [])
            de = prev.get("estagio") if prev else None
            mudou = prev is None or de != c.estagio
            if mudou:
                historico.append({"em": quando, "de": de, "para": c.estagio, "por": extra.get("por", "manual")})
            linhas.append({
                "drive_id": c.id, "nome": c.nome, "chave": c.chave, "papel": "disc" if c.disc else "original",
                "estagio": c.estagio, "subpasta": c.subpasta, "pasta_id": c.pasta_id, "md5": c.md5,
                "origem_drive_id": extra.get("origem", (prev or {}).get("origem_drive_id")),
                "entrou_por": (prev or {}).get("entrou_por") or ("automacao" if extra.get("origem") else "manual"),
                "vendas_d30": extra.get("vendas_d30", (prev or {}).get("vendas_d30")),
                "valor_d30": extra.get("valor_d30", (prev or {}).get("valor_d30")),
                "gasto_d30": extra.get("gasto_d30", (prev or {}).get("gasto_d30")),
                "entrou_em": (prev or {}).get("entrou_em") or quando,
                "movido_em": quando if mudou else prev.get("movido_em") or quando,
                "visto_em": quando, "historico": historico,
            })
        for did, prev in antes.items():
            if did in vistos or prev.get("estagio") == "fora":
                continue
            historico = list(prev.get("historico") or []) + [{"em": quando, "de": prev.get("estagio"),
                                                               "para": "fora", "por": "manual"}]
            linhas.append({**{k: prev.get(k) for k in (
                "drive_id", "nome", "chave", "papel", "subpasta", "pasta_id", "md5", "origem_drive_id", "entrou_por",
                "vendas_d30", "valor_d30", "gasto_d30", "entrou_em", "visto_em")},
                "estagio": "fora", "movido_em": quando, "historico": historico})
        return linhas

    def rodada(self) -> Resumo:
        agora = self._agora()
        res = Resumo()
        central = indexar(self.drive, self.pastas)
        antes = {} if self.simular else self.painel.arquivos()
        extras: dict[str, dict] = {}
        registros = self._tratar_reprovados(central, res, extras, agora)
        self._andar_entregues(central, res, extras)
        prefixo = "SIMULAÇÃO: " if self.simular else ""
        for acao in res.acoes:
            log.info("reprovados: %s%s", prefixo, acao)
        if not self.simular:
            self.painel.gravar_arquivos(self._retrato(central, antes, extras, agora))
            if registros:
                self.painel.gravar_anuncios(registros)
            self.painel.estado(agora, erro=None, cursor=json.dumps({"resumo": res.texto(), "central": len(central)},
                                                                    ensure_ascii=False))
        log.info("reprovados: %s%s; %d arquivo(s) na Central", prefixo, res.texto(), len(central))
        return res


# ── Agenda e montagem ─────────────────────────────────────────────────────────────────────────────

class Agenda:
    """No máximo uma rodada por `intervalo_s`; nunca levanta (a thread do serviço chama a cada 5 s)."""

    def __init__(self, funil: Funil, intervalo_s: float, *, relogio: Callable[[], float] = time.monotonic,
                 atraso_inicial_s: float = ATRASO_INICIAL_S):
        self.funil, self.intervalo_s = funil, intervalo_s
        self._relogio = relogio
        self._proxima = relogio() + atraso_inicial_s

    @property
    def ligada(self) -> bool:
        return self.intervalo_s > 0

    def rodar_se_for_hora(self) -> bool:
        if not self.ligada or self._relogio() < self._proxima:
            return False
        self._proxima = self._relogio() + self.intervalo_s
        try:
            self.funil.rodada()
        except Exception as e:  # noqa: BLE001 - o funil nunca derruba o upload
            log.exception("reprovados: a rodada falhou")
            if not self.funil.simular:
                try:
                    self.funil.painel.estado(self.funil._agora(), erro=f"{type(e).__name__}: {e}"[:500])
                except Exception:  # noqa: BLE001
                    log.warning("reprovados: nem o erro consegui gravar no ingest_state")
        return True


@dataclass(frozen=True)
class ConfigDoFunil:
    intervalo_s: int
    desde: datetime | None
    simular: bool
    max_copias: int
    max_anuncios: int
    pastas: Pastas
    refresh_token_escrita: str
    painel_url: str
    painel_chave: str

    @classmethod
    def do_ambiente(cls, env: dict[str, str]) -> "ConfigDoFunil":
        def limpo(nome: str) -> str:
            v = (env.get(nome) or "").strip()
            return v[1:-1].strip() if len(v) >= 2 and v[0] == v[-1] and v[0] in "'\"" else v

        desde = None
        if limpo("REPROVADOS_FUNIL_DESDE"):
            try:
                desde = datetime.fromisoformat(limpo("REPROVADOS_FUNIL_DESDE").replace("Z", "+00:00"))
                if desde.tzinfo is None:
                    desde = desde.replace(tzinfo=BRT)
            except ValueError:
                log.error("reprovados: REPROVADOS_FUNIL_DESDE inválida (use 2026-11-24T00:00:00-03:00)")
        pastas = PASTAS_PADRAO
        if limpo("REPROVADOS_FUNIL_PASTAS"):
            try:
                pastas = Pastas(**{**PASTAS_PADRAO.__dict__, **json.loads(limpo("REPROVADOS_FUNIL_PASTAS"))})
            except (ValueError, TypeError):
                log.error("reprovados: REPROVADOS_FUNIL_PASTAS malformada; uso as pastas padrão")
        try:
            intervalo = int(limpo("REPROVADOS_FUNIL_INTERVALO_S") or 900)
            max_copias = int(limpo("REPROVADOS_FUNIL_MAX_COPIAS") or 30)
            max_anuncios = int(limpo("REPROVADOS_FUNIL_MAX_ANUNCIOS") or 150)
        except ValueError:
            log.error("reprovados: intervalo/máximos não numéricos; funil desligado")
            intervalo, max_copias, max_anuncios = 0, 30, 150
        return cls(intervalo_s=max(0, intervalo), desde=desde,
                   simular=limpo("REPROVADOS_FUNIL_SIMULAR").lower() not in ("0", "nao", "não", "false", "no"),
                   max_copias=max(1, max_copias), max_anuncios=max(1, max_anuncios), pastas=pastas,
                   refresh_token_escrita=limpo("GOOGLE_DRIVE_ESCRITA_REFRESH_TOKEN"),
                   painel_url=limpo("PAINEL_SUPABASE_URL").rstrip("/"),
                   painel_chave=limpo("PAINEL_SUPABASE_SERVICE_ROLE_KEY"))

    def motivo_para_nao_ligar(self) -> str | None:
        if self.intervalo_s <= 0:
            return "REPROVADOS_FUNIL_INTERVALO_S=0"
        if self.desde is None:
            return "falta REPROVADOS_FUNIL_DESDE"
        if not self.painel_url or not self.painel_chave:
            return "faltam PAINEL_SUPABASE_URL e/ou PAINEL_SUPABASE_SERVICE_ROLE_KEY"
        if not self.simular and not self.refresh_token_escrita:
            return "escrita ligada (REPROVADOS_FUNIL_SIMULAR=0) sem GOOGLE_DRIVE_ESCRITA_REFRESH_TOKEN"
        return None


def montar(cfg, env: dict[str, str], http: httpx.Client, *, simular: bool | None = None) -> Agenda | None:
    """A Agenda do funil, ou None (com o motivo no log) quando falta configuração."""
    from .drive import Drive
    from .meta import Meta
    from .supabase import Supabase

    fc = ConfigDoFunil.do_ambiente(env)
    if simular is not None:
        fc = ConfigDoFunil(**{**fc.__dict__, "simular": simular})
    motivo = fc.motivo_para_nao_ligar()
    if motivo:
        log.info("reprovados: funil desligado (%s)", motivo)
        return None
    token = fc.refresh_token_escrita or cfg.google_refresh_token
    drive = Drive(http, cfg.google_client_id, cfg.google_client_secret, token)
    funil = Funil(drive, Meta(http, cfg.meta_token, versao=cfg.meta_versao),
                  Supabase(http, cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep),
                  Painel(http, fc.painel_url, fc.painel_chave), fc.pastas, fc.desde,
                  simular=fc.simular, max_copias=fc.max_copias, max_anuncios=fc.max_anuncios)
    log.info("reprovados: funil ligado (%s), desde %s, a cada %d s",
             "SIMULAÇÃO" if fc.simular else "escrevendo no Drive", fc.desde.isoformat(), fc.intervalo_s)
    return Agenda(funil, fc.intervalo_s)


def main(argv: list[str] | None = None) -> int:
    import os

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
        agenda = montar(cfg, dict(os.environ), http, simular=True if "--simular" in argv else None)
        if agenda is None:
            return 2
        agenda.funil.rodada()
    return 0


if __name__ == "__main__":
    sys.exit(main())
