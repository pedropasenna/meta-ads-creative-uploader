"""Leitura da mensagem do grupo. Sem IA: o formato é fixo.

    https://drive.google.com/drive/folders/…                     -> sobe a pasta (conta pelo idioma)
    /criativos https://drive.google.com/drive/folders/…          -> idem
    /criativos erros                                             -> lista os erros em aberto

O comando pode estar em qualquer posição (como o /task do clickup). O resto da
mensagem é conversa e não muda nada: a conta de cada arquivo sai do idioma no
nome dele (idioma.py).

17/11/2026: nos grupos ligados todo link do Drive é para upload, então o /criativos virou opcional.
18/11/2026: a conta escrita na mensagem ("/criativos USD 01 <link>") deixou de valer. Ela só servia de
reserva para arquivo sem idioma, e o que as pessoas escrevem ali é o nome do criativo
("a moto do cunhado - ing"), não a conta. Agora a conta sai só do Drive (nome do arquivo ou da pasta)
e o que não dá para decidir vira pendência na aba "Upload Meta" do clickup.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from .drive import URL, ler_link

COMANDO = re.compile(r"(?<![\w/])/criativos\b", re.IGNORECASE)
MARCAS_DO_WHATSAPP = "*_~"


def links_no_texto(texto: str | None) -> list[str]:
    """Links do Drive no texto, sem a pontuação colada no fim.

    `_`, `*` e `~` no fim só saem quando são a marcação do WhatsApp (itálico, negrito, riscado) aberta antes do
    link: id do Drive pode terminar em `_` (19/11/2026: `.../folders/1NPm...WR5y_` virava `...WR5y`, que não
    existe, e o pedido falhava com "pasta sem acesso").

    Mora aqui, e não no drive.py, porque só a VPS lê mensagem: mudar o drive.py muda a versão do PC
    (versao.DO_PC) e o faz parar de pegar arquivo para se atualizar. O `drive.links_no_texto` antigo ficou sem
    uso; sai na próxima vez que o código do PC mudar."""
    texto = texto or ""
    vistos: list[str] = []
    for m in URL.finditer(texto):
        link = m.group(0)
        # marcação aberta antes do link: abre no começo ou depois de espaço ("_veja https…"), fecha colada no
        # texto e antes de espaço ("_isto_ https…"). `_` no meio de palavra (ARQ_1) não é marcação.
        abertas = set()
        for c in MARCAS_DO_WHATSAPP:
            e = re.escape(c)
            # no texto inteiro (o "_" colado no link olha o "h" do https), contando só o que vem antes do link
            abre = sum(1 for x in re.finditer(rf"(?:^|(?<=[\s(])){e}(?=\S)", texto) if x.start() < m.start())
            fecha = sum(1 for x in re.finditer(rf"(?<=\S){e}(?=[\s).,;:!?]|$)", texto) if x.start() < m.start())
            if abre > fecha:
                abertas.add(c)
        while True:
            sem = link.rstrip(").,;>")
            if sem and sem[-1] in abertas:
                abertas.discard(sem[-1])  # cada marcação fecha uma vez só
                sem = sem[:-1]
            if sem == link:
                break
            link = sem
        if ler_link(link) and link not in vistos:
            vistos.append(link)
    return vistos


@dataclass(frozen=True)
class PedidoDeUpload:
    links: list[str]


@dataclass(frozen=True)
class ConsultaDeErros:
    pass


def ler_comando(texto: str | None) -> PedidoDeUpload | ConsultaDeErros | None:
    t = texto or ""
    m = COMANDO.search(t)
    links = links_no_texto(t)
    if not m:
        return PedidoDeUpload(links=links) if links else None
    if not links and _limpar(t[m.end():]).lower() in ("erros", "erro"):
        return ConsultaDeErros()
    return PedidoDeUpload(links=links)


def _limpar(texto: str) -> str:
    resto = URL.sub(" ", texto)
    resto = re.sub(r"[*_~`:\-–—|]+", " ", resto)  # negrito/itálico do WhatsApp e separadores
    return " ".join(resto.split())
