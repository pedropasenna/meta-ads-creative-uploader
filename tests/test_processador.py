import hashlib

import httpx

from falsos import campos_do_corpo, erro_meta
from upload_meta.drive import Drive, SemAcesso
from upload_meta.meta import ErroDaMeta, Meta

PASTA = "https://drive.google.com/drive/folders/PASTA00001"
JPG = b"\xff\xd8 imagem jpg"
MP4 = b"0123456789abcdefghij-video"  # 26 bytes, trecho da Meta = 4


def entrega(f):
    """Arquivos com a sigla do idioma no nome: é o que decide a conta (18/11/2026: a mensagem não decide)."""
    f.pasta("PASTA00001")
    f.pasta("SUBPASTA01", pai="PASTA00001", nome="variacoes")
    f.arquivo("IMG0000001", "ESP-JOAOSILVAXYZ001_v1.jpg", "image/jpeg", JPG, "PASTA00001")
    f.arquivo("VID0000001", "ESP-JOAOSILVAXYZ001_v2.mp4", "video/mp4", MP4, "SUBPASTA01")
    f.arquivo("DOC0000001", "roteiro.pdf", "application/pdf", b"%PDF", "PASTA00001")
    f.arquivo("WEBP000001", "ESP-capa.webp", "image/webp", b"RIFF", "PASTA00001")


def test_pedido_completo(proc, falsos, banco):
    entrega(falsos)
    texto = proc.responder(f"/criativos usd 1 {PASTA}", mensagem_id="MSG1")

    assert falsos.imagens == {"ESP-JOAOSILVAXYZ001_v1.jpg": JPG}
    assert falsos.videos == {"ESP-JOAOSILVAXYZ001_v2.mp4": MP4}  # chegou inteiro, em 7 trechos
    assert "*/criativos USD 05*" in texto and "2 de 3 na biblioteca" in texto
    assert "1 arquivo(s) ignorado(s)" in texto
    assert "ESP-capa.webp" in texto and "https://drive.google.com/file/d/WEBP000001/view" in texto

    [erro] = banco.erros()
    assert (erro["arquivo_nome"], erro["arquivo_link"], erro["link_pasta"], erro["etapa"], erro["conta"],
            erro["mensagem_id"]) == ("ESP-capa.webp", "https://drive.google.com/file/d/WEBP000001/view", PASTA,
                                     "validar", "USD 05", "MSG1")
    assert {r["meta_id"] for r in banco._c.execute("SELECT meta_id FROM enviados")} == {
        "hash-ESP-JOAOSILVAXYZ001_v1.jpg", "v1"}


def test_reenvio_pula_o_que_ja_subiu(proc, falsos):
    entrega(falsos)
    proc.responder(f"/criativos USD 01 {PASTA}")
    n_imagens = len([p for p in falsos.pedidos if p.url.path.endswith("/adimages")])
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert len([p for p in falsos.pedidos if p.url.path.endswith("/adimages")]) == n_imagens
    assert "2 já estavam lá antes" in texto


def test_mesmo_conteudo_em_outra_pasta_nao_sobe_de_novo(proc, falsos):
    entrega(falsos)
    proc.responder(f"/criativos USD 01 {PASTA}")
    falsos.pasta("OUTRA00001")
    falsos.arquivo("IMGCOPIA01", "copia.jpg", "image/jpeg", JPG, "OUTRA00001", md5=hashlib.md5(JPG).hexdigest())
    texto = proc.responder("/criativos USD 01 https://drive.google.com/drive/folders/OUTRA00001")
    assert "copia.jpg" not in falsos.imagens and "1 já estavam lá antes" in texto


def test_outra_conta_sobe_de_novo(proc, falsos):
    # O "já subiu" é por (conta, arquivo): o mesmo arquivo em outra conta sobe de novo.
    # 18/11/2026: a outra conta vem da decisão na tela, não da mensagem (que não decide mais nada).
    entrega(falsos)
    proc.responder(f"/criativos {PASTA}")
    texto = proc.responder(f"/criativos {PASTA}")
    assert "2 de 3 na biblioteca" in texto and "2 já estavam lá antes" in texto

    assert proc.subir_decidido("USD 02", "IMG0000001", PASTA) == ("enviada", None)
    assert proc.subir_decidido("USD 02", "IMG0000001", PASTA) == ("enviada", "já estava na biblioteca desta conta")
    assert any("/act_222/adimages" in str(p.url) for p in falsos.pedidos)


