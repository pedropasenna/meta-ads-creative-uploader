"""O serviço da VPS: pega os pedidos /criativos gravados pelo whatsapp-webhook, sobe e responde no grupo.

    python -m upload_meta.servico

Um pedido por vez (replicas: 1). Ao subir, retoma na hora o pedido que ficou
'processando' (o deploy derrubou o processo no meio): com uma réplica só e
deploy stop-first, ninguém mais pode estar com ele. Depois disso, só retoma um
'processando' parado há mais de 3 h (o padrão da RPC).

Reprocessar é seguro: o que já subiu está em `enviados` e é pulado.

Arquivo sem conta definida (sem idioma no nome, ou idioma sem conta) vira pendência no
Supabase; quando alguém escolhe a conta na aba "Upload Meta" do clickup, este mesmo laço
sobe o arquivo (pedidos novos têm preferência). O resultado fica só na tela, sem mensagem no grupo.

Cancelamento na tela: pedido pendente o próprio banco fecha. Pedido 'processando' com cancelamento
pedido é fechado aqui como 'cancelado' (reação 🚫). Neste modo o pedido é atendido de uma vez, então
o que chega aqui é um pedido que ninguém está atendendo; no modo PC (coordenador.py) o lote para.
"""

from __future__ import annotations

import logging
import os
import signal
import socket
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from .anuncios import Agenda
from .comando import PedidoDeUpload, ler_comando
from .compliance import Registro
from .config import Config, ConfigInvalida
from .meta import Meta
from .processador import Processador
from .supabase import ErroDoSupabase, Pedido, PendenciaDecidida, Supabase

log = logging.getLogger("upload_meta.servico")

MAX_TENTATIVAS = 3
ARQUIVO_VIVO = Path("/tmp/upload-meta-vivo")
BATIMENTO_S = 30
# A cada quantos batimentos avisar o Supabase (tela "Upload Meta" do clickup): 2 x 30 s = 1 min.
BATIMENTOS_POR_AVISO = 2


TEXTO_CANCELADO = "Cancelado na tela antes de subir."


def texto_desistiu(tentativas: int) -> str:
    return (f"Não consegui terminar este pedido em {tentativas - 1} tentativas (o serviço reiniciou no meio). "
            "O que já tinha subido está salvo. Mande o link de novo para tentar o resto.")


