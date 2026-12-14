import pytest

from upload_meta.comando import ConsultaDeErros, PedidoDeUpload, ler_comando
from upload_meta.config import Config, ConfigInvalida, Contas, ler_contas, normalizar_conta

PASTA = "https://drive.google.com/drive/folders/1AbCdEfGhIjKlMn"
ARQ = "https://drive.google.com/file/d/1ZyXwVuTsRqPoNm/view?usp=sharing"


def test_pedido_com_link_e_conta_na_mensagem_ignorada():
    # 18/11/2026: a conta escrita na mensagem deixou de valer; ela só atrapalha ("a moto do cunhado - ing").
    assert ler_comando(f"/criativos USD 01 {PASTA}") == PedidoDeUpload([PASTA])


def test_comando_no_meio_formatacao_do_whatsapp_e_varios_links():
    c = ler_comando(f"segue pessoal\n*/criativos* — usd 2\n{PASTA}\n{ARQ}")
    assert c == PedidoDeUpload([PASTA, ARQ])


def test_conversa_depois_do_link_nao_muda_nada():
    assert ler_comando(f"/Criativos {PASTA} USD 02") == PedidoDeUpload([PASTA])


def test_consulta_de_erros():
    assert ler_comando("/criativos erros") == ConsultaDeErros()


def test_link_sem_comando_vira_pedido():
    # 17/11/2026: nos grupos ligados todo link do Drive é para upload; o /criativos é opcional.
    assert ler_comando(PASTA) == PedidoDeUpload([PASTA])
    assert ler_comando(f"olha os criativos {PASTA}") == PedidoDeUpload([PASTA])
    assert ler_comando(f"USD 02 {ARQ}") == PedidoDeUpload([ARQ])
    assert ler_comando(f"a moto do cunhado - ing {PASTA}") == PedidoDeUpload([PASTA])


def test_sem_link_e_sem_comando_nao_e_pedido():
    assert ler_comando("bom dia") is None
    assert ler_comando("/criativosnovos") is None
    assert ler_comando("olha https://youtube.com/watch?v=abc") is None
    assert ler_comando("") is None


def test_sem_link():
    assert ler_comando("/criativos USD 01") == PedidoDeUpload([])


def test_id_que_termina_em_sublinhado_nao_e_cortado():
    # 19/11/2026: ".../folders/1NPm...WR5y_" virava "...WR5y" (não existe) e o pedido falhava como "sem acesso".
    pasta = "https://drive.google.com/drive/folders/1NPmguzLKzd4VxyuoFtUMy6h6GJoWR5y_"
    assert ler_comando(f"{pasta} OS 70 DA SOGRA - ANIMAÇÃO 3D - ING - REVISADO RYHAN") == PedidoDeUpload([pasta])
    assert ler_comando(f"ARQ_1 {pasta}") == PedidoDeUpload([pasta])  # _ no meio de palavra não é marcação
    assert ler_comando(f"_veja_ {pasta}.") == PedidoDeUpload([pasta])  # itálico já fechado antes
    assert ler_comando(f"{pasta[:-1]}-") == PedidoDeUpload([pasta[:-1] + "-"])


def test_marcacao_do_whatsapp_em_volta_do_link_sai():
    assert ler_comando(f"_{PASTA}_") == PedidoDeUpload([PASTA])
    assert ler_comando(f"*segue {PASTA}*") == PedidoDeUpload([PASTA])
    assert ler_comando(f"~{ARQ}~,") == PedidoDeUpload([ARQ])
    sub = "https://drive.google.com/drive/folders/1AbCdEfGhIjKlM_"
    assert ler_comando(f"_{sub}_") == PedidoDeUpload([sub])  # tira só o _ do itálico


@pytest.mark.parametrize("texto", ["USD 01", "usd 1", "USD01", "Usd-01"])
def test_conta_resolve_qualquer_grafia(texto):
    assert Contas({"USD 01": "act_1", "USD 10": "act_10"}).resolver(texto) == ("USD 01", "act_1")


def test_conversa_depois_da_conta():
    contas = Contas({"USD 01": "act_1", "USD 01 BR": "act_9"})
    assert contas.resolver("USD 01 valeu galera") == ("USD 01", "act_1")
    assert contas.resolver("USD 01 BR valeu") == ("USD 01 BR", "act_9")


def test_conta_desconhecida():
    assert Contas({"USD 01": "act_1"}).resolver("USD 3") is None
    assert normalizar_conta("usd 010") == "USD10"


def test_contas_ambiguas_recusadas():
    with pytest.raises(ConfigInvalida, match="mesmo nome"):
        Contas({"USD 01": "act_1", "USD 1": "act_2"})


def test_meta_contas_malformada():
    with pytest.raises(ConfigInvalida):
        ler_contas('{"USD 01": "123"}')


def test_config_lista_o_que_falta():
    with pytest.raises(ConfigInvalida, match="META_TOKEN.*GOOGLE_OAUTH_REFRESH_TOKEN"):
        Config.do_ambiente({"META_CONTAS": '{"USD 01": "act_1"}', "GOOGLE_OAUTH_CLIENT_ID": "x",
                            "GOOGLE_OAUTH_CLIENT_SECRET": "y"})


def test_config_aceita_json_entre_aspas_do_env_file_do_docker():
    cfg = Config.do_ambiente({"META_TOKEN": "t", "META_CONTAS": "'{\"USD 01\": \"act_1\"}'",
                              "GOOGLE_OAUTH_CLIENT_ID": "x", "GOOGLE_OAUTH_CLIENT_SECRET": "y",
                              "GOOGLE_OAUTH_REFRESH_TOKEN": "\"z\"", "UPLOAD_INTERVALO_S": "5"})
    assert cfg.contas.resolver("usd 1") == ("USD 01", "act_1") and cfg.google_refresh_token == "z"
    assert cfg.intervalo_s == 5


def test_config_completa():
    cfg = Config.do_ambiente({"META_TOKEN": "t", "META_CONTAS": '{"USD 01": "act_1"}',
                              "GOOGLE_OAUTH_CLIENT_ID": "x", "GOOGLE_OAUTH_CLIENT_SECRET": "y",
                              "GOOGLE_OAUTH_REFRESH_TOKEN": "z", "UPLOAD_DB": "/dados/u.sqlite"})
    assert cfg.banco == "/dados/u.sqlite" and cfg.meta_versao == "v23.0" and cfg.espera_video_s == 600