def test_erro_da_meta_e_resolvido_no_reenvio(proc, falsos, banco):
    entrega(falsos)
    falsos.falhas_meta_imagem["ESP-JOAOSILVAXYZ001_v1.jpg"] = erro_meta(400, "Invalid image", 100)
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert "ESP-JOAOSILVAXYZ001_v1.jpg: Meta: Invalid image · código 100 · fbtrace_id abc" in texto
    assert banco.contar_erros_abertos() == 2  # a imagem + o webp

    falsos.falhas_meta_imagem.clear()
    proc.responder(f"/criativos USD 01 {PASTA}")
    abertos = [e["arquivo_nome"] for e in banco.erros()]
    assert abertos == ["ESP-capa.webp", "ESP-capa.webp"]  # o webp continua falhando; a imagem foi resolvida
    [img] = [e for e in banco.erros(abertos=False) if e["arquivo_nome"] == "ESP-JOAOSILVAXYZ001_v1.jpg"]
    assert img["resolvido_em"] is not None and img["etapa"] == "enviar"


def test_falha_passageira_tenta_de_novo(proc, falsos, relogio):
    entrega(falsos)
    falsos.falhas_passageiras.append("/v23.0/act_555/advideos")
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert falsos.videos == {"ESP-JOAOSILVAXYZ001_v2.mp4": MP4} and "2 de 3" in texto
    assert relogio.sonos[0] == 2


def test_pasta_sem_acesso_vira_erro_do_pedido_e_some_quando_libera(proc, falsos, banco):
    entrega(falsos)
    falsos.sem_acesso.add("PASTA00001")
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert "Não deu para processar" in texto and "pasta sem acesso" in texto
    [erro] = banco.erros()
    assert erro["etapa"] == "listar" and erro["arquivo_nome"] is None and erro["link_pasta"] == PASTA

    falsos.sem_acesso.clear()
    proc.responder(f"/criativos USD 01 {PASTA}")
    assert [e["arquivo_nome"] for e in banco.erros()] == ["ESP-capa.webp"]


def test_conta_escrita_na_mensagem_e_ignorada(proc, falsos, banco):
    # 18/11/2026: o que vem na mensagem é o nome do criativo ("a moto do cunhado - ing"), não a conta.
    entrega(falsos)
    a = proc.atender(f"/criativos USD 7 {PASTA}")
    assert "na mensagem não é uma conta" not in a.texto
    assert not a.pendencias and "conta" not in a.resultado
    assert "ESP-JOAOSILVAXYZ001_v1.jpg" in falsos.imagens  # subiu pelo idioma do nome, não pela conta da mensagem
    assert [e["etapa"] for e in banco.erros()] == ["validar"]  # só o webp, que nenhuma conta aceita


def test_conversa_na_mensagem_nao_muda_a_conta(proc, falsos):
    entrega(falsos)
    a = proc.atender(f"segue os de hoje {PASTA}")
    assert a.resultado["tipo"] == "upload" and not a.pendencias
    assert "ESP-JOAOSILVAXYZ001_v1.jpg" in falsos.imagens

    b = proc.atender(f"a moto do cunhado - ing USD 01 {PASTA}")
    assert not b.pendencias and "a moto do cunhado" not in b.texto  # o nome do criativo não vira conta nem aviso


def test_sem_link(proc):
    assert "Faltou o link do Drive" in proc.responder("/criativos USD 01")


def test_credencial_do_google_expirada_para_o_pedido(proc, falsos, banco):
    entrega(falsos)
    falsos.token_revogado = True
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert "autorize de novo" in texto
    assert banco.erros()[0]["etapa"] == "listar"


def test_video_rejeitado_no_processamento(proc, falsos, banco):
    entrega(falsos)
    falsos.status_video = "error"
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert "ESP-JOAOSILVAXYZ001_v2.mp4: Meta: o vídeo falhou no processamento" in texto
    assert {e["etapa"] for e in banco.erros()} == {"processar_meta", "validar"}