class Servico:
    def __init__(self, proc: Processador, supa: Supabase, *, intervalo_s: float,
                 dormir: Callable[[float], None] = time.sleep, anuncios: Agenda | None = None):
        self.proc = proc
        self.supa = supa
        self.anuncios = anuncios  # varredura de anúncios (compliance); None = desligada
        self.intervalo_s = intervalo_s
        self._dormir = dormir
        self._retomar_agora = True
        self._retomar_pendencia = True
        self._avisou_sem_cancelamento = False
        self.parar = False

    def uma_vez(self) -> bool:
        """Atende um pedido ou, sem pedido, um arquivo com a conta decidida na tela. False se não havia nada."""
        return self._um_pedido() or self._uma_pendencia() or self._cancelar_pedidos()

    # --- cancelamento na tela -------------------------------------------------------

    def _pedidos_a_cancelar(self) -> list[str]:
        """Falha aqui (ex.: a migration do cancelamento ainda não está no banco) nunca trava o resto."""
        try:
            ids = self.supa.cancelamentos()
        except ErroDoSupabase as e:
            if not self._avisou_sem_cancelamento:
                log.warning("cancelamentos: %s", e)
            self._avisou_sem_cancelamento = True
            return []
        self._avisou_sem_cancelamento = False
        return ids

    def _cancelar_pedidos(self) -> bool:
        ids = self._pedidos_a_cancelar()
        for pid in ids:
            self._fechar_cancelado(pid)
        return bool(ids)

    def _fechar_cancelado(self, pedido_id: str) -> None:
        log.info("pedido %s cancelado na tela", pedido_id)
        self.supa.concluir(pedido_id, "cancelado", TEXTO_CANCELADO)

    def _um_pedido(self) -> bool:
        if self._retomar_agora:
            pedido = self.supa.reivindicar(abandono="0 seconds")
            self._retomar_agora = False
        else:
            pedido = self.supa.reivindicar()
        if pedido is None:
            return False
        log.info("pedido %s (tentativa %d): %s", pedido.id, pedido.tentativas, pedido.texto[:200])
        if pedido.tentativas > MAX_TENTATIVAS:
            self.supa.concluir(pedido.id, "erro", texto_desistiu(pedido.tentativas),
                               {"tipo": "desistiu", "tentativas": pedido.tentativas - 1})
            return True
        with self.proc.com_registro(Registro(self.supa, pedido.id)):  # compliance: um lote por arquivo/etapa
            status, resposta, resultado, pendencias = self._atender(pedido)
        if pendencias:  # antes de concluir: se cair aqui, o pedido é retomado e registra de novo
            novas = self.supa.registrar_pendencias(pedido.id, pendencias)
            log.info("pedido %s: %d arquivo(s) esperando decisão de conta (%d novos)", pedido.id, len(pendencias), novas)
        fila = self.supa.concluir(pedido.id, status, resposta, resultado)
        log.info("pedido %s %s; resposta na fila %s", pedido.id, status, fila)
        return True

    def _uma_pendencia(self) -> bool:
        abandono = "0 seconds" if self._retomar_pendencia else None
        self._retomar_pendencia = False
        p = self.supa.reivindicar_pendencia(abandono=abandono)
        if p is None:
            return False
        log.info("decisão da tela: %s -> %s (tentativa %d)", p.nome, p.conta, p.tentativas)
        if p.tentativas > MAX_TENTATIVAS:
            self.supa.concluir_pendencia(p.id, "erro", f"Desisti depois de {p.tentativas - 1} tentativas (o serviço "
                                                       "reiniciou no meio). Escolha a conta de novo.")
            return True
        status, detalhe = self._subir_pendencia(p)
        self.supa.concluir_pendencia(p.id, status, detalhe)
        log.info("decisão da tela: %s %s %s", p.nome, status, detalhe or "")
        return True

    def _subir_pendencia(self, p: PendenciaDecidida) -> tuple[str, str | None]:
        try:
            # pedido_id None: o item leva a pendencia_id e o banco acha o pedido
            with self.proc.com_registro(Registro(self.supa, None, pendencia_id=p.id)):
                return self.proc.subir_decidido(p.conta, p.arquivo_drive_id, p.link_pasta, mensagem_id=p.mensagem_id)
        except Exception as e:  # noqa: BLE001 - a pendência tem de ser fechada de qualquer jeito
            log.exception("pendência %s falhou", p.id)
            return "erro", f"Erro interno: {type(e).__name__}: {e}"[:500]

    def _atender(self, pedido: Pedido) -> tuple[str, str | None, dict | None, tuple[dict, ...]]:
        try:
            atendimento = self.proc.atender(pedido.texto, mensagem_id=pedido.mensagem_id)
        except Exception as e:  # noqa: BLE001 - o pedido tem de ser fechado e respondido de qualquer jeito
            log.exception("pedido %s falhou", pedido.id)
            comando = ler_comando(pedido.texto)
            links = comando.links if isinstance(comando, PedidoDeUpload) and comando.links else ["(sem link)"]
            for link in links:
                self.proc.banco.registrar_erro(link_pasta=link, etapa="interno", detalhe=f"{type(e).__name__}: {e}",
                                               mensagem_id=pedido.mensagem_id)
            return ("erro", f"Falha interna no upload ({type(e).__name__}). Ficou registrado; veja /criativos erros.",
                    {"tipo": "interno", "detalhe": f"{type(e).__name__}: {e}"[:500]}, ())
        # texto None: o webhook achou /criativos e o leitor daqui não. Fecha sem responder no grupo.
        return "concluido", atendimento.texto, atendimento.resultado, atendimento.pendencias

    def rodar(self) -> None:
        while not self.parar:
            try:
                trabalhou = self.uma_vez()
            except ErroDoSupabase as e:
                log.error("%s", e)
                trabalhou = False
            self._varrer_anuncios()
            if not trabalhou and not self.parar:
                self._dormir(self.intervalo_s)

    def _varrer_anuncios(self) -> None:
        """Entre uma passada e outra, no mesmo fio: só quando a Agenda diz que é hora, com teto de páginas
        por volta (anuncios.py), então um pedido espera no máximo uma volta curta. Nunca derruba o laço."""
        if self.anuncios is None or self.parar:
            return
        try:
            self.anuncios.rodar_se_for_hora()
        except Exception:  # noqa: BLE001
            log.exception("varredura de anúncios falhou")


def _varredura(parar: threading.Event, agenda: Agenda, espera_s: float = 5) -> None:
    """Thread da varredura de anúncios: pergunta à Agenda se é hora. Nunca derruba o serviço."""
    while not parar.is_set():
        try:
            agenda.rodar_se_for_hora()
        except Exception:  # noqa: BLE001
            log.exception("varredura de anúncios falhou")
        parar.wait(espera_s)


