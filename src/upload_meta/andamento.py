"""O que o PC está fazendo agora, e a tela que mostra isso (o painel).

O Executor (local.py) avisa cada mudança: fase do arquivo e bytes feitos. Daqui saem a porcentagem,
a velocidade (média dos últimos segundos) e o tempo estimado.

O servidor escuta só em 127.0.0.1 (ninguém de fora do PC enxerga):

    GET  /            a tela (painel_web/: vai junto com o serviço, então atualiza junto com ele;
                      o app da bandeja, painel/, é só a janela que abre esta página)
    GET  /estado      o estado em JSON
    POST /config      {"modo": "todos" | "fila", "por_vez": N}: a única coisa que a tela muda

Uma página aberta no navegador do PC não consegue mexer no serviço: o POST exige JSON (o navegador
pede permissão antes e não recebe), a origem tem de ser a própria tela e o `Host` tem de ser
127.0.0.1/localhost (outro nome apontado para cá é recusado).
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)

WEB = Path(__file__).parent / "painel_web"
ARQUIVOS_WEB = {"/": ("index.html", "text/html; charset=utf-8"),
                "/renderer.js": ("renderer.js", "text/javascript; charset=utf-8"),
                "/style.css": ("style.css", "text/css; charset=utf-8")}
CSP = "default-src 'self'; script-src 'self'; style-src 'self'; connect-src 'self'; frame-ancestors 'none'"
MAX_CONFIG = 4096
MAX_DESCARTE = 64 * 1024  # corpo de um pedido recusado que ainda vale a pena ler antes de responder

JANELA_VELOCIDADE_S = 6.0
HISTORICO = 40
# fase -> texto curto (o painel também usa a chave para a cor)
FASES = {"fila": "Na fila do PC", "espaco": "Esperando espaço no disco", "baixando": "Baixando do Drive",
         "enviando": "Enviando para a Meta", "processando": "Meta processando o vídeo",
         "subiu": "Na biblioteca", "ja_estava": "Já estava na biblioteca", "processando_fim": "Subiu (Meta ainda processando)",
         "falha": "Falhou"}


@dataclass
class Andamento:
    job_id: int
    nome: str
    conta: str
    tipo: str
    tamanho: int
    autor: str | None
    pedido_em: float | None
    origem: str | None
    comecou_em: float
    fase: str = "fila"
    fase_desde: float = 0.0
    feito: int = 0
    total: int = 0
    velocidade: float = 0.0  # bytes/s
    baixou_s: float | None = None
    enviou_s: float | None = None
    terminou_em: float | None = None
    detalhe: str | None = None
    _amostras: deque = field(default_factory=lambda: deque(maxlen=200), repr=False)

    def json(self, agora: float) -> dict:
        pct = (self.feito / self.total * 100) if self.total else None
        resta = (self.total - self.feito) / self.velocidade if self.velocidade > 0 and self.total else None
        return {"id": self.job_id, "nome": self.nome, "conta": self.conta, "tipo": self.tipo,
                "tamanho": self.tamanho, "autor": self.autor, "pedido_em": self.pedido_em, "origem": self.origem,
                "comecou_em": self.comecou_em, "fase": self.fase, "fase_texto": FASES.get(self.fase, self.fase),
                "fase_ha_s": round(agora - self.fase_desde, 1), "feito": self.feito, "total": self.total,
                "porcentagem": round(pct, 1) if pct is not None else None,
                "velocidade": round(self.velocidade), "resta_s": round(resta) if resta is not None else None,
                "baixou_s": self.baixou_s, "enviou_s": self.enviou_s, "terminou_em": self.terminou_em,
                "detalhe": self.detalhe}


class Painel:
    def __init__(self, *, relogio: Callable[[], float] = time.time):
        self._agora = relogio
        self._trava = threading.Lock()
        self._ativos: dict[int, Andamento] = {}
        self._feitos: deque[Andamento] = deque(maxlen=HISTORICO)
        self.no_ar_desde = relogio()
        self.contadores = {"subiram": 0, "ja_estavam": 0, "falharam": 0, "cancelados": 0, "bytes": 0}
        # Limpeza de disco: as últimas passadas (ao iniciar / automática) e o que cada arquivo liberou ao terminar.
        self._limpezas: deque[dict] = deque(maxlen=10)
        self.apagados = {"arquivos": 0, "bytes": 0}
        self.vps_ok: bool | None = None
        self.vps_visto_em: float | None = None
        self.extra: Callable[[], dict] = lambda: {}

    # --- avisos do Executor -----------------------------------------------------------

    def comecou(self, job: dict) -> None:
        agora = self._agora()
        pedido = job.get("pedido") or {}
        a = Andamento(int(job["id"]), job.get("nome") or "?", job.get("conta") or "?", job.get("tipo") or "?",
                      int(job.get("tamanho") or 0), pedido.get("autor"), pedido.get("em"), pedido.get("origem"),
                      comecou_em=agora, fase_desde=agora)
        with self._trava:
            self._ativos[a.job_id] = a

    def fase(self, job_id: int, fase: str, total: int | None = None) -> None:
        agora = self._agora()
        with self._trava:
            a = self._ativos.get(int(job_id))
            if a is None:
                return
            duracao = agora - a.fase_desde
            if a.fase == "baixando":
                a.baixou_s = round(duracao, 1)
                self.contadores["bytes"] += a.feito
            elif a.fase == "enviando":
                a.enviou_s = round(duracao, 1)
            a.fase, a.fase_desde, a.feito, a.velocidade = fase, agora, 0, 0.0
            a.total = int(total if total is not None else a.tamanho)
            a._amostras.clear()
            a._amostras.append((agora, 0))

    def progresso(self, job_id: int, feito: int) -> None:
        agora = self._agora()
        with self._trava:
            a = self._ativos.get(int(job_id))
            if a is None:
                return
            a.feito = int(feito)
            a._amostras.append((agora, a.feito))
            while len(a._amostras) > 2 and agora - a._amostras[0][0] > JANELA_VELOCIDADE_S:
                a._amostras.popleft()
            t0, b0 = a._amostras[0]
            if agora - t0 >= 0.5:
                a.velocidade = (a.feito - b0) / (agora - t0)

    def terminou(self, job_id: int, desfecho: str, detalhe: str | None = None) -> None:
        """desfecho: 'subiu' | 'processando' | 'ja_estava' | 'falha' | 'cancelado'."""
        with self._trava:
            a = self._ativos.pop(int(job_id), None)
            if a is None:
                return
            if a.fase == "enviando":
                a.enviou_s = round(self._agora() - a.fase_desde, 1)
            a.fase = {"processando": "processando_fim"}.get(desfecho, desfecho)
            a.feito, a.velocidade, a.detalhe, a.terminou_em = a.total, 0.0, detalhe, self._agora()
            chave = {"subiu": "subiram", "processando": "subiram", "ja_estava": "ja_estavam",
                     "cancelado": "cancelados"}.get(desfecho, "falharam")
            self.contadores[chave] += 1
            self._feitos.appendleft(a)

    def limpeza(self, tipo: str, arquivos: int, liberado: int) -> None:
        with self._trava:
            self._limpezas.appendleft({"em": self._agora(), "tipo": tipo, "arquivos": int(arquivos),
                                       "bytes": int(liberado)})

    def apagado(self, liberado: int) -> None:
        """Arquivo apagado logo depois de subir (ou falhar)."""
        if liberado <= 0:
            return
        with self._trava:
            self.apagados["arquivos"] += 1
            self.apagados["bytes"] += int(liberado)

    def vps(self, ok: bool) -> None:
        self.vps_ok = ok
        if ok:
            self.vps_visto_em = self._agora()

    # --- leitura ------------------------------------------------------------------------

    def estado(self) -> dict:
        agora = self._agora()
        with self._trava:
            ativos = sorted(self._ativos.values(), key=lambda a: a.comecou_em)
            # o quanto do link está em uso agora: a soma dos arquivos em cada sentido
            velocidade = {fase: round(sum(a.velocidade for a in ativos if a.fase == fase))
                          for fase in ("baixando", "enviando")}
            saida = {"agora": agora, "no_ar_desde": self.no_ar_desde, "vps_ok": self.vps_ok,
                     "vps_visto_em": self.vps_visto_em, "contadores": dict(self.contadores),
                     "velocidade": velocidade,
                     "ativos": [a.json(agora) for a in ativos], "recentes": [a.json(agora) for a in self._feitos],
                     "limpezas": list(self._limpezas), "apagados": dict(self.apagados)}
        try:
            saida.update(self.extra())
        except Exception as e:  # noqa: BLE001 - o painel nunca derruba nada
            saida["extra_erro"] = str(e)
        return saida


def iniciar_servidor(painel: Painel, porta: int, *,
                     configurar: Callable[[dict], dict] | None = None) -> ThreadingHTTPServer | None:
    """`configurar`: recebe o corpo do POST /config e devolve a resposta; ValueError vira 400."""
    class Tratador(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _origens(self) -> tuple[str, ...]:
            porta_real = self.server.server_address[1]
            return f"127.0.0.1:{porta_real}", f"localhost:{porta_real}"

        def _responder(self, status: int, dados: bytes, tipo: str, **cabecalhos: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(dados)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for nome, valor in cabecalhos.items():
                self.send_header(nome.replace("_", "-"), valor)
            self.end_headers()
            self.wfile.write(dados)

        def _json(self, status: int, corpo: dict) -> None:
            self._responder(status, json.dumps(corpo, ensure_ascii=False).encode(), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            return (self.headers.get("Host") or "").strip().lower() in self._origens()

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"erro": "só por 127.0.0.1"})
            caminho = self.path.split("?", 1)[0]
            if caminho == "/estado":
                return self._json(200, painel.estado())
            if caminho in ARQUIVOS_WEB:
                nome, tipo = ARQUIVOS_WEB[caminho]
                try:
                    dados = (WEB / nome).read_bytes()
                except OSError:
                    return self._json(404, {"erro": "tela não encontrada"})
                return self._responder(200, dados, tipo, Content_Security_Policy=CSP)
            self._json(404, {"erro": "rota desconhecida"})

        def do_POST(self):
            try:
                try:
                    tamanho = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    tamanho = -1
                # o corpo é lido antes de recusar: fechar com bytes por ler faz o Windows derrubar a conexão
                # e quem pediu fica sem a resposta. Só até um limite, para ninguém encher a memória.
                bruto = self.rfile.read(tamanho) if 0 < tamanho <= MAX_DESCARTE else b""
                if not self._host_ok():
                    return self._json(403, {"erro": "só por 127.0.0.1"})
                origem = self.headers.get("Origin")
                if origem is not None and origem.lower() not in tuple(f"http://{o}" for o in self._origens()):
                    return self._json(403, {"erro": "origem recusada"})
                if self.path.split("?", 1)[0] != "/config" or configurar is None:
                    return self._json(404, {"erro": "rota desconhecida"})
                if not (self.headers.get("Content-Type") or "").lower().startswith("application/json"):
                    return self._json(415, {"erro": "mande application/json"})
                if not 0 < tamanho <= MAX_CONFIG:
                    return self._json(413, {"erro": "corpo vazio ou grande demais"})
                try:
                    corpo = json.loads(bruto)
                    resposta = configurar(corpo)
                except ValueError as e:  # JSON inválido ou pedido que não serve
                    return self._json(400, {"erro": str(e)})
                self._json(200, resposta)
            except Exception as e:  # noqa: BLE001 - o painel nunca derruba nada
                log.warning("painel: POST %s falhou: %s", self.path, e)
                self._json(500, {"erro": type(e).__name__})

    try:
        srv = ThreadingHTTPServer(("127.0.0.1", porta), Tratador)
    except OSError as e:
        log.warning("painel: porta %d ocupada (%s); o serviço segue sem painel", porta, e)
        return None
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="painel", daemon=True).start()
    log.info("painel em http://127.0.0.1:%d/estado", porta)
    return srv