def test_video_ainda_processando_conta_como_enviado(proc, falsos, relogio):
    entrega(falsos)
    falsos.status_video = "processing"
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert "1 vídeo(s) ainda processando na Meta: ESP-JOAOSILVAXYZ001_v2.mp4" in texto
    assert relogio.agora >= 60


def test_videos_sobem_todos_antes_de_esperar_o_processamento(proc, falsos, relogio, banco):
    falsos.pasta("PASTA00001")
    for i in (1, 2, 3):
        falsos.arquivo(f"VID000000{i}", f"ESP-v{i}.mp4", "video/mp4", MP4, "PASTA00001")
    falsos.status_por_titulo = {"ESP-v1.mp4": "processing", "ESP-v2.mp4": "error", "ESP-v3.mp4": "ready"}
    texto = proc.responder(f"/criativos USD 01 {PASTA}")

    caminhos = [(p.method, p.url.path) for p in falsos.pedidos if p.url.host == "graph.facebook.com"]
    primeiro_status = next(i for i, (m, _) in enumerate(caminhos) if m == "GET")
    assert all(m == "POST" for m, _ in caminhos[:primeiro_status])  # os 3 subiram antes da 1ª conferência
    assert sum(1 for m, _ in caminhos[primeiro_status:] if m == "POST") == 0
    assert relogio.agora < 2 * 60  # um prazo só (60 s no teste), não um por vídeo
    assert "2 de 3 na biblioteca" in texto and "processando na Meta: ESP-v1.mp4" in texto
    assert "ESP-v2.mp4: Meta: o vídeo falhou no processamento" in texto
    assert {r["arquivo_nome"] for r in banco._c.execute("SELECT arquivo_nome FROM enviados")} == {"ESP-v1.mp4", "ESP-v3.mp4"}


def test_imagem_grande_demais(proc, falsos):
    falsos.pasta("PASTA00001")
    falsos.arquivo("IMG0000001", "ESP-gigante.png", "image/png", b"x", "PASTA00001")
    falsos._meta_do_item_original = falsos._meta_do_item
    falsos._meta_do_item = lambda fid, d: {**falsos._meta_do_item_original(fid, d), "size": str(31 * 1024 * 1024)}
    texto = proc.responder(f"/criativos USD 01 {PASTA}")
    assert "ESP-gigante.png: 31 MB passa do limite da Meta (30 MB)" in texto


def test_link_de_arquivo_unico(proc, falsos):
    entrega(falsos)
    texto = proc.responder("/criativos USD 01 https://drive.google.com/file/d/IMG0000001/view?usp=sharing")
    assert "1 de 1 na biblioteca" in texto


def test_consulta_de_erros(proc, falsos):
    entrega(falsos)
    assert proc.responder("/criativos erros") == "Nenhum erro em aberto no upload de criativos."
    proc.responder(f"/criativos USD 01 {PASTA}")
    texto = proc.responder("/criativos erros")
    assert "Erros em aberto no upload: 1" in texto
    assert "USD 05 · ESP-capa.webp (validar)" in texto and "file/d/WEBP000001" in texto


def test_mensagem_comum_e_ignorada(proc):
    assert proc.responder("bom dia") is None


# --- clientes isolados ---------------------------------------------------------------


def test_drive_baixa_trecho_com_range(falsos, relogio):
    entrega(falsos)
    with falsos.cliente() as http:
        d = Drive(http, "c", "s", "r", relogio=relogio, dormir=relogio.dormir)
        assert d.baixar_trecho("VID0000001", 4, 8) == b"4567"
        try:
            d.info("NAOEXISTE01")
        except SemAcesso:
            pass
        else:
            raise AssertionError("esperava SemAcesso")
    tokens = [p for p in falsos.pedidos if p.url.host == "oauth2.googleapis.com"]
    assert len(tokens) == 1  # token reaproveitado


def test_meta_erro_definitivo_nao_repete(relogio):
    chamadas = []

    def tratar(req):
        chamadas.append(req)
        return erro_meta(400, "Permissions error", 200)
    with httpx.Client(transport=httpx.MockTransport(tratar)) as http:
        m = Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir)
        try:
            m.enviar_imagem("act_1", "a.jpg", b"x", "image/jpeg")
        except ErroDaMeta as e:
            assert "Permissions error · código 200" in str(e) and e.codigo == 200
        else:
            raise AssertionError("esperava ErroDaMeta")
    assert len(chamadas) == 1


