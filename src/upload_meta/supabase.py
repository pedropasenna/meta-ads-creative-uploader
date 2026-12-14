"""O banco do clickup, só pelas RPCs das migrations 20261114150000, 20261116120000 e 20261116150000.

    criativos_reivindicar_pedido()                                 -> o próximo pedido /criativos, ou nada
    criativos_concluir_pedido(id, status, resposta, resultado)     -> fecha e enfileira a resposta no grupo
    criativos_batimento(no_ar_desde, contas, host)                 -> sinal de vida para a tela do clickup
    criativos_registrar_pendencias(pedido_id, itens)               -> arquivos sem conta, para decisão na tela
    criativos_reivindicar_pendencia()                              -> o próximo arquivo com a conta escolhida
    criativos_concluir_pendencia(id, status, detalhe)              -> 'enviada' ou 'erro'
    criativos_cancelamentos()                                      -> ids dos pedidos 'processando' que
                                                                      alguém cancelou na tela (migration
                                                                      20261117210000)
    criativos_registrar_arquivos(pedido_id, itens)                 -> compliance: um arquivo do Drive e o que
                                                                      aconteceu com ele (fila ... enviado)
    criativos_ultima_varredura(conta)                              -> compliance: quando os anúncios da conta
                                                                      foram registrados pela última vez
    criativos_registrar_anuncios(conta, itens)                     -> compliance: anúncios e os ids de mídia
                                                                      que usam
    criativos_compliance_entregas(janela_dias)                     -> compliance: entregas concluídas no
                                                                      ClickUp com mensagem no grupo, arquivos
                                                                      upados e anúncios vinculados
    criativos_reagir_publicado(...)                                -> compliance: enfileira reação 🚀 na
                                                                      mensagem do grupo (idempotente)

As RPCs de compliance nunca derrubam o upload: se faltam no banco (404 / PGRST202) o aviso sai
uma vez só no log; qualquer outro erro vira warning e o serviço segue.

Chave service_role (as RPCs não aceitam anon/authenticated). Nenhuma tabela é
lida ou escrita direto: o contrato com o clickup é só este.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from .reacao import RODANDO, reacao_do_pedido
from .rede import com_tentativas

TIMEOUT = httpx.Timeout(30.0)
log = logging.getLogger(__name__)


class ErroDoSupabase(Exception):
    def __init__(self, mensagem: str, *, ausente: bool = False):
        super().__init__(mensagem)
        self.ausente = ausente  # a função (RPC) não existe no banco ainda


class ComplianceIndisponivel(ErroDoSupabase):
    """RPC de compliance que falhou (já logada): quem varre a conta pula esta volta."""


def rpc_ausente(status: int, corpo_json, texto: str) -> bool:
    """404 / PGRST202 / 'Could not find the function': o banco ainda não tem a migration."""
    codigo = (corpo_json or {}).get("code") if isinstance(corpo_json, dict) else None
    return status == 404 or codigo == "PGRST202" or "Could not find the function" in (texto or "")


@dataclass(frozen=True)
class Pedido:
    id: str
    texto: str
    mensagem_id: str
    grupo_jid: str
    autor_nome: str | None
    tentativas: int
    recebida_em: str | None = None  # ISO, a hora da mensagem no grupo


@dataclass(frozen=True)
class PendenciaDecidida:
    """Arquivo que esperava decisão e já tem a conta escolhida na tela."""
    id: str
    conta: str
    arquivo_drive_id: str
    nome: str
    link_pasta: str
    mensagem_id: str | None
    tentativas: int


class Supabase:
    def __init__(self, http: httpx.Client, url: str, chave: str, *, dormir: Callable[[float], None]):
        self._http = http
        self._url = url.rstrip("/")
        self._cabecalhos = {"apikey": chave, "Authorization": f"Bearer {chave}", "Content-Type": "application/json"}
        self._dormir = dormir
        self._ausentes_avisadas: set[str] = set()

    def _rpc(self, nome: str, corpo: dict):
        try:
            r = com_tentativas(lambda: self._http.post(f"{self._url}/rest/v1/rpc/{nome}", json=corpo,
                                                       headers=self._cabecalhos, timeout=TIMEOUT),
                               dormir=self._dormir)
        except httpx.TransportError as e:
            raise ErroDoSupabase(f"sem conexão com o Supabase: {e}") from e
        if r.status_code >= 400:
            try:
                json_erro = r.json()
                msg = (json_erro or {}).get("message") or r.text
            except ValueError:
                json_erro, msg = None, r.text
            raise ErroDoSupabase(f"{nome}: o Supabase respondeu {r.status_code}: {msg[:300]}",
                                 ausente=rpc_ausente(r.status_code, json_erro, r.text))
        return r.json() if r.content else None

    def reivindicar(self, abandono: str | None = None) -> Pedido | None:
        """`abandono` (ex.: "0 seconds"): retoma um 'processando' parado há mais que isso. Padrão da RPC: 3 h."""
        linhas = self._rpc("criativos_reivindicar_pedido", {"_abandono": abandono} if abandono else {}) or []
        if not linhas:
            return None
        p = linhas[0]
        return Pedido(id=p["id"], texto=p.get("texto") or "", mensagem_id=p["mensagem_id"],
                      grupo_jid=p["grupo_jid"], autor_nome=p.get("autor_nome"), tentativas=int(p.get("tentativas") or 1),
                      recebida_em=p.get("recebida_em") or p.get("created_at"))

    def concluir(self, pedido_id: str, status: str, resposta: str | None,
                 resultado: dict | None = None) -> str | None:
        """Id da reação (ou da mensagem) na whatsapp_fila. No grupo vai só a reação (reacao.py); o texto
        fica no banco, para a aba Upload Meta. Migration 20261117170000."""
        corpo = {"_id": pedido_id, "_status": status, "_resposta": resposta}
        if resultado is not None:
            corpo["_resultado"] = resultado
        reacao = reacao_do_pedido(status, resultado)
        if reacao and resposta:
            corpo["_reacao"] = reacao
        return self._rpc("criativos_concluir_pedido", corpo)

    def batimento(self, no_ar_desde: str, contas: list[str], host: str | None, fila: dict | None = None) -> None:
        """`fila` (Fila.foto, migration 20261119140000): posição e previsão de cada pedido para as telas. Banco
        sem a migration: vai sem ela (o batimento não pode parar por isso)."""
        corpo = {"_no_ar_desde": no_ar_desde, "_contas": contas, "_host": host}
        if fila is not None and "criativos_batimento._fila" not in self._ausentes_avisadas:
            try:
                return self._rpc("criativos_batimento", {**corpo, "_fila": fila})
            except ErroDoSupabase as e:
                if not e.ausente:
                    raise
                self._ausentes_avisadas.add("criativos_batimento._fila")
                log.warning("batimento: o banco ainda não aceita a foto da fila (falta a migration 20261119140000)")
        self._rpc("criativos_batimento", corpo)

    def registrar_pendencias(self, pedido_id: str, itens: list[dict] | tuple[dict, ...]) -> int:
        """Quantas entraram (o mesmo arquivo ainda em aberto não entra de novo)."""
        return int(self._rpc("criativos_registrar_pendencias", {"_pedido_id": pedido_id, "_itens": list(itens)}) or 0)

    def reivindicar_pendencia(self, abandono: str | None = None) -> PendenciaDecidida | None:
        """`abandono` como em `reivindicar`. Padrão da RPC: 1 h."""
        linhas = self._rpc("criativos_reivindicar_pendencia", {"_abandono": abandono} if abandono else {}) or []
        if not linhas:
            return None
        p = linhas[0]
        return PendenciaDecidida(id=p["id"], conta=p["conta"], arquivo_drive_id=p["arquivo_drive_id"],
                                 nome=p.get("nome") or p["arquivo_drive_id"], link_pasta=p["link_pasta"],
                                 mensagem_id=p.get("mensagem_id"), tentativas=int(p.get("tentativas") or 1))

    def cancelamentos(self) -> list[str]:
        """Pedidos em andamento que alguém mandou cancelar na tela."""
        linhas = self._rpc("criativos_cancelamentos", {}) or []
        return [str(x["id"] if isinstance(x, dict) else x) for x in linhas]

    def concluir_pendencia(self, pendencia_id: str, status: str, detalhe: str | None) -> None:
        self._rpc("criativos_concluir_pendencia", {"_id": pendencia_id, "_status": status, "_detalhe": detalhe})

    # --- compliance (nunca derruba o upload) ---------------------------------------------

    def _rpc_compliance(self, nome: str, corpo: dict):
        """Como `_rpc`, mas falha vira log: o aviso de função ausente sai uma vez; o resto, a cada vez.
        Levanta ComplianceIndisponivel (sem repetir o log) para quem precisa saber que não deu."""
        try:
            return self._rpc(nome, corpo)
        except ErroDoSupabase as e:
            if e.ausente:
                if nome not in self._ausentes_avisadas:
                    self._ausentes_avisadas.add(nome)
                    log.warning("compliance: %s ainda não existe no banco (aplique a migration); sigo sem registrar", nome)
            else:
                log.warning("compliance: %s", e)
            raise ComplianceIndisponivel(str(e), ausente=e.ausente) from e
        except Exception as e:  # noqa: BLE001 - registrar compliance jamais pode derrubar o serviço
            log.warning("compliance: %s falhou: %s: %s", nome, type(e).__name__, e)
            raise ComplianceIndisponivel(f"{nome}: {type(e).__name__}: {e}") from e

    def registrar_arquivos(self, pedido_id: str | None, itens: list[dict] | tuple[dict, ...]) -> int:
        """Upsert por (pedido_id, arquivo_drive_id, conta). `pedido_id` None: todos os itens trazem
        `pendencia_id` e o banco acha o pedido. Nunca levanta; devolve quantos o banco registrou (0 se falhou)."""
        itens = list(itens)
        if not itens:
            return 0
        try:
            return int(self._rpc_compliance("criativos_registrar_arquivos",
                                            {"_pedido_id": pedido_id, "_itens": itens}) or 0)
        except ComplianceIndisponivel:
            return 0

    def ultima_varredura(self, conta: str) -> str | None:
        """ISO da última vez que anúncios desta conta foram registrados, ou None (nunca).
        Levanta ComplianceIndisponivel se a RPC falhou."""
        valor = self._rpc_compliance("criativos_ultima_varredura", {"_conta": conta})
        return str(valor) if valor else None

    def avisar_grupo(self, grupo_jid: str, texto: str, chave: str) -> str | None:
        """Texto num grupo já conhecido do clickup (migration 20261130160000), idempotente pela `chave`.
        Devolve o id na whatsapp_fila. Levanta ErroDoSupabase (ausente=True sem a migration)."""
        valor = self._rpc("criativos_avisar_grupo", {"_grupo_jid": grupo_jid, "_texto": texto, "_chave": chave})
        return str(valor) if valor else None

    # --- funil de reprovados (reprovados.py; migration 20261123150000 do clickup) ---------------

    def arquivos_por_midia(self, meta_ids: list[str]) -> list[dict]:
        """video_id/image_hash -> arquivos do Drive subidos com eles: [{meta_id, arquivo_drive_id, nome, conta}]."""
        if not meta_ids:
            return []
        return list(self._rpc("criativos_arquivos_por_midia", {"_meta_ids": list(meta_ids)}) or [])

    def anuncios_por_arquivo(self, drive_ids: list[str]) -> list[dict]:
        """Arquivos do Drive -> anúncios que usam a mídia deles: [{arquivo_drive_id, meta_id, ad_id, …}]."""
        if not drive_ids:
            return []
        return list(self._rpc("criativos_anuncios_por_arquivo", {"_drive_ids": list(drive_ids)}) or [])

    def registrar_anuncios(self, conta: str, itens: list[dict] | tuple[dict, ...]) -> int:
        """Levanta ComplianceIndisponivel se a RPC falhou (a próxima volta refaz: o ponto de partida
        vem do banco)."""
        return int(self._rpc_compliance("criativos_registrar_anuncios", {"_conta": conta, "_itens": list(itens)}) or 0)

    def compliance_entregas(self, janela_dias: int = 30) -> list[dict[str, Any]]:
        """Entregas do compliance (ClickUp concluído <-> mensagem WhatsApp <-> arquivos na Meta <-> anúncios).
        Levanta ComplianceIndisponivel se a RPC falhou ou não existe no banco ainda."""
        linhas = self._rpc_compliance("criativos_compliance_entregas", {"_janela_dias": int(janela_dias)}) or []
        return list(linhas) if isinstance(linhas, list) else []

    def reagir_publicado(self, *, grupo_jid: str, mensagem_id: str, instancia: str,
                         autor_jid: str | None = None, reacao: str = RODANDO,
                         pedido_id: str | None = None, task_ids: Sequence[str] = (),
                         ad_ids: Sequence[str] = ()) -> str | None:
        """Enfileira a reação (padrão 🚀) na mensagem do grupo de criativos (idempotente no banco).
        Devolve o id na whatsapp_fila quando enfileirou agora, ou None se já tinha sido reagida antes.
        Levanta ComplianceIndisponivel se a RPC falhou ou não existe no banco ainda."""
        corpo = {
            "_grupo_jid": grupo_jid,
            "_mensagem_id": mensagem_id,
            "_instancia": instancia,
            "_autor_jid": autor_jid,
            "_reacao": reacao,
            "_pedido_id": pedido_id,
            "_task_ids": list(task_ids),
            "_ad_ids": list(ad_ids),
        }
        valor = self._rpc_compliance("criativos_reagir_publicado", corpo)
        return str(valor) if valor else None
