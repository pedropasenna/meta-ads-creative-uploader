"""Google (token + Drive) e Meta (adimages, advideos em partes, status) falsos, por httpx.MockTransport."""

from __future__ import annotations

import hashlib
import json
import re
from email.parser import BytesParser
from email.policy import default as politica
from urllib.parse import parse_qs

import httpx

PASTA = "application/vnd.google-apps.folder"


def campos_do_corpo(req: httpx.Request) -> dict[str, bytes | str]:
    tipo = req.headers.get("content-type", "")
    corpo = req.read()
    if tipo.startswith("multipart/form-data"):
        msg = BytesParser(policy=politica).parsebytes(b"Content-Type: " + tipo.encode() + b"\r\n\r\n" + corpo)
        campos: dict[str, bytes | str] = {}
        for parte in msg.iter_parts():
            nome = parte.get_param("name", header="content-disposition")
            dados = parte.get_payload(decode=True)
            arquivo = parte.get_param("filename", header="content-disposition")
            campos[nome] = dados if arquivo else dados.decode()
            if arquivo:
                campos[f"{nome}__filename"] = arquivo
        return campos
    return {k: v[0] for k, v in parse_qs(corpo.decode()).items()}


def erro_meta(status: int, mensagem: str, codigo: int = 100, transitorio: bool = False) -> httpx.Response:
    return httpx.Response(status, json={"error": {"message": mensagem, "code": codigo, "fbtrace_id": "abc",
                                                  "is_transient": transitorio}})