# --- resumo estruturado (criativos_upload_pedidos.resultado, tela "Upload Meta" do clickup) ---------

def test_atender_devolve_o_resumo_por_pasta(proc, falsos):
    entrega(falsos)
    a = proc.atender(f"/criativos usd 1 {PASTA}", mensagem_id="MSG1")
    assert "2 de 3 na biblioteca" in a.texto
    assert a.resultado == {"tipo": "upload", "pastas": [{
        "link": PASTA, "subidos": 2, "ja_estavam": 0, "processando": 0, "ignorados": 1, "erro_do_pedido": None,
        "total_falhas": 1, "falhas": [{"nome": "ESP-capa.webp", "link": "https://drive.google.com/file/d/WEBP000001/view",
                                       "etapa": "validar", "conta": "USD 05",
                                       "detalhe": "formato image/webp não é aceito pela Meta; use JPG ou PNG"}],
        "por_conta": {"USD 05": {"subidos": 2, "ja_estavam": 0, "falhas": 1}}, "aguardando": 0,
    }]}
    assert a.pendencias == ()
    [pasta] = proc.atender(f"/criativos USD 01 {PASTA}").resultado["pastas"]
    assert (pasta["subidos"], pasta["ja_estavam"]) == (0, 2)


def test_resumo_de_pasta_sem_acesso(proc, falsos):
    entrega(falsos)
    falsos.sem_acesso.add("PASTA00001")
    [pasta] = proc.atender(f"/criativos USD 01 {PASTA}").resultado["pastas"]
    assert "pasta sem acesso" in pasta["erro_do_pedido"] and pasta["subidos"] == 0


def test_resumo_de_pedido_invalido_e_de_consulta(proc, falsos):
    entrega(falsos)
    [pasta] = proc.atender(f"/criativos {PASTA}").resultado["pastas"]
    assert (pasta["subidos"], pasta["aguardando"]) == (2, 0)  # conta pelo idioma; nada esperando decisão
    assert proc.atender("/criativos").resultado == {"tipo": "pedido_invalido", "detalhe": "faltou o link do Drive"}
    assert proc.atender("/criativos erros").resultado == {"tipo": "consulta_erros", "abertos": 1}  # o webp
    assert proc.atender("bom dia").resultado is None


# --- conta pelo idioma (10/12/2026: ESP -> USD 05, FRA -> USD 04, inglês -> USD 02; sem idioma -> decisão na tela) --------

def entrega_com_idiomas(f):
    f.pasta("PASTA00001", nome="Entrega 16-11")
    f.pasta("SUBING0001", pai="PASTA00001", nome="INGLES")
    f.arquivo("ESPIMG0001", "ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg", "image/jpeg", JPG + b"1", "PASTA00001")
    f.arquivo("FRAVID0001", "BRAND-FRA-LE-MECANICIEN-C1G4.mp4", "video/mp4", MP4, "PASTA00001")
    f.arquivo("INGIMG0001", "ING-THE-MECHANIC-C1G4.jpg", "image/jpeg", JPG + b"2", "PASTA00001")
    f.arquivo("SEMIDI0001", "EL-MECANICO-v3.jpg", "image/jpeg", JPG + b"3", "PASTA00001")
    f.arquivo("ALEIMG0001", "ALE-DER-MECHANIKER.jpg", "image/jpeg", JPG + b"4", "PASTA00001")
    f.arquivo("PASING0001", "THE-MECHANIC-v2.jpg", "image/jpeg", JPG + b"5", "SUBING0001")


def contas_usadas(falsos) -> dict[str, str]:
    """nome do arquivo -> act para onde subiu (imagem pelo filename; vídeo pelo title do finish)."""
    saida = {}
    for p in falsos.pedidos:
        if p.url.host != "graph.facebook.com" or p.method != "POST":
            continue
        campos = campos_do_corpo(p)
        nome = campos.get("filename__filename") or (campos.get("title") if campos.get("upload_phase") == "finish" else None)
        if nome:
            saida[nome] = p.url.path.split("/")[2]
    return saida


