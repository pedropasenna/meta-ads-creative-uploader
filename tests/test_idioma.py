import inspect

import pytest

from upload_meta.config import (
    CONTA_NOVOS_IDIOMAS,
    CONTA_POR_IDIOMA_PADRAO,
    CONTAS_HABITUAIS,
    ConfigInvalida,
    Contas,
    conta_padrao_do_idioma,
    ler_conta_por_idioma,
)
from upload_meta.idioma import IDIOMAS, destino_do_arquivo, idiomas_do_nome

MAPA = dict(CONTA_POR_IDIOMA_PADRAO)


@pytest.mark.parametrize("nome, esperado", [
    ("ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064-1611.mp4", ["ESP"]),
    ("esp_el mecanico v2.MP4", ["ESP"]),
    ("BRAND-FRA-LE-MECANICIEN-C1G4.mp4", ["FRA"]),
    ("REVISAO-ING-THE-MECHANIC.jpg", ["ING"]),
    ("EN-THE-MECHANIC.jpg", ["ING"]),
    ("FR-LE-MECANICIEN.jpg", ["FRA"]),
    ("ALE-DER-MECHANIKER.mp4", ["ALE"]),
    ("ESPANHOL - El mecánico.mp4", ["ESP"]),
    ("Inglês - The mechanic.mp4", ["ING"]),
    ("ESP-ING-EL-MECANICO.mp4", ["ESP", "ING"]),         # dois idiomas: conflito
    ("ESP-EL-MECANICO-EN-CASA.mp4", ["ESP"]),            # "EN" no meio é palavra, não idioma
    ("ESP-APRENDA-INGLES-RAPIDO.mp4", ["ESP"]),          # o assunto do anúncio não é o idioma dele
    ("APRENDA-INGLES-RAPIDO.mp4", []),
    ("EL-MECANICO-v3.jpg", []),
    ("JOAOSILVAXYZ001_v1.jpg", []),
    ("ESPECIAL-NATAL.jpg", []),                          # começa com ESP, mas não é a sigla
    # código com número antes da sigla (17/11/2026)
    ("R1000-ESP-PEAO-VIRA-DONO-C01-O-VOLANTE-C1G1-GUILHERME-DANIELAGRIPINOCOMXYZ069-16-11-2026.mp4", ["ESP"]),
    ("R1000-FRA-X.mp4", ["FRA"]),
    ("BRAND-R1000-ING-X.mp4", ["ING"]),
    ("V2-ESP-EN-CASA.mp4", ["ESP"]),
    ("R1000-EL-MECANICO.mp4", []),
    ("[IMG]-ESP-2-MULHERDISRUPTIVA40MAIS-GUILHERME-16/11/2026", ["ESP"]),
    ("VIDEO-ING-X.mp4", ["ING"]),
    # sigla isolada em qualquer posição (17/11/2026)
    ("[EDY]-Esp-Laprimeraola-C1G2-Guilherme-PAULOLEMESXYZ085-13-11-2026.mp4", ["ESP"]),
    ("ANIMACAO-3D-FRA-LE-LAIT-C1G1.mp4", ["FRA"]),
    ("O-MECANICO-ENG-C1G1.mp4", ["ING"]),
    ("O-MECANICO_ing_C1G1.mp4", ["ING"]),
    ("R1000-ANIMACAO-ING-PEAO-VIRA-DONO-PT-ESP-GUILHERME.mp4", ["ING", "ESP"]),  # dois idiomas: conflito
    ("O-ESPECIAL-DE-NATAL-ENGRACADO.mp4", []),             # ESPECIAL e ENGRACADO não são sigla
    ("O-MECANICO-EN-CASA.mp4", []),                         # 2 letras só valem no começo
    # separadores fora do ASCII (17/11/2026): antes sumiam e grudavam a sigla na palavra seguinte
    ("BRAND-FRA–O-LEITE-LEAD-ANIMAÇÃO-C1G1-DAVINEVESXYZ108-GUILHERME-14-11-2026.mp4", ["FRA"]),  # en dash
    ("BRAND-FRA—O-LEITE.mp4", ["FRA"]),                   # em dash
    ("ESP‐EL-MECANICO.mp4", ["ESP"]),                      # hífen Unicode (U+2010)
    ("ING−THE-MECHANIC.mp4", ["ING"]),                     # sinal de menos
    ("ESP​EL-MECANICO.mp4", ["ESP"]),                 # espaço de largura zero
    ("FRA·LE-LAIT.mp4", ["FRA"]),
    ("ESP→EL.mp4", ["ESP"]),
    ("ANIMAÇÃO-FRA-LE-LAIT.mp4", ["FRA"]),      # acento solto (NFD): continua uma palavra só
    ("ＦＲＡ-LE.mp4", ["FRA"]),                              # largura total
    # novos idiomas (24/11/2026): ITA, JAP, HIN / HINDI
    ("ITA-IL-MECCANICO-C1G1.mp4", ["ITA"]),
    ("IT-IL-MECCANICO.mp4", ["ITA"]),
    ("BRAND-ITA-IL-MECCANICO.mp4", ["ITA"]),
    ("R1000-ANIMACAO-ITA-C1G1.mp4", ["ITA"]),
    ("JAP-THE-MECHANIC-C1G1.mp4", ["JAP"]),
    ("JP-THE-MECHANIC.mp4", ["JAP"]),
    ("JPN-THE-MECHANIC.mp4", ["JAP"]),
    ("R1000-ANIMACAO-JAP-C1G1.mp4", ["JAP"]),
    ("BRAND-JAP–O-MECANICO.mp4", ["JAP"]),
    ("HIN-THE-MECHANIC-C1G1.mp4", ["HIN"]),
    ("HINDI-THE-MECHANIC-C1G1.mp4", ["HIN"]),
    ("HI-THE-MECHANIC.mp4", ["HIN"]),
    ("R1000-ANIMACAO-HIN-C1G1.mp4", ["HIN"]),
    ("R1000-ANIMACAO-HINDI-C1G1.mp4", ["HIN"]),
    ("[EDY]-Hindi-O-Mecanico-C1G1.mp4", ["HIN"]),
    ("HINDI-HIN-O-MECANICO.mp4", ["HIN"]),                   # mesmo idioma repetido não é conflito
    ("ITA-JAP-CONFLITO.mp4", ["ITA", "JAP"]),                # dois idiomas: conflito
    ("ITA-HINDI-CONFLITO.mp4", ["ITA", "HIN"]),              # dois idiomas: conflito
    ("ING-DO-IT-NOW.mp4", ["ING"]),                          # "IT" (2 letras) no meio não é italiano
    ("ING-SAY-HI-NOW.mp4", ["ING"]),                         # "HI" (2 letras) no meio não é hindi
    ("DIGITAL-MARKETING.mp4", []),                           # ITA dentro de palavra não é sigla
    ("CHINESE-FOOD.mp4", []),                                # HIN dentro de palavra não é sigla
    ("ESP-VIAGEM-AO-JAPAO.mp4", ["ESP"]),                    # país por extenso no meio do arquivo não conta
    ("ESP-VIAGEM-A-ITALIA.mp4", ["ESP"]),
    ("ESP-VIAGEM-A-INDIA.mp4", ["ESP"]),
    ("ESP-APRENDA-ALEMAO-RAPIDO.mp4", ["ESP"]),
    # alemão e demais novos idiomas (28/11/2026)
    ("DE-DER-MECHANIKER.mp4", ["ALE"]),
    ("GER-DER-MECHANIKER.mp4", ["ALE"]),
    ("DEU-DER-MECHANIKER.mp4", ["ALE"]),
    ("R1000-ANIMACAO-ALE-C1G1.mp4", ["ALE"]),
    ("[EDY]-Ale-Der-Mechaniker.mp4", ["ALE"]),
    ("ALEMAO - Der Mechaniker.mp4", ["ALE"]),
    ("PT-O-MECANICO.mp4", ["PT"]),
    ("R1000-ANIMACAO-PTBR-C1G1.mp4", ["PT"]),
    ("KOR-THE-MECHANIC.mp4", ["KOR"]),
    ("R1000-ANIMACAO-KOR-C1G1.mp4", ["KOR"]),
    # coreano real em produção: COR / KR / COREANO (03/12/2026)
    ("COR-MAQUINA-COREANO-COREIA-DO-SUL-ANIMACAO-3D-COR-C1G1.mp4", ["KOR"]),
    ("R100-COR-A-MÃE-DO-MIN-JUN-C1G1-MORASKI-BRENONICOLETTIXYZ098-28-11-2026.mp4", ["KOR"]),
    ("R1000-BRAND-COR-AS-ETIQUETAS-AMARELAS-C1G5-NATHANLEITEXYZ022-MORASKI-26-11-26.mp4", ["KOR"]),
    ("R1000-COR-A MAE DO BEN LIPSYNC COREANO ALEMAO-C1G1-NATANFERNANDESXYZ076-MORASKI-26-11-2026", ["KOR"]),
    ("R1000-COREANO-THE-CLIPPERS-LIPSYNC-C1G5-LUCASLARASXYZ016-MORASKI-27-11-26.mp4", ["KOR"]),
    ("KOR-O-RECIBO-COREANO-COREIA-DO-SUL-ANIMACAO-3D-COR-C1G4.mp4", ["KOR"]),
    ("O-CAPACETE-ANIMACAO-3D-COR-C1G1.mp4", ["KOR"]),
    ("KR-THE-MECHANIC.mp4", ["KOR"]),
    ("KO-THE-MECHANIC.mp4", ["KOR"]),
    ("ESP-A-MAQUINA-DE-CORTAR-CABELO-C1G1.mp4", ["ESP"]),     # CORTAR/CORPO/CORD não são COR
    ("ESP-REALISTA-CORPO-C1G1.mp4", ["ESP"]),
    ("ING-THE-CORD-REALISTA-C1G1.mp4", ["ING"]),
    ("ING-GO-KR-NOW.mp4", ["ING"]),                           # KR (2 letras) no meio não é coreano
    ("ARA-THE-MECHANIC.mp4", ["ARA"]),
    ("R1000-ANIMACAO-ARA-C1G1.mp4", ["ARA"]),
    ("RUS-THE-MECHANIC.mp4", ["RUS"]),
    ("R1000-ANIMACAO-RUS-C1G1.mp4", ["RUS"]),
    ("MAND-THE-MECHANIC.mp4", ["MAND"]),
    ("R1000-ANIMACAO-CHN-C1G1.mp4", ["MAND"]),
])
def test_idiomas_do_nome_do_arquivo(nome, esperado):
    assert idiomas_do_nome(nome) == esperado


