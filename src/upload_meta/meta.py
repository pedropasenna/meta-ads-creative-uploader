"""Meta Graph: sobe imagem e vídeo para a biblioteca de mídia da conta de anúncios.

Imagem: um POST em /act_…/adimages, devolve o hash.
Vídeo: envio em partes em /act_…/advideos (start → transfer… → finish). A Meta
diz qual trecho quer a cada passo; quem lê o trecho é `ler_trecho`, que vem do
Drive. Depois, espera o status do vídeo virar `ready`.

O token precisa de ads_management nas contas (o do clickup só tem ads_read).
"""

from __future__ import annotations

import json
import mimetypes
import re
import time
from datetime import datetime
from typing import Callable, Iterator

import httpx

from .rede import STATUS_PASSAGEIRO, com_tentativas

# Uma parte do vídeo tem poucos MB: 300 s x 4 tentativas prendiam uma vaga do PC por até 20 min numa conexão
# travada (19/11/2026). 120 s de escrita e 180 s de leitura (a Meta às vezes demora a responder a parte).
TIMEOUT = httpx.Timeout(30.0, read=180.0, write=120.0)
INTERVALO_STATUS_S = 10
# Quantos vídeos por consulta de status (`GET /?ids=...`): o máximo que a Meta aceita é 50.
IDS_POR_CONSULTA = 50
# Limite de chamadas da Meta (app, conta de anúncios, BUC): esperar e largar a conta nesta volta.
CODIGOS_DE_LIMITE = frozenset({4, 17, 613, 80004})
ESPERA_LIMITE_S = 30
# Só os subcampos que ids_do_criativo lê. Com object_story_spec/asset_feed_spec inteiros (textos, links,
# CTAs) a Meta respondia 500 em metade das páginas de 200 (18/11/2026).
CAMPOS_DO_ANUNCIO = ("id,name,adset_id,campaign_id,effective_status,created_time,updated_time,"
                     "creative{video_id,image_hash,"
                     "object_story_spec{video_data{video_id,image_hash},"
                     "link_data{image_hash,child_attachments{video_id,image_hash}}},"
                     "asset_feed_spec{videos{video_id},images{hash}}}")
ANUNCIOS_POR_PAGINA = 100
# Hosts do envio de vídeo (/advideos). `graph` é o de sempre; `graph-video` é o que a Meta indica para
# vídeo. Qual é mais rápido no PC só se sabe medindo: quem escolhe é local.EscolhaDoHost.
HOSTS_DE_VIDEO = {"graph": "graph.facebook.com", "graph-video": "graph-video.facebook.com"}
HOST_PADRAO = "graph"
# Limite de chamadas no meio de um envio de vídeo: espera e manda a mesma parte de novo (a sessão da Meta
# continua de onde parou). Antes, o arquivo virava falha definitiva. 10 x 60 s = até 10 min por parte.
ESPERA_LIMITE_ENVIO_S = 60
TENTATIVAS_NO_LIMITE = 10
# Cabeçalhos em que a Meta diz quanto do limite já foi usado (%): o maior vai para a medição do envio.
CABECALHOS_DE_USO = ("x-app-usage", "x-ad-account-usage", "x-business-use-case-usage")


def uso_da_meta(cabecalhos) -> float | None:
    """O maior % de uso de limite que a Meta informou nos cabeçalhos da resposta (None se não veio)."""
    maior = None

    def olhar(x) -> None:
        nonlocal maior
        if isinstance(x, dict):
            for k, v in x.items():
                if isinstance(v, (int, float)) and not isinstance(v, bool) and (
                        k in ("call_count", "total_time", "total_cputime", "acc_id_util_pct")):
                    maior = v if maior is None else max(maior, v)
                else:
                    olhar(v)
        elif isinstance(x, list):
            for v in x:
                olhar(v)
    for nome in CABECALHOS_DE_USO:
        bruto = cabecalhos.get(nome)
        if bruto:
            try:
                olhar(json.loads(bruto))
            except ValueError:
                pass
    return maior