def test_cada_arquivo_vai_para_a_conta_do_seu_idioma(proc, falsos):
    entrega_com_idiomas(falsos)
    a = proc.atender(f"/criativos {PASTA}", mensagem_id="MSG1")
    assert contas_usadas(falsos) == {
        "ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg": "act_555", "BRAND-FRA-LE-MECANICIEN-C1G4.mp4": "act_444",
        "ING-THE-MECHANIC-C1G4.jpg": "act_222", "THE-MECHANIC-v2.jpg": "act_222",
        "ALE-DER-MECHANIKER.jpg": "act_444"}
    assert a.texto.startswith("*/criativos*\n5 de 5 na biblioteca.\nPor conta: USD 02: 2 · USD 04: 2 · USD 05: 1")
    assert "1 sem conta definida, esperando decisão no clickup" in a.texto
    assert "• EL-MECANICO-v3.jpg: sem idioma no nome do arquivo nem da pasta" in a.texto
    assert [p for p in a.pendencias] == [{
        "link_pasta": PASTA, "arquivo_drive_id": "SEMIDI0001", "nome": "EL-MECANICO-v3.jpg",
        "mime": "image/jpeg", "tamanho": len(JPG) + 1, "caminho": "Entrega 16-11",
        "motivo": "sem idioma no nome do arquivo nem da pasta", "idioma": None}]
    [pasta] = a.resultado["pastas"]
    assert "conta" not in a.resultado and pasta["aguardando"] == 1  # a conta da mensagem não vai mais no resumo
    assert pasta["por_conta"] == {"USD 02": {"subidos": 2, "ja_estavam": 0, "falhas": 0},
                                  "USD 04": {"subidos": 2, "ja_estavam": 0, "falhas": 0},
                                  "USD 05": {"subidos": 1, "ja_estavam": 0, "falhas": 0}}
    assert "USD 01" not in pasta["por_conta"] and "USD 03" not in pasta["por_conta"]


def test_matriz_novos_idiomas_sobe_100_por_cento_na_usd_04_e_nada_na_usd_03(proc, falsos):
    """Regra 10/12/2026: nada sobe na USD 01 nem na USD 03. ESP e coreano (KOR/COR/KR/pasta Coreano) sobem na
    USD 05, ING/ENG na USD 02; FRA e todos os demais idiomas caem na USD 04."""
    falsos.pasta("PASTA00001", nome="Lote Geral")
    falsos.pasta("PASITA0001", pai="PASTA00001", nome="Criativos Itália")
    falsos.pasta("PASHIN0001", pai="PASTA00001", nome="Criativos Hindi")
    falsos.pasta("PASKOR0001", pai="PASTA00001", nome="Criativos Coreano")
    arquivos = [
        ("ARQ0000001", "ESP-A.jpg", "PASTA00001", "act_555"),
        ("ARQ0000002", "FRA-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000003", "ING-A.jpg", "PASTA00001", "act_222"),
        ("ARQ0000004", "O-MECANICO-ENG-C1G1.jpg", "PASTA00001", "act_222"),
        ("ARQ0000005", "HIN-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000006", "HINDI-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000007", "ITA-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000008", "JAP-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000009", "ALE-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000010", "DE-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000011", "PT-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000012", "KOR-A.jpg", "PASTA00001", "act_555"),
        ("ARQ0000018", "R100-COR-A-MAE-DO-MIN-JUN-C1G1.jpg", "PASTA00001", "act_555"),
        ("ARQ0000019", "SEM-SIGLA-KOR.jpg", "PASKOR0001", "act_555"),
        ("ARQ0000013", "ARA-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000014", "RUS-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000015", "MAND-A.jpg", "PASTA00001", "act_444"),
        ("ARQ0000016", "SEM-SIGLA-ITA.jpg", "PASITA0001", "act_444"),
        ("ARQ0000017", "SEM-SIGLA-HIN.jpg", "PASHIN0001", "act_444"),
    ]
    for i, (fid, nome, pai, _) in enumerate(arquivos):
        falsos.arquivo(fid, nome, "image/jpeg", JPG + f"{i}".encode(), pai)

    a = proc.atender(f"/criativos {PASTA}")
    assert a.pendencias == ()
    usadas = contas_usadas(falsos)
    assert usadas == {nome: act for _, nome, _, act in arquivos}
    assert "act_111" not in usadas.values() and "act_333" not in usadas.values()
    [pasta] = a.resultado["pastas"]
    assert "USD 01" not in pasta["por_conta"] and "USD 03" not in pasta["por_conta"]
    assert pasta["por_conta"] == {
        "USD 02": {"subidos": 2, "ja_estavam": 0, "falhas": 0},
        "USD 04": {"subidos": 13, "ja_estavam": 0, "falhas": 0},
        "USD 05": {"subidos": 4, "ja_estavam": 0, "falhas": 0},
    }


