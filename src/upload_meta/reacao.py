"""No grupo, o fim do pedido é só uma REAÇÃO na mensagem (17/11/2026): texto para cada pedido é risco de ban.

    ✅  tudo o que era imagem/vídeo está na biblioteca
    ⚠️  parte não subiu (falhou, pasta sem acesso, ou espera decisão de conta na aba Upload Meta)
    ❌  nada subiu (erro, pedido sem link, ou tudo falhou)
    🚫  cancelado na tela (o que já tinha subido fica na biblioteca)
    🚀  upload concluído na Meta E anúncio publicado/rodando (enviada pelo fluxo de compliance)

O texto completo continua indo para o banco (criativos_upload_pedidos.resposta) e aparece na aba.
"/criativos erros" é consulta pedida de propósito: continua respondendo em texto (None aqui).
"""

from __future__ import annotations

OK, PARCIAL, FALHOU, CANCELADO, RODANDO = "✅", "⚠️", "❌", "🚫", "🚀"


def reacao_do_pedido(status: str, resultado: dict | None) -> str | None:
    tipo = (resultado or {}).get("tipo")
    if tipo == "consulta_erros":
        return None
    if status == "cancelado":
        return CANCELADO
    if status == "erro" or tipo in ("interno", "desistiu", "pedido_invalido"):
        return FALHOU
    if tipo != "upload":
        return OK if status == "concluido" else FALHOU
    pastas = resultado.get("pastas") or []
    na_biblioteca = sum(int(p.get("subidos") or 0) + int(p.get("ja_estavam") or 0) for p in pastas)
    falhas = sum(int(p.get("total_falhas") or 0) + (1 if p.get("erro_do_pedido") else 0) for p in pastas)
    aguardando = sum(int(p.get("aguardando") or 0) for p in pastas)
    if falhas == 0 and aguardando == 0:
        return OK if na_biblioteca else PARCIAL  # pasta sem nenhuma imagem/vídeo: alguém precisa olhar
    if na_biblioteca == 0 and aguardando == 0:
        return FALHOU
    return PARCIAL