class Falsos:
    def __init__(self, *, trecho_meta: int = 4):
        self.itens: dict[str, dict] = {}       # id -> {name, mimeType, parents, conteudo, md5}
        self.token_revogado = False
        self.sem_acesso: set[str] = set()      # ids que dão 404
        self.falhas_meta_imagem: dict[str, httpx.Response] = {}  # nome -> resposta de erro
        self.falhas_passageiras: list[str] = []  # caminhos que falham UMA vez com 503
        self.status_video = "ready"
        self.status_por_titulo: dict[str, str] = {}  # título do vídeo -> status (sobrepõe status_video)
        self.titulos: dict[str, str] = {}  # video_id -> título
        self.trecho_meta = trecho_meta
        self.sessoes: dict[str, dict] = {}
        self.videos: dict[str, bytes] = {}
        self.imagens: dict[str, bytes] = {}
        self.pedidos: list[httpx.Request] = []
        self.sem_faixas = False                # o Drive ignora o Range e manda o arquivo inteiro (200)
        self.hosts_de_video: list[str] = []    # host de cada envio de vídeo iniciado
        self.host_quebrado: str | None = None  # host da Meta cujo envio de trecho falha
        self.consultas_de_status = 0            # GETs de status de vídeo (um por id ou um por lote)
        self.limite_no_status = False           # a consulta de status responde #4 (limite do app)
        self.videos_apagados: set[str] = set()  # ids que a Meta não conhece mais (derrubam a consulta em lote)
        self.limites_no_envio = 0               # os próximos N trechos de vídeo respondem #4 (limite do app)
        self.uso_no_envio: dict | None = None   # cabeçalho x-app-usage das respostas do envio de vídeo

    # --- montagem ----------------------------------------------------------------

    def pasta(self, pid: str, pai: str | None = None, nome: str = "pasta") -> str:
        self.itens[pid] = {"name": nome, "mimeType": PASTA, "parents": [pai] if pai else []}
        return pid

    def arquivo(self, fid: str, nome: str, mime: str, conteudo: bytes, pai: str, md5: str | None = None) -> str:
        self.itens[fid] = {"name": nome, "mimeType": mime, "parents": [pai], "conteudo": conteudo,
                           "md5": md5 or hashlib.md5(conteudo).hexdigest()}
        return fid

    def cliente(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.tratar))

    # --- roteamento ----------------------------------------------------------------

    def tratar(self, req: httpx.Request) -> httpx.Response:
        self.pedidos.append(req)
        caminho = req.url.path
        if caminho in self.falhas_passageiras:
            self.falhas_passageiras.remove(caminho)
            return httpx.Response(503, text="indisponível")
        host = req.url.host
        if host == "oauth2.googleapis.com":
            if self.token_revogado:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "tk", "expires_in": 3600})
        if host == "www.googleapis.com":
            assert req.headers["authorization"] == "Bearer tk"
            return self._drive(req)
        if host in ("graph.facebook.com", "graph-video.facebook.com"):
            return self._meta(req)
        raise AssertionError(f"pedido inesperado: {req.method} {req.url}")

    def _drive(self, req: httpx.Request) -> httpx.Response:
        caminho = req.url.path.removeprefix("/drive/v3/")
        if caminho == "files":
            pai = re.match(r"'([^']+)' in parents", req.url.params["q"]).group(1)
            if pai in self.sem_acesso or pai not in self.itens:
                return httpx.Response(404)
            filhos = sorted(((i, d) for i, d in self.itens.items() if pai in d["parents"]),
                            key=lambda x: x[1]["name"])
            return httpx.Response(200, json={"files": [self._meta_do_item(i, d) for i, d in filhos]})
        fid = caminho.removeprefix("files/")
        if fid in self.sem_acesso or fid not in self.itens:
            return httpx.Response(404)
        item = self.itens[fid]
        if req.url.params.get("alt") == "media":
            dados = item["conteudo"]
            faixa = req.headers.get("range")
            if faixa and not self.sem_faixas:
                ini, _, fim = faixa.removeprefix("bytes=").partition("-")
                ini, fim = int(ini), (int(fim) if fim else len(dados) - 1)
                if ini >= len(dados):
                    return httpx.Response(416)
                return httpx.Response(206, content=dados[ini:fim + 1])
            return httpx.Response(200, content=dados)
        return httpx.Response(200, json=self._meta_do_item(fid, item))

    @staticmethod
    def _meta_do_item(fid: str, d: dict) -> dict:
        m = {"id": fid, "name": d["name"], "mimeType": d["mimeType"]}
        if "conteudo" in d:
            m["size"] = str(len(d["conteudo"]))
            m["md5Checksum"] = d["md5"]
        return m

    def _meta(self, req: httpx.Request) -> httpx.Response:
        partes = req.url.path.strip("/").split("/")  # v23.0, act_x, adimages
        if req.method == "GET":
            assert req.url.params["access_token"] == "meta-tk"
            self.consultas_de_status += 1
            if self.limite_no_status:
                return erro_meta(403, "(#4) Application request limit reached", codigo=4, transitorio=True)
            estado = lambda vid: self.status_por_titulo.get(self.titulos.get(vid, ""), self.status_video)  # noqa: E731
            if "ids" in req.url.params:  # GET /?ids=a,b&fields=status: um objeto por id
                ids = req.url.params["ids"].split(",")
                if any(v in self.videos_apagados for v in ids):
                    return erro_meta(400, "Some of the aliases you requested do not exist", codigo=100)
                return httpx.Response(200, json={v: {"id": v, "status": {"video_status": estado(v)}} for v in ids})
            if partes[1] in self.videos_apagados:
                return erro_meta(400, "Unsupported get request", codigo=100)
            return httpx.Response(200, json={"id": partes[1], "status": {"video_status": estado(partes[1])}})
        campos = campos_do_corpo(req)
        assert campos["access_token"] == "meta-tk"
        act, recurso = partes[1], partes[2]
        if recurso == "adimages":
            nome = campos["filename__filename"]
            if nome in self.falhas_meta_imagem:
                return self.falhas_meta_imagem[nome]
            self.imagens[nome] = campos["filename"]
            return httpx.Response(200, json={"images": {nome: {"hash": f"hash-{nome}", "url": "u"}}})
        if recurso == "advideos":
            fase = campos["upload_phase"]
            if fase == "transfer" and req.url.host == self.host_quebrado:
                return erro_meta(400, "falha no host de vídeo", codigo=1)
            if fase == "start":
                self.hosts_de_video.append(req.url.host)
                tamanho = int(campos["file_size"])
                sessao = f"s{len(self.sessoes) + 1}"
                self.sessoes[sessao] = {"tamanho": tamanho, "dados": b"", "video_id": f"v{len(self.sessoes) + 1}"}
                return httpx.Response(200, json={"upload_session_id": sessao, "video_id": self.sessoes[sessao]["video_id"],
                                                 "start_offset": "0", "end_offset": str(min(self.trecho_meta, tamanho))})
            s = self.sessoes[campos["upload_session_id"]]
            if fase == "transfer":
                if self.limites_no_envio:
                    self.limites_no_envio -= 1
                    return erro_meta(400, "(#4) Application request limit reached", codigo=4)
                assert int(campos["start_offset"]) == len(s["dados"])
                s["dados"] += campos["video_file_chunk"]
                ini = len(s["dados"])
                cab = {"x-app-usage": json.dumps(self.uso_no_envio)} if self.uso_no_envio else {}
                return httpx.Response(200, headers=cab, json={
                    "start_offset": str(ini), "end_offset": str(min(ini + self.trecho_meta, s["tamanho"]))})
            if fase == "finish":
                assert len(s["dados"]) == s["tamanho"]
                self.videos[campos["title"]] = s["dados"]
                self.titulos[s["video_id"]] = campos["title"]
                return httpx.Response(200, json={"success": True})
        raise AssertionError(f"pedido inesperado à Meta: {req.url} {json.dumps(list(campos))}")