def test_processador_sem_usd_05_manda_coreano_para_decisao(falsos, banco, relogio):
    """Se USD 05 não estiver em META_CONTAS, coreano vira pendência (nunca cai errado na USD 04)."""
    from upload_meta.config import Contas
    from upload_meta.processador import Processador
    http = falsos.cliente()
    try:
        sem_05 = Processador(banco, Drive(http, "cid", "segredo", "refresh", relogio=relogio, dormir=relogio.dormir),
                             Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir),
                             Contas({"USD 01": "act_111", "USD 02": "act_222", "USD 04": "act_444"}), espera_video_s=60)
        falsos.pasta("PASTA00001", nome="Lote")
        falsos.arquivo("KOR0000001", "R100-COR-A-MAE-DO-MIN-JUN-C1G1.jpg", "image/jpeg", JPG, "PASTA00001")
        falsos.arquivo("ALE0000001", "ALE-DER-MECHANIKER.jpg", "image/jpeg", JPG + b"1", "PASTA00001")
        a = sem_05.atender(f"/criativos {PASTA}")
        assert contas_usadas(falsos) == {"ALE-DER-MECHANIKER.jpg": "act_444"}
        assert {p["nome"]: p["motivo"] for p in a.pendencias} == {
            "R100-COR-A-MAE-DO-MIN-JUN-C1G1.jpg": "coreano (KOR) não tem conta definida",
        }
    finally:
        http.close()


def test_processador_sem_usd_04_em_meta_contas_manda_novos_idiomas_para_decisao(falsos, banco, relogio):
    from upload_meta.config import Contas
    from upload_meta.processador import Processador
    http = falsos.cliente()
    try:
        sem_04 = Processador(banco, Drive(http, "cid", "segredo", "refresh", relogio=relogio, dormir=relogio.dormir),
                             Meta(http, "meta-tk", relogio=relogio, dormir=relogio.dormir),
                             Contas({"USD 02": "act_222", "USD 05": "act_555"}), espera_video_s=60)
        entrega_com_idiomas(falsos)
        a = sem_04.atender(f"/criativos {PASTA}")
        # sem a USD 04, vão para decisão os idiomas que dependem dela: ALE (novos idiomas) e também FRA (10/12/2026)
        assert contas_usadas(falsos) == {"ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg": "act_555",
                                         "ING-THE-MECHANIC-C1G4.jpg": "act_222", "THE-MECHANIC-v2.jpg": "act_222"}
        assert {p["nome"]: p["motivo"] for p in a.pendencias} == {
            "ALE-DER-MECHANIKER.jpg": "alemão (ALE) não tem conta definida",
            "BRAND-FRA-LE-MECANICIEN-C1G4.mp4": "francês (FRA) não tem conta definida",
            "EL-MECANICO-v3.jpg": "sem idioma no nome do arquivo nem da pasta",
        }
    finally:
        http.close()


def test_arquivo_sem_idioma_espera_decisao_mesmo_com_conta_na_mensagem(proc, falsos):
    # 18/11/2026: a conta na mensagem não vale nem para arquivo sem idioma nenhum ("EL-MECANICO-v3.jpg").
    entrega_com_idiomas(falsos)
    a = proc.atender(f"/criativos USD 02 {PASTA}")
    usadas = contas_usadas(falsos)
    assert "EL-MECANICO-v3.jpg" not in usadas
    assert usadas["ESP-EL-MECANICO-C1G4-COPY-JOAOXYZ064.jpg"] == "act_555"
    assert usadas["ALE-DER-MECHANIKER.jpg"] == "act_444"
    assert {p["nome"] for p in a.pendencias} == {"EL-MECANICO-v3.jpg"}