def _batimento(parar: threading.Event, avisar: Callable[[], None] | None = None) -> None:
    """Prova de vida em thread própria (um pedido grande leva horas): o arquivo para o healthcheck
    e, a cada minuto, `avisar` (o Supabase, para a tela do clickup). Falha no aviso só vira log,
    uma vez por queda: o healthcheck não depende da rede."""
    batida, avisando = 0, True
    while not parar.is_set():
        try:
            ARQUIVO_VIVO.touch()
        except OSError:
            pass
        if avisar and batida % BATIMENTOS_POR_AVISO == 0:
            try:
                avisar()
                if not avisando:
                    log.info("batimento no Supabase voltou")
                avisando = True
            except Exception as e:  # noqa: BLE001 - nunca derrubar a thread do healthcheck
                if avisando:
                    log.warning("batimento no Supabase falhou: %s", e)
                avisando = False
        batida += 1
        parar.wait(BATIMENTO_S)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # O httpx loga a URL inteira, e a da Meta leva o access_token (no paging.next também).
    logging.getLogger("httpx").setLevel(logging.WARNING)
    try:
        cfg = Config.do_ambiente()
    except ConfigInvalida as e:
        log.error("configuração: %s", e)
        return 2
    if not cfg.supabase_url or not cfg.supabase_chave:
        log.error("configuração: faltam SUPABASE_URL e/ou SUPABASE_SERVICE_ROLE_KEY")
        return 2

    fim = threading.Event()
    no_ar_desde = datetime.now(timezone.utc).isoformat()
    # Cliente próprio: a thread do batimento não disputa conexão com o pedido em andamento.
    supa_batimento = Supabase(httpx.Client(), cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep)
    fila = None

    def avisar() -> None:
        host = socket.gethostname()
        foto = None
        if fila is not None:
            from .coordenador import descrever_pcs
            host = f"{host} · {descrever_pcs(fila)}"
            if cfg.executor == "pc":
                try:  # posição e previsão de cada pedido para as telas (Fila.foto)
                    foto = fila.foto()
                except Exception:  # noqa: BLE001 - a foto nunca derruba o batimento
                    log.warning("batimento: não montei a foto da fila", exc_info=True)
        supa_batimento.batimento(no_ar_desde, cfg.contas.nomes(), host, fila=foto)
    with httpx.Client() as http:
        proc = Processador.montar(cfg, http)
        supa = Supabase(http, cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep)
        if cfg.api_token:
            # A API sobe mesmo no modo 'vps': o PC já conecta e se testa antes da virada para 'pc'.
            from . import api
            from .fila import Fila
            fila = Fila(proc.banco)
            api.iniciar(fila, cfg.api_token, cfg.api_porta)
        # Varredura de anúncios (compliance): em thread própria, com clientes próprios. No mesmo fio do
        # laço, cada volta (10 páginas da Meta, ~90 s em 18/11/2026) segurava os pedidos de /criativos.
        http_anuncios = httpx.Client()
        anuncios = Agenda(Meta(http_anuncios, cfg.meta_token, versao=cfg.meta_versao),
                          Supabase(http_anuncios, cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep),
                          cfg.contas.por_nome, cfg.anuncios_intervalo_s, banco=proc.banco)
        if cfg.executor == "pc":
            from .coordenador import Coordenador
            servico = Coordenador(proc, supa, fila, intervalo_s=cfg.intervalo_s)
        else:
            servico = Servico(proc, supa, intervalo_s=cfg.intervalo_s)
        if anuncios.ligada:
            threading.Thread(target=_varredura, args=(fim, anuncios), daemon=True, name="anuncios").start()
        else:
            log.info("varredura de anúncios desligada (ANUNCIOS_INTERVALO_S=0)")
        # Funil da Central de Reprovados no Drive (reprovados.py): thread e cliente próprios; sem a
        # configuração dele, só um aviso no log.
        from . import reprovados
        funil = reprovados.montar(cfg, dict(os.environ), httpx.Client())
        if funil is not None:
            threading.Thread(target=_varredura, args=(fim, funil), daemon=True, name="reprovados").start()
        # Triagem de reprovados antes da subida (triagem.py): o índice é montado em thread própria; o
        # pedido só lê o último pronto.
        from . import triagem
        triar = triagem.montar(cfg, dict(os.environ), httpx.Client())
        if triar is not None:
            proc.triagem = triar
            threading.Thread(target=_varredura, args=(fim, triar), daemon=True, name="triagem").start()
        # Testes tstauto (tstauto.py): travas, pausas e propostas de bid, em thread própria.
        from . import tstauto
        testes = tstauto.montar(cfg, dict(os.environ), httpx.Client())
        if testes is not None:
            threading.Thread(target=_varredura, args=(fim, testes, 15), daemon=True, name="tstauto").start()
        # Subida automática agendada tstauto V2 (tstauto_subida.py): thread e cliente HTTP próprios.
        from . import tstauto_subida
        http_subida = httpx.Client()
        subida = tstauto_subida.montar(
            cfg, dict(os.environ), http_subida, proc.banco, triar,
            Supabase(http_subida, cfg.supabase_url, cfg.supabase_chave, dormir=time.sleep),
        )
        if subida is not None:
            threading.Thread(target=_varredura, args=(fim, subida, 15), daemon=True, name="tstauto-subida").start()
        threading.Thread(target=_batimento, args=(fim, avisar), daemon=True).start()

        def encerrar(*_):
            # Entre pedidos, sai na hora. No meio de um, o Swarm mata depois do stop_grace_period e o
            # pedido é retomado quando o serviço voltar (ver docstring).
            log.info("encerrando")
            servico.parar = True
            fim.set()
            raise SystemExit(0)
        signal.signal(signal.SIGTERM, encerrar)
        log.info("upload_meta no ar (executor: %s); contas: %s", cfg.executor, ", ".join(cfg.contas.nomes()))
        try:
            servico.rodar()
        finally:
            proc.banco.fechar()
    return 0


if __name__ == "__main__":
    sys.exit(main())