def test_nome_em_nfd_e_com_caracteres_invisiveis():
    import unicodedata
    nfd = unicodedata.normalize("NFD", "BRAND-FRA–O-LEITE-ANIMAÇÃO-C1G1.mp4")
    assert "̧" in nfd  # o cedilha veio solto
    assert idiomas_do_nome(nfd) == ["FRA"]
    assert idiomas_do_nome("ESP​EL-MECANICO.mp4") == ["ESP"]
    assert idiomas_do_nome("ESP EL-MECANICO.mp4") == ["ESP"]
    assert idiomas_do_nome("BRAND-FRA—O-LEITE.mp4") == ["FRA"]


def test_na_pasta_o_nome_por_extenso_vale_em_qualquer_posicao():
    assert idiomas_do_nome("Criativos Espanhol 16-11", por_extenso_em_qualquer_posicao=True) == ["ESP"]
    assert idiomas_do_nome("Criativos Espanhol 16-11") == []
    assert idiomas_do_nome("Criativos Japão 24-11", por_extenso_em_qualquer_posicao=True) == ["JAP"]
    assert idiomas_do_nome("Criativos Japonês", por_extenso_em_qualquer_posicao=True) == ["JAP"]
    assert idiomas_do_nome("Criativos Itália", por_extenso_em_qualquer_posicao=True) == ["ITA"]
    assert idiomas_do_nome("Criativos Italiano", por_extenso_em_qualquer_posicao=True) == ["ITA"]
    assert idiomas_do_nome("Criativos Hindi", por_extenso_em_qualquer_posicao=True) == ["HIN"]
    assert idiomas_do_nome("Criativos Índia", por_extenso_em_qualquer_posicao=True) == ["HIN"]
    assert idiomas_do_nome("Criativos Alemão", por_extenso_em_qualquer_posicao=True) == ["ALE"]
    assert idiomas_do_nome("Criativos Alemanha", por_extenso_em_qualquer_posicao=True) == ["ALE"]
    assert idiomas_do_nome("Criativos Coreano", por_extenso_em_qualquer_posicao=True) == ["KOR"]
    assert idiomas_do_nome("Criativos Árabe", por_extenso_em_qualquer_posicao=True) == ["ARA"]
    assert idiomas_do_nome("Criativos Russo", por_extenso_em_qualquer_posicao=True) == ["RUS"]
    assert idiomas_do_nome("Criativos Mandarim", por_extenso_em_qualquer_posicao=True) == ["MAND"]


