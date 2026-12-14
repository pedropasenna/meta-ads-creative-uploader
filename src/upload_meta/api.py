"""API que o PC usa para pegar e devolver jobs (modo UPLOAD_EXECUTOR=pc). Só a biblioteca padrão.

Atrás do Caddy da VPS (HTTPS). Toda rota, menos /saude, exige `Authorization: Bearer <UPLOAD_API_TOKEN>`.

    GET  /saude                                                    -> {"ok": true}
    GET  /v1/versao                                                -> {"versao", "sha256", "tamanho", "versao_pc"}
                       (versao_pc: só o código que o PC roda; deploy que muda só a VPS não mexe no PC)
    GET  /v1/pacote                                                -> o zip do código desta VPS
                       (atualização automática do PC, ver versao.py e atualizacao.py; 404 se a VPS
                       não tiver o código-fonte à mão)
    POST /v1/pegar     {"pc", "quantos", "livre_gb"?, "ativos"?, "versao"?, "limite"?} -> {"jobs": [...]}
                       (limite: quantos arquivos o PC sobe ao mesmo tempo, para o batimento)
    POST /v1/soltar    {"pc"}                                      -> {"devolvidos": n}
                       (o PC acabou de ligar: o que estava com ele volta para a fila na hora)
    POST /v1/renovar   {"pc", "ids": [...]}                        -> {"perdidos": [...], "cancelados": [...]}
                       (cancelados: os perdidos que foram cancelados na tela; o PC larga o arquivo)
    POST /v1/enviado   {"pc", "id", "meta_id"}                     -> {"ok": bool}
    POST /v1/concluir  {"pc", "id", "desfecho", "meta_id"?, "etapa"?, "detalhe"?} -> {"ok": bool}

A VPS nunca chama o PC: o PC pergunta (ele está atrás de NAT).
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import versao
from .fila import Fila

log = logging.getLogger(__name__)
MAX_CORPO = 1024 * 1024
MAX_POR_PEGADA = 48


class _Recusa(Exception):
    def __init__(self, status: int, mensagem: str):
        super().__init__(mensagem)
        self.status = status


def _pc(corpo: dict) -> str:
    pc = str(corpo.get("pc") or "").strip()[:80]
    if not pc:
        raise _Recusa(400, "faltou 'pc'")
    return pc


def atender(fila: Fila, rota: str, corpo: dict) -> dict:
    """A lógica das rotas, sem HTTP (testável direto)."""
    pc = _pc(corpo)
    if rota == "/v1/pegar":
        info = {"livre_gb": corpo.get("livre_gb"), "ativos": corpo.get("ativos")}
        if corpo.get("versao"):  # PC antigo não manda
            info["versao"] = str(corpo["versao"])[:40]
        if isinstance(corpo.get("limite"), int):
            info["limite"] = corpo["limite"]
        fila.visto(pc, **info)
        quantos = min(MAX_POR_PEGADA, max(0, int(corpo.get("quantos") or 0)))
        return {"jobs": fila.pegar(pc, quantos)}
    fila.visto(pc)
    if rota == "/v1/soltar":
        return {"devolvidos": fila.soltar(pc)}
    if rota == "/v1/renovar":
        perdidos = fila.renovar(pc, [int(i) for i in corpo.get("ids") or []])
        return {"perdidos": perdidos, "cancelados": fila.cancelados(perdidos)}
    if rota == "/v1/enviado":
        if not corpo.get("meta_id"):
            raise _Recusa(400, "faltou 'meta_id'")
        return {"ok": fila.enviado(pc, int(corpo["id"]), str(corpo["meta_id"]))}
    if rota == "/v1/concluir":
        try:
            ok = fila.concluir(pc, int(corpo["id"]), str(corpo.get("desfecho")), meta_id=corpo.get("meta_id"),
                               etapa=corpo.get("etapa"), detalhe=corpo.get("detalhe"))
        except ValueError as e:
            raise _Recusa(400, str(e)) from e
        return {"ok": ok}
    raise _Recusa(404, "rota desconhecida")


def criar_servidor(fila: Fila, token: str, porta: int, host: str = "0.0.0.0") -> ThreadingHTTPServer:
    if len(token) < 24:
        raise ValueError("UPLOAD_API_TOKEN curto demais (use 32+ caracteres aleatórios)")
    esperado = f"Bearer {token}".encode()

    class Tratador(BaseHTTPRequestHandler):
        server_version = "upload-meta"
        sys_version = ""

        def log_message(self, fmt, *args):  # o access log do Caddy já existe; aqui só o que falha
            pass

        def _responder(self, status: int, corpo: dict) -> None:
            dados = json.dumps(corpo, ensure_ascii=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(dados)))
            self.end_headers()
            self.wfile.write(dados)

        def _autorizar(self) -> None:
            recebido = (self.headers.get("Authorization") or "").encode()
            if not hmac.compare_digest(recebido, esperado):
                log.warning("API: pedido sem token válido de %s", self.headers.get("X-Forwarded-For") or
                            self.client_address[0])
                raise _Recusa(401, "token inválido")

        def _descartar(self) -> None:
            """Lê (até um limite) o corpo de um pedido recusado: fechar a conexão com bytes por ler faz o
            sistema derrubá-la, e quem pediu fica sem saber o motivo da recusa."""
            try:
                tamanho = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                return
            if 0 < tamanho <= 64 * 1024:
                self.rfile.read(tamanho)

        def do_GET(self):
            if self.path == "/saude":
                return self._responder(200, {"ok": True})
            try:
                if self.path not in ("/v1/versao", "/v1/pacote"):
                    raise _Recusa(404, "rota desconhecida")
                self._autorizar()
                pacote = versao.pacote_local()
                if pacote is None:
                    raise _Recusa(404, "esta VPS não tem o código para entregar")
                if self.path == "/v1/versao":
                    return self._responder(200, {"versao": pacote.versao, "sha256": pacote.sha256,
                                                 "tamanho": len(pacote.dados), "versao_pc": pacote.versao_pc})
                self.send_response(200)
                self.send_header("Content-Type", "application/zip")
                self.send_header("Content-Length", str(len(pacote.dados)))
                self.end_headers()
                self.wfile.write(pacote.dados)
            except _Recusa as e:
                self._responder(e.status, {"erro": str(e)})
            except Exception as e:  # noqa: BLE001 - o servidor não pode cair por um pedido
                log.exception("API: erro em %s", self.path)
                self._responder(500, {"erro": f"{type(e).__name__}"})

        def do_POST(self):
            lido = False
            try:
                self._autorizar()
                tamanho = int(self.headers.get("Content-Length") or 0)
                if tamanho > MAX_CORPO:
                    raise _Recusa(413, "corpo grande demais")
                bruto = self.rfile.read(tamanho)
                lido = True
                try:
                    corpo = json.loads(bruto or b"{}")
                except ValueError:
                    raise _Recusa(400, "JSON inválido") from None
                if not isinstance(corpo, dict):
                    raise _Recusa(400, "o corpo tem de ser um objeto JSON")
                self._responder(200, atender(fila, self.path, corpo))
            except _Recusa as e:
                if not lido:
                    self._descartar()
                self._responder(e.status, {"erro": str(e)})
            except Exception as e:  # noqa: BLE001 - o servidor não pode cair por um pedido
                log.exception("API: erro em %s", self.path)
                self._responder(500, {"erro": f"{type(e).__name__}"})

    servidor = ThreadingHTTPServer((host, porta), Tratador)
    servidor.daemon_threads = True
    return servidor


def iniciar(fila: Fila, token: str, porta: int) -> ThreadingHTTPServer:
    servidor = criar_servidor(fila, token, porta)
    threading.Thread(target=servidor.serve_forever, name="api", daemon=True).start()
    log.info("API do PC ouvindo na porta %d", porta)
    return servidor