# A Meta decide o tipo pela extensão do `filename`: sem ela, /adimages responde 100/1487411
# "The type of file is not supported" (ex.: "[IMG]-ESP-2-…-16/11/2026", 17/11/2026).
EXTENSAO_DO_MIME = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/gif": ".gif",
                    "image/bmp": ".bmp", "image/tiff": ".tiff", "video/mp4": ".mp4", "video/quicktime": ".mov",
                    "video/x-m4v": ".m4v", "video/webm": ".webm", "video/x-msvideo": ".avi",
                    "video/x-matroska": ".mkv", "video/mpeg": ".mpeg"}


def nome_para_meta(nome: str, mime: str) -> str:
    """Nome do arquivo como vai no upload: sem barras e com a extensão do mime, se faltar."""
    limpo = re.sub(r"[\\/]+", "-", (nome or "").strip()) or "criativo"
    ext = EXTENSAO_DO_MIME.get((mime or "").lower()) or mimetypes.guess_extension(mime or "") or ""
    if not ext:
        return limpo
    atual = re.search(r"\.([A-Za-z0-9]{2,5})$", limpo)
    if atual and mimetypes.guess_type(limpo)[0]:
        return limpo  # já tem uma extensão de mídia conhecida
    return limpo + ext


class ErroDaMeta(Exception):
    def __init__(self, mensagem: str, codigo: int | None = None):
        super().__init__(mensagem)
        self.codigo = codigo


class LimiteDaMeta(ErroDaMeta):
    """A Meta mandou esperar (códigos 4, 17, 613, 80004): quem lê em lote desiste da conta por agora."""


def _erro_da_resposta(r: httpx.Response) -> ErroDaMeta:
    try:
        erro = (r.json() or {}).get("error") or {}
    except ValueError:
        erro = {}
    codigo = erro.get("code")
    partes = [erro.get("error_user_msg") or erro.get("message") or f"a Meta respondeu {r.status_code}"]
    if codigo is not None:
        partes.append(f"código {codigo}" + (f"/{erro['error_subcode']}" if erro.get("error_subcode") else ""))
    if erro.get("fbtrace_id"):
        partes.append(f"fbtrace_id {erro['fbtrace_id']}")
    classe = LimiteDaMeta if codigo in CODIGOS_DE_LIMITE else ErroDaMeta
    return classe("Meta: " + " · ".join(partes), codigo)


def _passageiro(r: httpx.Response) -> bool:
    if r.status_code in STATUS_PASSAGEIRO:
        return True
    if r.status_code >= 400:
        try:
            return bool(((r.json() or {}).get("error") or {}).get("is_transient"))
        except ValueError:
            return False
    return False


