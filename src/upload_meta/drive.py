"""Google Drive: lista a pasta da entrega e baixa o conteúdo, inteiro ou por trechos.

Credencial OAuth de PESSOA (refresh token), como no clickup, mas com escopo
drive.readonly e guardada só neste serviço: a do clickup continua só com
metadados. Vídeo nunca é baixado inteiro: a Meta pede um trecho por vez e o
trecho é lido do Drive com Range.
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import httpx

from .rede import STATUS_PASSAGEIRO, com_tentativas

TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/drive/v3"
MIME_PASTA = "application/vnd.google-apps.folder"
CAMPOS = "id,name,mimeType,size,md5Checksum"
ID = re.compile(r"^[A-Za-z0-9_-]{10,}$")
PASTA = re.compile(r"/(?:drive/)?(?:u/\d+/)?folders/([A-Za-z0-9_-]{10,})")
FORMAS_ARQUIVO = (re.compile(r"/d/([A-Za-z0-9_-]{10,})"), re.compile(r"[?&]id=([A-Za-z0-9_-]{10,})"))
URL = re.compile(r"https?://(?:drive|docs)\.google\.com/\S+")
TIMEOUT = httpx.Timeout(30.0, read=120.0)
PROFUNDIDADE_MAXIMA = 3
# Download em várias conexões: cada parte tem pelo menos isso (arquivo pequeno vai numa conexão só).
SEGMENTO_MIN = 8 * 1024 * 1024


class ErroDoDrive(Exception):
    pass


class CredencialExpirada(ErroDoDrive):
    """Refresh token revogado ou expirado: alguém precisa autorizar de novo."""


class SemAcesso(ErroDoDrive):
    """Não existe, ou a conta autorizada não enxerga."""


class _SemFaixas(Exception):
    """O servidor ignorou o Range (respondeu 200): o arquivo vai numa conexão só."""


@dataclass(frozen=True)
class ArquivoDoDrive:
    id: str
    nome: str
    mime: str
    tamanho: int | None
    md5: str | None
    # Nomes das pastas, da raiz do link até a pasta do arquivo (o idioma pode estar nelas).
    pastas: tuple[str, ...] = ()


def ler_link(url: str | None) -> tuple[str, str] | None:
    """('pasta' | 'arquivo', id) ou None. Pasta testada antes (mesma ordem do clickup)."""
    u = (url or "").strip()
    if not re.search(r"(?:drive|docs)\.google\.com", u):
        return None
    m = PASTA.search(u)
    if m:
        return "pasta", m.group(1)
    for forma in FORMAS_ARQUIVO:
        m = forma.search(u)
        if m:
            return "arquivo", m.group(1)
    return None


def links_no_texto(texto: str | None) -> list[str]:
    vistos: list[str] = []
    for m in URL.finditer(texto or ""):
        link = m.group(0).rstrip(").,;>*_~")
        if ler_link(link) and link not in vistos:
            vistos.append(link)
    return vistos


def _arquivo(f: dict, pastas: tuple[str, ...] = ()) -> ArquivoDoDrive:
    tamanho = f.get("size")
    return ArquivoDoDrive(id=f["id"], nome=f.get("name") or f["id"], mime=f.get("mimeType") or "",
                          tamanho=int(tamanho) if tamanho is not None else None, md5=f.get("md5Checksum"),
                          pastas=pastas)


class Drive:
    def __init__(self, http: httpx.Client, client_id: str, client_secret: str, refresh_token: str, *,
                 relogio: Callable[[], float] = time.monotonic, dormir: Callable[[float], None] = time.sleep):
        self._http = http
        self._credencial = {"client_id": client_id, "client_secret": client_secret,
                            "refresh_token": refresh_token, "grant_type": "refresh_token"}
        self._relogio = relogio
        self._dormir = dormir
        self._token: str | None = None
        self._expira = 0.0

    def _token_de_acesso(self) -> str:
        if self._token and self._relogio() < self._expira:
            return self._token
        try:
            r = com_tentativas(lambda: self._http.post(TOKEN_URL, data=self._credencial, timeout=TIMEOUT),
                               dormir=self._dormir)
        except httpx.TransportError as e:
            raise ErroDoDrive(f"sem conexão com o Google: {e}") from e
        if r.status_code >= 400:
            if "invalid_grant" in r.text:
                raise CredencialExpirada("a autorização do Google expirou ou foi revogada; autorize de novo")
            raise ErroDoDrive(f"o Google recusou o token ({r.status_code})")
        corpo = r.json()
        self._token = corpo["access_token"]
        self._expira = self._relogio() + max(60, int(corpo.get("expires_in", 3600)) - 60)
        return self._token

    def _get(self, caminho: str, params: dict, headers: dict | None = None) -> httpx.Response:
        def fazer():
            cab = {"Authorization": f"Bearer {self._token_de_acesso()}", **(headers or {})}
            return self._http.get(f"{API}/{caminho}", params={**params, "supportsAllDrives": "true"},
                                  headers=cab, timeout=TIMEOUT)
        try:
            r = com_tentativas(fazer, dormir=self._dormir)
            if r.status_code == 401:  # token cassado antes da hora: renova uma vez
                self._token = None
                r = com_tentativas(fazer, dormir=self._dormir)
        except httpx.TransportError as e:
            raise ErroDoDrive(f"sem conexão com o Drive: {e}") from e
        if r.status_code in (403, 404):
            raise SemAcesso("não existe, ou a conta autorizada no Google não tem acesso")
        if r.status_code >= 400:
            raise ErroDoDrive(f"o Drive respondeu {r.status_code}")
        return r

    def info(self, item_id: str) -> ArquivoDoDrive:
        return _arquivo(self._get(f"files/{_validar(item_id)}", {"fields": CAMPOS}).json())

    def listar_pasta(self, pasta_id: str, *, profundidade: int = PROFUNDIDADE_MAXIMA,
                     nome: str | None = None) -> list[ArquivoDoDrive]:
        """Arquivos da pasta e das subpastas (até `profundidade` níveis), em ordem de nome, com o
        caminho de pastas de cada um. `nome`: o da pasta do link (senão, é lido do Drive)."""
        pasta_id = _validar(pasta_id)
        if nome is None:
            nome = self.info(pasta_id).nome
        arquivos: list[ArquivoDoDrive] = []
        pendentes: list[tuple[str, int, tuple[str, ...]]] = [(pasta_id, 0, (nome,))]
        vistas: set[str] = set()
        while pendentes:
            pid, nivel, caminho = pendentes.pop(0)
            if pid in vistas:
                continue
            vistas.add(pid)
            token: str | None = None
            while True:
                params = {"q": f"'{pid}' in parents and trashed = false",
                          "fields": f"nextPageToken,files({CAMPOS})", "pageSize": "200",
                          "includeItemsFromAllDrives": "true", "orderBy": "name"}
                if token:
                    params["pageToken"] = token
                corpo = self._get("files", params).json()
                for f in corpo.get("files") or []:
                    if f.get("mimeType") == MIME_PASTA:
                        if nivel + 1 < profundidade:
                            pendentes.append((f["id"], nivel + 1, caminho + (f.get("name") or "",)))
                    else:
                        arquivos.append(_arquivo(f, caminho))
                token = corpo.get("nextPageToken")
                if not token:
                    break
        return arquivos

    def arquivos_do_link(self, link: str) -> list[ArquivoDoDrive]:
        lido = ler_link(link)
        if lido is None:
            raise ErroDoDrive("o link não é de pasta nem de arquivo do Drive")
        tipo, item_id = lido
        if tipo == "pasta":
            return self.listar_pasta(item_id)
        item = self.info(item_id)
        return self.listar_pasta(item.id, nome=item.nome) if item.mime == MIME_PASTA else [item]

    def baixar(self, arquivo_id: str) -> bytes:
        return self._get(f"files/{_validar(arquivo_id)}", {"alt": "media"}).content

    def baixar_para(self, arquivo_id: str, destino: Path, *, tamanho: int | None = None, md5: str | None = None,
                    tentativas: int = 5, bloco: int = 4 * 1024 * 1024,
                    progresso: Callable[[int], None] | None = None, conexoes: int = 1) -> None:
        """Baixa o arquivo inteiro para o disco (o PC). Se a conexão cair no meio, continua de onde parou
        (Range). Confere tamanho e md5 do Drive no fim; arquivo corrompido é apagado.

        `conexoes` > 1: o arquivo é dividido em partes baixadas ao mesmo tempo (uma conexão só não usa o
        link todo). Vale para arquivo de tamanho conhecido com pelo menos SEGMENTO_MIN por parte; se o
        servidor ignorar o Range, cai sozinho no download numa conexão."""
        arquivo_id = _validar(arquivo_id)
        destino = Path(destino)
        destino.unlink(missing_ok=True)
        partes = min(int(conexoes), int(tamanho or 0) // SEGMENTO_MIN)
        baixado: int | None = None
        if partes > 1:
            try:
                baixado = self._baixar_em_partes(arquivo_id, destino, int(tamanho), partes, tentativas, progresso)
            except _SemFaixas:
                baixado = None
            except BaseException:
                destino.unlink(missing_ok=True)  # o arquivo já nasce do tamanho final: pela metade parece inteiro
                raise
        if baixado is None:
            destino.unlink(missing_ok=True)
            baixado = self._baixar_de_uma_vez(arquivo_id, destino, tentativas, bloco, progresso)
        if tamanho is not None and baixado != tamanho:
            destino.unlink(missing_ok=True)
            raise ErroDoDrive(f"o download parou em {baixado} de {tamanho} bytes")
        if md5:
            h = hashlib.md5()
            with open(destino, "rb") as f:
                while pedaco := f.read(bloco):
                    h.update(pedaco)
            if h.hexdigest() != md5:
                destino.unlink(missing_ok=True)
                raise ErroDoDrive("o arquivo baixado não bate com o md5 do Drive (corrompido no caminho)")

    def _baixar_em_partes(self, arquivo_id: str, destino: Path, tamanho: int, partes: int, tentativas: int,
                          progresso: Callable[[int], None] | None) -> int:
        """Uma thread e uma conexão por parte, cada uma gravando no seu pedaço do arquivo e retomando de
        onde parou se a conexão cair. Devolve os bytes gravados. O primeiro erro para todas as partes."""
        passo = -(-tamanho // partes)
        faixas = [(i, min(i + passo, tamanho)) for i in range(0, tamanho, passo)]
        with open(destino, "wb") as f:
            f.truncate(tamanho)
        feito = [0] * len(faixas)
        trava = threading.Lock()
        parar = threading.Event()
        erros: list[BaseException] = []

        def parte(n: int, ini: int, fim: int) -> None:
            with open(destino, "r+b") as f:
                for t in range(tentativas):
                    ultima = t == tentativas - 1
                    pos = ini + feito[n]
                    if pos >= fim or parar.is_set():
                        return
                    cab = {"Authorization": f"Bearer {self._token_de_acesso()}", "Range": f"bytes={pos}-{fim - 1}"}
                    try:
                        with self._http.stream("GET", f"{API}/files/{arquivo_id}",
                                               params={"alt": "media", "supportsAllDrives": "true"},
                                               headers=cab, timeout=TIMEOUT) as r:
                            if r.status_code == 401 and not ultima:
                                self._token = None
                                continue
                            if r.status_code in (403, 404):
                                raise SemAcesso("não existe, ou a conta autorizada no Google não tem acesso")
                            if r.status_code == 200:
                                raise _SemFaixas()
                            if r.status_code in STATUS_PASSAGEIRO and not ultima:
                                self._dormir(2 ** (t + 1))
                                continue
                            if r.status_code >= 400:
                                raise ErroDoDrive(f"o Drive respondeu {r.status_code}")
                            f.seek(pos)
                            for pedaco in r.iter_bytes():
                                if parar.is_set():
                                    return
                                pedaco = pedaco[:fim - (ini + feito[n])]  # nunca passa da própria faixa
                                f.write(pedaco)
                                with trava:
                                    feito[n] += len(pedaco)
                                    if progresso:
                                        progresso(sum(feito))
                    except httpx.TransportError as e:
                        if ultima:
                            raise ErroDoDrive(f"sem conexão com o Drive: {e}") from e
                        self._dormir(2 ** (t + 1))

        def proteger(n: int, ini: int, fim: int) -> None:
            try:
                parte(n, ini, fim)
            except BaseException as e:  # noqa: BLE001 - vai para quem chamou, na thread dele
                erros.append(e)
                parar.set()

        threads = [threading.Thread(target=proteger, args=(n, ini, fim), name=f"parte-{n}", daemon=True)
                   for n, (ini, fim) in enumerate(faixas)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if erros:
            sem_faixas = [e for e in erros if isinstance(e, _SemFaixas)]
            raise (sem_faixas or erros)[0]
        return sum(feito)

    def _baixar_de_uma_vez(self, arquivo_id: str, destino: Path, tentativas: int, bloco: int,
                           progresso: Callable[[int], None] | None) -> int:
        for n in range(tentativas):
            ultima = n == tentativas - 1
            feito = destino.stat().st_size if destino.exists() else 0
            cab = {"Authorization": f"Bearer {self._token_de_acesso()}"}
            if feito:
                cab["Range"] = f"bytes={feito}-"
            try:
                with self._http.stream("GET", f"{API}/files/{arquivo_id}",
                                       params={"alt": "media", "supportsAllDrives": "true"},
                                       headers=cab, timeout=TIMEOUT) as r:
                    if r.status_code == 401 and not ultima:
                        self._token = None
                        continue
                    if r.status_code in (403, 404):
                        raise SemAcesso("não existe, ou a conta autorizada no Google não tem acesso")
                    if r.status_code == 416 and feito:  # já tinha tudo
                        break
                    if r.status_code in STATUS_PASSAGEIRO and not ultima:
                        self._dormir(2 ** (n + 1))
                        continue
                    if r.status_code >= 400:
                        raise ErroDoDrive(f"o Drive respondeu {r.status_code}")
                    modo = "ab" if feito and r.status_code == 206 else "wb"  # 200: o Range foi ignorado
                    # iter_bytes() sem tamanho: grava o que chega; com tamanho, uma queda perderia o bloco acumulado
                    with open(destino, modo, buffering=bloco) as f:
                        gravado = feito if modo == "ab" else 0
                        for pedaco in r.iter_bytes():
                            f.write(pedaco)
                            gravado += len(pedaco)
                            if progresso:
                                progresso(gravado)
                break
            except httpx.TransportError as e:
                if ultima:
                    raise ErroDoDrive(f"sem conexão com o Drive: {e}") from e
                self._dormir(2 ** (n + 1))
        return destino.stat().st_size if destino.exists() else 0

    def baixar_trecho(self, arquivo_id: str, inicio: int, fim: int) -> bytes:
        """Bytes [inicio, fim) do arquivo."""
        r = self._get(f"files/{_validar(arquivo_id)}", {"alt": "media"},
                      headers={"Range": f"bytes={inicio}-{fim - 1}"})
        dados = r.content
        if r.status_code == 200 and len(dados) > fim - inicio:  # servidor ignorou o Range
            dados = dados[inicio:fim]
        if len(dados) != fim - inicio:
            raise ErroDoDrive(f"o Drive devolveu {len(dados)} bytes no trecho {inicio}-{fim}")
        return dados

    # --- Central de Reprovados (reprovados.py): listar com a pasta, buscar, copiar, mover ----------
    # Copiar e mover exigem a credencial com escopo `drive` (GOOGLE_DRIVE_ESCRITA_REFRESH_TOKEN); a de
    # leitura do upload responde 403 "insufficient scope", que vira ErroDoDrive com o motivo.

    def _enviar(self, metodo: str, caminho: str, params: dict, corpo: dict | None = None) -> dict:
        def fazer():
            cab = {"Authorization": f"Bearer {self._token_de_acesso()}"}
            return self._http.request(metodo, f"{API}/{caminho}", params={**params, "supportsAllDrives": "true"},
                                      json=corpo, headers=cab, timeout=TIMEOUT)
        try:
            r = com_tentativas(fazer, dormir=self._dormir)
            if r.status_code == 401:
                self._token = None
                r = com_tentativas(fazer, dormir=self._dormir)
        except httpx.TransportError as e:
            raise ErroDoDrive(f"sem conexão com o Drive: {e}") from e
        if r.status_code == 403 and ("insufficient" in r.text.lower() or "scope" in r.text.lower()):
            raise ErroDoDrive("a credencial do Google não tem permissão de escrita no Drive (escopo drive)")
        if r.status_code in (403, 404):
            # O motivo do Google vai junto: 'cannotAddParent' (23/11/2026) era a conta enxergar a Central só
            # pelo link aberto, sem ser editora explícita, e sem ele o log só dizia 'não pode alterar'.
            raise SemAcesso(f"não existe, ou a conta autorizada no Google não pode alterar ({_motivo(r)})")
        if r.status_code >= 400:
            raise ErroDoDrive(f"o Drive respondeu {r.status_code}: {r.text[:200]}")
        return r.json() if r.content else {}

    def filhos(self, pasta_id: str) -> list[dict]:
        """Itens diretos da pasta (arquivos e subpastas), como vêm do Drive: id, name, mimeType, md5Checksum."""
        pasta_id = _validar(pasta_id)
        itens: list[dict] = []
        token: str | None = None
        while True:
            params = {"q": f"'{pasta_id}' in parents and trashed = false", "pageSize": "1000",
                      "fields": "nextPageToken,files(id,name,mimeType,md5Checksum)",
                      "includeItemsFromAllDrives": "true"}
            if token:
                params["pageToken"] = token
            corpo = self._get("files", params).json()
            itens += corpo.get("files") or []
            token = corpo.get("nextPageToken")
            if not token:
                return itens

    def buscar_por_nome(self, prefixo: str, limite: int = 20) -> list[dict]:
        """Arquivos (não pastas) cujo nome começa com `prefixo` (o `contains` do Drive casa prefixo de nome),
        mais recentes primeiro: id, name, md5Checksum, parents, modifiedTime."""
        termo = (prefixo or "").strip().replace("\\", "\\\\").replace("'", "\\'")
        if not termo:
            return []
        params = {"q": f"name contains '{termo}' and trashed = false and mimeType != '{MIME_PASTA}'",
                  "fields": "files(id,name,md5Checksum,parents,modifiedTime)", "pageSize": str(limite),
                  "orderBy": "modifiedTime desc", "includeItemsFromAllDrives": "true", "corpora": "allDrives"}
        return self._get("files", params).json().get("files") or []

    def copiar(self, arquivo_id: str, destino_id: str, nome: str | None = None) -> str:
        """Cópia feita no próprio Drive (nada é baixado). Devolve o id da cópia."""
        corpo: dict = {"parents": [_validar(destino_id)]}
        if nome:
            corpo["name"] = nome
        return str(self._enviar("POST", f"files/{_validar(arquivo_id)}/copy", {"fields": "id"}, corpo)["id"])

    def mover(self, arquivo_id: str, de_id: str, para_id: str) -> None:
        self._enviar("PATCH", f"files/{_validar(arquivo_id)}",
                     {"addParents": _validar(para_id), "removeParents": _validar(de_id), "fields": "id"}, {})


def _motivo(r: httpx.Response) -> str:
    """'403 cannotAddParent: Increasing the number of parents is not allowed', ou o começo do corpo."""
    try:
        erro = (r.json() or {}).get("error") or {}
        razao = ((erro.get("errors") or [{}])[0] or {}).get("reason")
        return f"{r.status_code} {razao}: {erro.get('message')}" if razao else f"{r.status_code}: {erro.get('message')}"
    except (ValueError, AttributeError, IndexError):
        return f"{r.status_code}: {r.text[:150]}"


def _validar(item_id: str) -> str:
    """O id entra dentro do `q` ('<id>' in parents): nunca pode fechar a aspa."""
    v = (item_id or "").strip()
    if not ID.match(v):
        raise ErroDoDrive(f"id do Drive inválido: {item_id!r}")
    return v