def test_subir_o_que_foi_decidido_na_tela(proc, falsos):
    entrega_com_idiomas(falsos)
    proc.atender(f"/criativos {PASTA}")
    assert proc.subir_decidido("USD 01", "SEMIDI0001", PASTA, mensagem_id="MSG1") == ("enviada", None)
    assert contas_usadas(falsos)["EL-MECANICO-v3.jpg"] == "act_111"
    assert proc.subir_decidido("USD 01", "SEMIDI0001", PASTA) == ("enviada", "já estava na biblioteca desta conta")
    # a mesma pasta de novo: o decidido conta como "já estavam", não vira pendência outra vez
    a = proc.atender(f"/criativos {PASTA}")
    assert [p["nome"] for p in a.pendencias] == []
    por_conta = a.resultado["pastas"][0]["por_conta"]
    assert por_conta["USD 01"]["ja_estavam"] == 1  # só o decidido à mão está na USD 01
    assert sum(c["ja_estavam"] for c in por_conta.values()) == 6  # os 5 do idioma + o decidido


def test_subir_decidido_com_erro(proc, falsos):
    entrega_com_idiomas(falsos)
    assert proc.subir_decidido("USD 9", "SEMIDI0001", PASTA) == ("erro", "a conta 'USD 9' não está em META_CONTAS")
    status, detalhe = proc.subir_decidido("USD 01", "NAOEXISTE1", PASTA)
    assert status == "erro" and detalhe.startswith("Abrir no Drive:")
    falsos.falhas_meta_imagem["EL-MECANICO-v3.jpg"] = erro_meta(400, "Invalid image", 100)
    status, detalhe = proc.subir_decidido("USD 01", "SEMIDI0001", PASTA)
    assert status == "erro" and detalhe.startswith("Enviar para a Meta: Meta: Invalid image")


def test_webp_sem_idioma_falha_em_vez_de_pedir_decisao(proc, falsos, banco):
    # formato que nenhuma conta aceita não vale pedir decisão de conta: vira erro na hora
    falsos.pasta("PASTA00001")
    falsos.arquivo("WEBP000001", "capa.webp", "image/webp", b"RIFF", "PASTA00001")
    a = proc.atender(f"/criativos {PASTA}")
    assert a.pendencias == () and "capa.webp: formato image/webp" in a.texto
    assert banco.erros()[0]["conta"] is None


# --- nome sem extensão (17/11/2026: "[IMG]-ESP-2-…-16/11/2026" voltava "The type of file is not supported") ---

def test_nome_para_meta_leva_a_extensao_do_mime():
    from upload_meta.meta import nome_para_meta
    assert nome_para_meta("[IMG]-ESP-2-MULHERDISRUPTIVA40MAIS-GUILHERME-16/11/2026", "image/png") == \
        "[IMG]-ESP-2-MULHERDISRUPTIVA40MAIS-GUILHERME-16-11-2026.png"
    assert nome_para_meta("ESP-X.jpg", "image/jpeg") == "ESP-X.jpg"
    assert nome_para_meta("ESP-X.JPG", "image/jpeg") == "ESP-X.JPG"
    assert nome_para_meta("ESP-X.mp4", "video/mp4") == "ESP-X.mp4"
    assert nome_para_meta("ESP-X-v1.2", "video/quicktime") == "ESP-X-v1.2.mov"
    assert nome_para_meta("R1000-ESP-VOLANTE-16-11-2026", "video/mp4") == "R1000-ESP-VOLANTE-16-11-2026.mp4"


def test_arquivo_sem_extensao_sobe_com_extensao_e_na_conta_do_idioma(proc, falsos):
    falsos.pasta("PASTA00001", nome="Entrega")
    falsos.arquivo("SEMEXT0001", "[IMG]-ESP-2-MULHER-16/11/2026", "image/png", JPG, "PASTA00001")
    falsos.arquivo("SEMEXT0002", "R1000-ESP-PEAO-C1G1-16-11-2026", "video/mp4", MP4, "PASTA00001")
    a = proc.atender(f"/criativos {PASTA}")
    assert a.pendencias == ()
    assert "[IMG]-ESP-2-MULHER-16-11-2026.png" in falsos.imagens
    usadas = contas_usadas(falsos)
    assert usadas["[IMG]-ESP-2-MULHER-16-11-2026.png"] == "act_555"
    assert usadas["R1000-ESP-PEAO-C1G1-16-11-2026"] == "act_555"  # título do vídeo continua o nome original