class Meta:
    def __init__(self, http: httpx.Client, token: str, *, versao: str = "v23.0",
                 relogio: Callable[[], float] = time.monotonic, dormir: Callable[[float], None] = time.sleep):
        self._http = http
        self._token = token
        self._versao = versao
        self.api = f"https://graph.facebook.com/{versao}"
        self._relogio = relogio
        self._dormir = dormir

    def _pedir(self, metodo: str, caminho: str, *, data: dict | None = None, files: dict | None = None,
               params: dict | None = None, url_pronta: str | None = None, base: str | None = None,
               tentativas: int = 4) -> dict:
        """`url_pronta`: o `paging.next` da Meta, que já leva todos os parâmetros e o token.
        `base`: outro host no lugar de `self.api` (envio de vídeo).
        `tentativas`: padrão 4; POST de criação usa `tentativas=1` para não duplicar em 5xx/timeout."""
        return self._resposta(metodo, caminho, data=data, files=files, params=params, url_pronta=url_pronta,
                              base=base, tentativas=tentativas).json()

    def _resposta(self, metodo: str, caminho: str, *, data: dict | None = None, files: dict | None = None,
                  params: dict | None = None, url_pronta: str | None = None, base: str | None = None,
                  tentativas: int = 4) -> httpx.Response:
        """Como `_pedir`, mas devolve a resposta (os cabeçalhos de uso do limite vão junto)."""
        url = f"{base or self.api}/{caminho}"

        def fazer():
            if url_pronta:
                sem_token = "access_token=" not in url_pronta
                return self._http.get(url_pronta + (f"&access_token={self._token}" if sem_token else ""),
                                      timeout=TIMEOUT)
            if metodo == "GET":
                return self._http.get(url, params={**(params or {}), "access_token": self._token}, timeout=TIMEOUT)
            return self._http.post(url, data={**(data or {}), "access_token": self._token}, files=files,
                                   timeout=TIMEOUT)
        try:
            r = com_tentativas(fazer, dormir=self._dormir, passageiro=_passageiro, tentativas=tentativas)
        except httpx.TransportError as e:
            raise ErroDaMeta(f"Meta: sem conexão ({e})") from e
        if r.status_code >= 400:
            raise _erro_da_resposta(r)
        return r

    def enviar_imagem(self, act: str, nome: str, conteudo: bytes, mime: str) -> str:
        """Devolve o hash da imagem na biblioteca."""
        corpo = self._pedir("POST", f"{act}/adimages",
                            files={"filename": (nome_para_meta(nome, mime), conteudo, mime)})
        imagens = corpo.get("images") or {}
        for info in imagens.values():
            if info.get("hash"):
                return str(info["hash"])
        raise ErroDaMeta(f"Meta: resposta sem hash da imagem ({corpo})")

    def enviar_video(self, act: str, nome: str, tamanho: int, ler_trecho: Callable[[int, int], bytes],
                     mime: str = "video/mp4", progresso: Callable[[int], None] | None = None,
                     host: str = HOST_PADRAO, medicao: dict | None = None) -> str:
        """Envio em partes. Devolve o id do vídeo; o processamento continua do lado da Meta.
        `nome` vira o título do vídeo; o nome do trecho leva a extensão do mime.
        `host`: chave de HOSTS_DE_VIDEO; as três fases do mesmo vídeo vão pelo mesmo host.
        `medicao`: recebe quantas partes a Meta pediu, o tamanho delas, o tempo de cada ida e volta, o maior %
        de uso do limite que ela informou e quantas vezes foi preciso esperar o limite (19/11/2026: é por
        aqui que se descobre por que um arquivo não passa de ~2,5 MB/s)."""
        nome_do_trecho = nome_para_meta(nome, mime)
        base = f"https://{HOSTS_DE_VIDEO[host]}/{self._versao}"
        m = medicao if medicao is not None else {}
        m.update(partes=0, bytes_parte_max=0, s_partes=0.0, s_parte_max=0.0, uso_meta_max=None, esperas_limite=0)

        def fase(data: dict, files: dict | None = None, posicao: int = 0) -> dict:
            for tentativa in range(TENTATIVAS_NO_LIMITE + 1):
                t0 = self._relogio()
                try:
                    r = self._resposta("POST", f"{act}/advideos", data=data, files=files, base=base)
                except LimiteDaMeta:
                    if tentativa == TENTATIVAS_NO_LIMITE:
                        raise
                    m["esperas_limite"] += 1
                    if progresso:
                        progresso(posicao)  # cancelado na tela no meio da espera: para aqui
                    self._dormir(ESPERA_LIMITE_ENVIO_S)
                    continue
                uso = uso_da_meta(r.headers)
                if uso is not None:
                    m["uso_meta_max"] = uso if m["uso_meta_max"] is None else max(m["uso_meta_max"], uso)
                if files:
                    gasto = self._relogio() - t0
                    m["partes"] += 1
                    m["s_partes"] += gasto
                    m["s_parte_max"] = max(m["s_parte_max"], gasto)
                return r.json()
            raise AssertionError("inalcançável")

        r = fase({"upload_phase": "start", "file_size": str(tamanho)})
        sessao, video_id = str(r["upload_session_id"]), str(r["video_id"])
        inicio, fim = int(r["start_offset"]), int(r["end_offset"])
        while inicio < fim:
            trecho = ler_trecho(inicio, fim)
            m["bytes_parte_max"] = max(m["bytes_parte_max"], len(trecho))
            r = fase({"upload_phase": "transfer", "upload_session_id": sessao, "start_offset": str(inicio)},
                     {"video_file_chunk": (nome_do_trecho, trecho, "application/octet-stream")}, inicio)
            novo_inicio, fim = int(r["start_offset"]), int(r["end_offset"])
            if novo_inicio <= inicio and fim > novo_inicio:
                raise ErroDaMeta(f"Meta: o envio não avançou (parado em {inicio} de {tamanho})")
            inicio = novo_inicio
            if progresso:
                progresso(tamanho if inicio >= fim else inicio)
        r = fase({"upload_phase": "finish", "upload_session_id": sessao, "title": nome}, posicao=tamanho)
        if r.get("success") is False:
            raise ErroDaMeta("Meta: a finalização do envio do vídeo foi recusada")
        return video_id

    def pagina_de_anuncios(self, act: str, desde: datetime | None,
                           proxima: str | None = None, *, so_ativos: bool = False) -> tuple[list[dict], str | None]:
        """Uma página de `/{act}/ads` e o `paging.next` (None na última). `proxima` retoma de onde parou.

        Sem `effective_status`: todos os status que a API devolve por padrão (arquivados ficam de fora).
        Com `desde`, só os que mudaram depois (`updated_time`). Limite da Meta (códigos 4, 17, 613, 80004):
        espera `ESPERA_LIMITE_S` e levanta LimiteDaMeta; quem chama larga a conta nesta volta.
        `so_ativos`: só `effective_status` ACTIVE (a passada que pega quem saiu da revisão sem mudar o
        updated_time)."""
        params = {"fields": CAMPOS_DO_ANUNCIO, "limit": str(ANUNCIOS_POR_PAGINA)}
        if so_ativos:
            params["effective_status"] = json.dumps(["ACTIVE"])
        if desde is not None:
            params["filtering"] = json.dumps(
                [{"field": "updated_time", "operator": "GREATER_THAN", "value": int(desde.timestamp())}])
        try:
            corpo = self._pedir("GET", f"{act}/ads", params=params, url_pronta=proxima)
        except LimiteDaMeta:
            self._dormir(ESPERA_LIMITE_S)
            raise
        return list(corpo.get("data") or []), (corpo.get("paging") or {}).get("next") or None

    def criativos_dos_anuncios(self, ad_ids: list[str]) -> dict[str, dict]:
        """{ad_id: creative} (só os subcampos de mídia, como em CAMPOS_DO_ANUNCIO), 50 por consulta.
        Um id que a Meta não conhece mais derruba o lote inteiro: aí o lote vai um a um e o id some."""
        campos = CAMPOS_DO_ANUNCIO.split("creative", 1)[1]
        saida: dict[str, dict] = {}
        for i in range(0, len(ad_ids), IDS_POR_CONSULTA):
            lote = [str(a) for a in ad_ids[i:i + IDS_POR_CONSULTA]]
            try:
                corpo = self._pedir("GET", "", params={"ids": ",".join(lote), "fields": "creative" + campos})
            except LimiteDaMeta:
                raise
            except ErroDaMeta:
                if len(lote) == 1:
                    continue
                corpo = {}
                for ad_id in lote:
                    try:
                        corpo.update(self._pedir("GET", "", params={"ids": ad_id, "fields": "creative" + campos}))
                    except LimiteDaMeta:
                        raise
                    except ErroDaMeta:
                        continue
            for ad_id, no in (corpo or {}).items():
                if isinstance(no, dict):
                    saida[str(ad_id)] = no.get("creative") or {}
        return saida

    def anuncios_reprovados(self, act: str) -> Iterator[dict]:
        """Anúncios hoje DISAPPROVED na conta (id, name, created_time, updated_time), para a triagem.
        Limite da Meta: espera `ESPERA_LIMITE_S` e levanta LimiteDaMeta."""
        params = {"fields": "id,name,created_time,updated_time", "limit": "500",
                  "effective_status": json.dumps(["DISAPPROVED"])}
        proxima = None
        while True:
            try:
                corpo = self._pedir("GET", f"{act}/ads", params=params, url_pronta=proxima)
            except LimiteDaMeta:
                self._dormir(ESPERA_LIMITE_S)
                raise
            yield from corpo.get("data") or []
            proxima = (corpo.get("paging") or {}).get("next")
            if not proxima:
                return

    def listar_anuncios(self, act: str, desde: datetime | None) -> Iterator[dict]:
        """Os anúncios da conta como vêm da Meta (dicts brutos), página a página."""
        proxima = None
        while True:
            pagina, proxima = self.pagina_de_anuncios(act, desde, proxima)
            yield from pagina
            if not proxima:
                return

    @staticmethod
    def _ler_estado(corpo: dict) -> str:
        status = corpo.get("status") or {}
        estado = status.get("video_status")
        if estado == "error":
            detalhe = ((status.get("processing_phase") or {}).get("errors") or [{}])[0].get("message")
            raise ErroDaMeta("Meta: o vídeo falhou no processamento" + (f" ({detalhe})" if detalhe else ""))
        return "ready" if estado == "ready" else "processing"

    def _estado_do_video(self, video_id: str) -> str:
        return self._ler_estado(self._pedir("GET", video_id, params={"fields": "status"}))

    def estados_dos_videos(self, ids: list[str]) -> dict[str, "str | ErroDaMeta"]:
        """Estado de vários vídeos com uma consulta a cada IDS_POR_CONSULTA (`GET /?ids=a,b&fields=status`):
        'ready', 'processing' ou o ErroDaMeta de quem a Meta recusou no processamento.

        Um por um, a cada 10 s, o PC fazia dezenas de milhares de chamadas por hora e estourava o limite
        do app (#4), que também é o da VPS (18/11/2026). LimiteDaMeta sobe para quem chamou decidir a pausa.
        Outro erro num lote (ex.: um id que a Meta apagou derruba a consulta inteira) faz o lote ser
        consultado um por um; quem ainda der erro fica 'processing' (tenta na próxima vez)."""
        unicos = list(dict.fromkeys(str(i) for i in ids))
        saida: dict[str, str | ErroDaMeta] = {}
        for n in range(0, len(unicos), IDS_POR_CONSULTA):
            lote = unicos[n:n + IDS_POR_CONSULTA]
            try:
                corpo = self._pedir("GET", "", params={"ids": ",".join(lote), "fields": "status"})
            except LimiteDaMeta:
                raise
            except ErroDaMeta:
                if len(lote) == 1:
                    saida[lote[0]] = "processing"
                    continue
                for vid in lote:
                    try:
                        saida[vid] = self._estado_do_video(vid)
                    except LimiteDaMeta:
                        raise
                    except ErroDaMeta as e:
                        saida[vid] = e if "falhou no processamento" in str(e) else "processing"
                continue
            for vid in lote:
                try:
                    saida[vid] = self._ler_estado(corpo.get(vid) or {})
                except ErroDaMeta as e:
                    saida[vid] = e
        return saida

    def estado_do_video(self, video_id: str) -> str:
        """'ready' | 'processing'; ErroDaMeta se a Meta recusou o vídeo (ou não respondeu)."""
        return self._estado_do_video(video_id)

    def esperar_videos(self, ids: list[str], limite_s: float) -> dict[str, "str | ErroDaMeta"]:
        """Espera TODOS juntos, com um prazo só: 'ready', 'processing' (o prazo acabou) ou o ErroDaMeta
        de quem a Meta rejeitou. Esperar um por um faria cada vídeo segurar o próximo."""
        prazo = self._relogio() + limite_s
        resultado: dict[str, str | ErroDaMeta] = {}
        pendentes = list(dict.fromkeys(ids))
        while pendentes:
            for vid in list(pendentes):
                try:
                    estado = self._estado_do_video(vid)
                except ErroDaMeta as e:
                    resultado[vid] = e
                    pendentes.remove(vid)
                    continue
                resultado[vid] = estado
                if estado == "ready":
                    pendentes.remove(vid)
            if not pendentes or self._relogio() >= prazo:
                break
            self._dormir(INTERVALO_STATUS_S)
        return resultado