def test_destino_pelo_arquivo_e_pela_pasta():
    assert destino_do_arquivo("ESP-X.mp4", ("Entrega",), MAPA).conta == "USD 05"
    assert destino_do_arquivo("FRA-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("ING-X.mp4", (), MAPA).conta == "USD 02"
    assert destino_do_arquivo("ENG-X.mp4", (), MAPA).conta == "USD 02"
    assert destino_do_arquivo("ITA-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("HIN-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("HINDI-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("JAP-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("ALE-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("DE-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("GER-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("PT-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("PTBR-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("KOR-X.mp4", (), MAPA).conta == "USD 05"
    assert destino_do_arquivo("COR-X.mp4", (), MAPA).conta == "USD 05"
    assert destino_do_arquivo("R100-COR-A-MÃE-DO-MIN-JUN-C1G1.mp4", ("VERTICAL",), MAPA).conta == "USD 05"
    assert destino_do_arquivo("KR-X.mp4", (), MAPA).conta == "USD 05"
    assert destino_do_arquivo("ARA-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("RUS-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("MAND-X.mp4", (), MAPA).conta == "USD 04"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Japão"), MAPA).conta == "USD 04"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Itália"), MAPA).conta == "USD 04"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Hindi"), MAPA).conta == "USD 04"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Alemão"), MAPA).conta == "USD 04"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Alemanha"), MAPA).conta == "USD 04"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Coreano"), MAPA).conta == "USD 05"
    assert destino_do_arquivo("X.mp4", ("Novos Idiomas", "Coreia do Sul"), MAPA).conta == "USD 05"
    # Sem passar mapa explícito, vale a mesma regra estrita
    assert destino_do_arquivo("ESP-X.mp4", ()).conta == "USD 05"
    assert destino_do_arquivo("FRA-X.mp4", ()).conta == "USD 04"
    assert destino_do_arquivo("ENG-X.mp4", ()).conta == "USD 02"
    assert destino_do_arquivo("KOR-X.mp4", ()).conta == "USD 05"
    assert destino_do_arquivo("COR-X.mp4", ()).conta == "USD 05"
    assert destino_do_arquivo("HIN-X.mp4", ()).conta == "USD 04"
    assert destino_do_arquivo("ITA-X.mp4", ()).conta == "USD 04"
    assert destino_do_arquivo("ALE-X.mp4", ()).conta == "USD 04"
    d = destino_do_arquivo("X.mp4", ("Entrega 16-11", "INGLES", "Stories"), MAPA)
    assert (d.conta, d.idioma, d.origem) == ("USD 02", "ING", "pasta")
    d = destino_do_arquivo("X.mp4", ("ESP", "INGLES"), MAPA)  # a pasta mais funda vence
    assert d.conta == "USD 02"


def test_matriz_estrita_de_roteamento_por_idioma():
    """Regra 10/12/2026 (USD 01 bloqueada): ESP -> USD 05, FRA -> USD 04, ING/ENG -> USD 02,
    KOR/COR/KO/KR -> USD 05; qualquer outro idioma cai exclusivamente na USD 04; nada vai para a USD 01 nem USD 03."""
    assert CONTAS_HABITUAIS == {"ESP": "USD 05", "FRA": "USD 04", "ING": "USD 02", "KOR": "USD 05"}
    assert CONTA_NOVOS_IDIOMAS == "USD 04"
    assert set(CONTA_POR_IDIOMA_PADRAO) == set(IDIOMAS)
    assert "USD 01" not in CONTA_POR_IDIOMA_PADRAO.values()
    assert "USD 03" not in CONTA_POR_IDIOMA_PADRAO.values()
    assert CONTA_POR_IDIOMA_PADRAO["ESP"] == "USD 05"
    assert CONTA_POR_IDIOMA_PADRAO["FRA"] == "USD 04"
    assert CONTA_POR_IDIOMA_PADRAO["ING"] == "USD 02"
    assert CONTA_POR_IDIOMA_PADRAO["HIN"] == "USD 04"
    assert CONTA_POR_IDIOMA_PADRAO["ITA"] == "USD 04"
    assert CONTA_POR_IDIOMA_PADRAO["JAP"] == "USD 04"
    assert CONTA_POR_IDIOMA_PADRAO["ALE"] == "USD 04"
    assert CONTA_POR_IDIOMA_PADRAO["KOR"] == "USD 05"

    for idioma in IDIOMAS:
        esperada = {"ESP": "USD 05", "FRA": "USD 04", "ING": "USD 02", "KOR": "USD 05"}.get(idioma, "USD 04")
        assert conta_padrao_do_idioma(idioma) == esperada
        assert CONTA_POR_IDIOMA_PADRAO[idioma] == esperada

    # Siglas alternativas e códigos novos/arbitrários
    assert conta_padrao_do_idioma("eng") == "USD 02"
    assert conta_padrao_do_idioma("ing") == "USD 02"
    assert conta_padrao_do_idioma("esp") == "USD 05"
    assert conta_padrao_do_idioma("fra") == "USD 04"
    for coreano in ("kor", "cor", "ko", "kr"):
        assert conta_padrao_do_idioma(coreano) == "USD 05", coreano
    for outro in ("hin", "hindi", "ita", "jap", "ale", "pt", "ara", "rus", "mand", "pol", "hol", "tur", "sue"):
        assert conta_padrao_do_idioma(outro) == "USD 04", outro


def test_destino_sem_conta_vai_para_decisao():
    # 18/11/2026: a conta escrita na mensagem deixou de valer; sem idioma, é sempre decisão na tela.
    d = destino_do_arquivo("X.mp4", ("Entrega",), MAPA)
    assert (d.conta, d.origem, d.motivo) == (None, None, "sem idioma no nome do arquivo nem da pasta")
    # Se o ambiente não tiver a USD 04 em META_CONTAS, o idioma sem conta configurada vira decisão humana
    mapa_sem_usd04 = {"ESP": "USD 05", "ING": "USD 02"}
    d = destino_do_arquivo("ALE-X.mp4", (), mapa_sem_usd04)
    assert d.conta is None and d.idioma == "ALE" and "alemão (ALE) não tem conta definida" == d.motivo
    d = destino_do_arquivo("ESP-ING-X.mp4", (), MAPA)
    assert d.conta is None and "mais de um idioma no nome do arquivo (ESP, ING)" == d.motivo


def test_o_nome_do_criativo_da_mensagem_nao_decide_a_conta():
    # 18/11/2026: o texto da mensagem ("a moto do cunhado - ing") não entra na decisão; só o Drive decide.
    # A assinatura nem aceita mais a conta da mensagem, e o nome do ARQUIVO continua valendo pela sigla.
    assert not any(p.name == "reserva" for p in inspect.signature(destino_do_arquivo).parameters.values())
    assert destino_do_arquivo("ESP-X.mp4", (), MAPA).conta == "USD 05"
    assert destino_do_arquivo("X.mp4", ("Criativos Espanhol",), MAPA).conta == "USD 05"


def test_mapa_de_idiomas_da_config():
    contas_5 = Contas({"USD 01": "act_1", "USD 02": "act_2", "USD 03": "act_3", "USD 04": "act_4", "USD 05": "act_5"})
    assert ler_conta_por_idioma(None, contas_5) == MAPA
    # Sem USD 05 em META_CONTAS, ESP e KOR ficam de fora (decisão humana, nunca caem errado na USD 04)
    contas_4 = Contas({"USD 01": "act_1", "USD 02": "act_2", "USD 03": "act_3", "USD 04": "act_4"})
    mapa_sem_05 = ler_conta_por_idioma(None, contas_4)
    assert "KOR" not in mapa_sem_05 and "ESP" not in mapa_sem_05
    assert mapa_sem_05 == {k: v for k, v in MAPA.items() if k not in ("ESP", "KOR")}
    assert mapa_sem_05["FRA"] == "USD 04"
    contas = Contas({"USD 01": "act_1", "USD 02": "act_2"})
    # USD 01 em META_CONTAS não atrai nenhum idioma: só a USD 02 (ING) sobra do padrão
    assert ler_conta_por_idioma(None, contas) == {"ING": "USD 02"}
    assert ler_conta_por_idioma('{"esp": "usd 2", "ale": "USD 01"}', contas) == {"ESP": "USD 02", "ALE": "USD 01"}
    assert ler_conta_por_idioma(None, Contas({"USD 01": "act_1"})) == {}
    # Só com a USD 04: FRA e todos os "outros" idiomas; ESP, ING e KOR ficam de fora
    so_04 = ler_conta_por_idioma(None, Contas({"USD 04": "act_4"}))
    assert so_04 == {k: v for k, v in MAPA.items() if v == "USD 04"} and so_04["FRA"] == "USD 04"
    with pytest.raises(ConfigInvalida, match="idioma 'XX'"):
        ler_conta_por_idioma('{"XX": "USD 01"}', contas)
    with pytest.raises(ConfigInvalida, match="'USD 9' não está"):
        ler_conta_por_idioma('{"ESP": "USD 9"}', contas)
