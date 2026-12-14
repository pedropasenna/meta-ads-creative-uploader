"""Para qual conta vai cada criativo, pelo idioma no NOME do arquivo (ou da pasta onde ele está).

O padrão dos criativos no clickup começa com a sigla do idioma:
`ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064-1411.mp4` (às vezes com `BRAND-` ou `REVISAO-` antes).
O checklist de revisão confere que o nome tem exatamente UM idioma.

Regras (16/11/2026; novos idiomas em 24/11/2026; regra estrita em 28/11/2026; coreano em 03/12/2026):
  * ESP e FRA -> conta 01, inglês (ING/ENG) -> conta 02, coreano (KOR/COR/KO/KR) -> conta 05; TODOS os
    demais idiomas (!= ESP, FRA, ING, KOR — incluindo hindi, italiano, japonês, alemão, português, árabe,
    russo, mandarim…) vão exclusivamente para a conta 04 (hindi e italiano NÃO sobem mais na conta 03)
    (mapa em Config.conta_por_idioma / conta_padrao_do_idioma);
  * antes da sigla, o nome pode ter prefixos (BRAND, REVISAO, [IMG], [VIDEO]) e códigos com
    número (`R1000-ESP-…`, `V2-ESP-…`): são pulados (17/11/2026);
  * as siglas ESP, ING, ENG, FRA, ALE, GER, DEU, PTBR, ITA, JAP, JPN, HIN, HINDI, KOR, COR, ARA, RUS,
    MAND, CHN e ZHO valem em QUALQUER posição, desde que isoladas entre separadores (`[EDY]-Esp-…`,
    `R1000-ANIMACAO-ING-…`, `R1000-HINDI-…`, `R1000-ALE-…`, `R100-COR-…`). "ESPECIAL" não é "ESP",
    "DIGITAL" não é "ITA", "CHINESE" não é "HIN", "CORTAR"/"CORPO"/"CORD" não é "COR";
  * as outras (EN, ES, FR, DE, PT, BR, IT, JP, HI, KO, KR, RU, ZH…) só no começo: um "EN", "IT", "HI"
    ou "PT" solto no meio de um título ("ESP-…-EN-CASA", "ING-DO-IT-NOW") não é idioma, nem
    "…-APRENDA-INGLES-…" (o assunto do anúncio pode ser o idioma);
  * sem idioma no arquivo, vale a pasta mais funda que tiver idioma. Na PASTA, o nome por extenso
    (ESPANHOL, INGLES, ALEMAO…) vale em qualquer posição ("Criativos Espanhol", "Criativos Alemão");
  * sem idioma em lugar nenhum: decisão humana na tela (18/11/2026: a conta escrita na mensagem
    deixou de valer — a conta sai só do Drive, pelo nome do arquivo ou da pasta);
  * dois idiomas diferentes, ou idioma cuja conta não esteja em META_CONTAS: sempre decisão humana.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from .config import conta_padrao_do_idioma

# idioma -> (siglas que valem só no começo do nome, palavras que valem em qualquer posição)
IDIOMAS: dict[str, tuple[frozenset[str], frozenset[str]]] = {
    "ESP": (frozenset({"ESP", "ES"}), frozenset({"ESPANHOL", "ESPANOL", "SPANISH"})),
    "ING": (frozenset({"ING", "EN", "ENG"}), frozenset({"INGLES", "ENGLISH"})),
    "FRA": (frozenset({"FRA", "FR"}), frozenset({"FRANCES", "FRENCH", "FRANCAIS"})),
    "ALE": (frozenset({"ALE", "DE", "GER", "DEU"}),
            frozenset({"ALEMAO", "GERMAN", "DEUTSCH", "ALEMANHA", "GERMANY", "DEUTSCHLAND"})),
    "PT": (frozenset({"PT", "PTBR", "BR"}), frozenset({"PORTUGUES", "PORTUGUESE"})),
    "ITA": (frozenset({"ITA", "IT"}), frozenset({"ITALIANO", "ITALIAN", "ITALIA", "ITALY"})),
    "JAP": (frozenset({"JAP", "JP", "JPN"}), frozenset({"JAPONES", "JAPANESE", "JAPAO", "JAPAN"})),
    "HIN": (frozenset({"HIN", "HI", "HINDI"}), frozenset({"HINDI", "INDIA"})),
    "KOR": (frozenset({"KOR", "COR", "KO", "KR"}), frozenset({"COREANO", "KOREAN", "COREIA", "KOREA"})),
    "ARA": (frozenset({"ARA"}), frozenset({"ARABE", "ARABIC"})),
    "RUS": (frozenset({"RUS", "RU"}), frozenset({"RUSSO", "RUSSIAN", "RUSSIA"})),
    "MAND": (frozenset({"MAND", "CHN", "ZHO", "ZH"}), frozenset({"MANDARIM", "MANDARIN", "CHINES"})),
}
NOME_DO_IDIOMA = {
    "ESP": "espanhol", "ING": "inglês", "FRA": "francês", "ALE": "alemão", "PT": "português",
    "ITA": "italiano", "JAP": "japonês", "HIN": "hindi", "KOR": "coreano", "ARA": "árabe",
    "RUS": "russo", "MAND": "mandarim",
}
PREFIXOS_IGNORADOS = frozenset({"BRAND", "EDY", "REVISAO", "REVISADO", "IMG", "IMAGEM", "VID", "VIDEO"})
# Siglas que valem isoladas em qualquer ponto do nome ("-esp-", "-ing-", "-fra-", "-ale-", "-ita-", "-jap-", "-hin-"…).
SIGLAS_EM_QUALQUER_POSICAO = {
    "ESP": "ESP", "ING": "ING", "ENG": "ING", "FRA": "FRA",
    "ALE": "ALE", "GER": "ALE", "DEU": "ALE",
    "PTBR": "PT",
    "ITA": "ITA", "JAP": "JAP", "JPN": "JAP", "HIN": "HIN", "HINDI": "HIN",
    "KOR": "KOR", "COR": "KOR", "ARA": "ARA", "RUS": "RUS", "MAND": "MAND", "CHN": "MAND", "ZHO": "MAND",
}
EXTENSAO = re.compile(r"\.[A-Za-z0-9]{2,4}$")
# Código no começo do nome (R1000, V2, 1611): nenhuma sigla de idioma tem número.
_CODIGO = re.compile(r"\d")

_SIGLA = {s: idioma for idioma, (siglas, _) in IDIOMAS.items() for s in siglas}
_PALAVRA = {p: idioma for idioma, (_, palavras) in IDIOMAS.items() for p in palavras}


def _tokens(nome: str) -> list[str]:
    # Todo caractere que não é letra nem número separa, inclusive os de fora do ASCII (travessão "–",
    # "—", "‐", "−", "·", espaço de largura zero…). Antes eles sumiam na passagem para ASCII e grudavam
    # as palavras: "BRAND-FRA–O-LEITE" virava FRAO (17/11/2026). Os acentos (marcas combinantes, que
    # vêm soltas em nome NFD) continuam fazendo parte da palavra: "ANIMAÇÃO" -> ANIMACAO.
    s = unicodedata.normalize("NFKD", EXTENSAO.sub("", nome or ""))
    s = "".join(c if c.isalnum() else " " for c in s if not unicodedata.combining(c))
    s = s.encode("ascii", "ignore").decode()
    return [t for t in re.split(r"[^A-Z0-9]+", s.upper()) if t]


def idiomas_do_nome(nome: str, *, por_extenso_em_qualquer_posicao: bool = False) -> list[str]:
    """Idiomas citados no nome, na ordem em que aparecem, sem repetir."""
    tokens = _tokens(nome)
    while tokens and (tokens[0] in PREFIXOS_IGNORADOS or _CODIGO.search(tokens[0])):
        tokens.pop(0)
    achados: list[str] = []

    def achar(idioma: str) -> None:
        if idioma not in achados:
            achados.append(idioma)

    # Siglas no começo: a primeira pode ter 2 letras; as seguintes só contam com 3 ou mais
    # ("ESP-ING-…" é conflito; "ESP-EN-CASA" não).
    for i, t in enumerate(tokens):
        idioma = _SIGLA.get(t) or _PALAVRA.get(t)
        if idioma is None or (i > 0 and len(t) < 3):
            break
        achar(idioma)
    for t in tokens:
        if t in SIGLAS_EM_QUALQUER_POSICAO:
            achar(SIGLAS_EM_QUALQUER_POSICAO[t])
    if por_extenso_em_qualquer_posicao:
        for t in tokens:
            if t in _PALAVRA:
                achar(_PALAVRA[t])
    return achados


@dataclass(frozen=True)
class Destino:
    """conta None = decisão humana, com o motivo. origem: 'arquivo' | 'pasta'."""
    conta: str | None
    idioma: str | None = None
    origem: str | None = None
    motivo: str | None = None


def destino_do_arquivo(nome: str, pastas: tuple[str, ...] | list[str],
                       conta_por_idioma: dict[str, str] | None = None) -> Destino:
    """`pastas`: da raiz do link até a pasta do arquivo.
    Sem `conta_por_idioma`, aplica a regra padrão: ESP -> USD 05, FRA -> USD 04, ING -> USD 02,
    KOR -> USD 05, qualquer outro -> USD 04 (nada na USD 01, bloqueada em 10/12/2026)."""
    idiomas, origem = idiomas_do_nome(nome), "arquivo"
    if not idiomas:
        for pasta in reversed(list(pastas)):
            idiomas = idiomas_do_nome(pasta, por_extenso_em_qualquer_posicao=True)
            if idiomas:
                origem = "pasta"
                break
    if len(idiomas) > 1:
        lista = ", ".join(idiomas)
        onde = "no nome do arquivo" if origem == "arquivo" else "no nome da pasta"
        return Destino(None, None, origem, f"mais de um idioma {onde} ({lista})")
    if idiomas:
        idioma = idiomas[0]
        conta = conta_padrao_do_idioma(idioma) if conta_por_idioma is None else conta_por_idioma.get(idioma)
        if conta:
            return Destino(conta, idioma, origem)
        return Destino(None, idioma, origem, f"{NOME_DO_IDIOMA.get(idioma, idioma)} ({idioma}) não tem conta definida")
    return Destino(None, None, None, "sem idioma no nome do arquivo nem da pasta")
