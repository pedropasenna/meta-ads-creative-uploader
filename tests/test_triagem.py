"""Triagem de reprovados antes da subida (corpo.py + triagem.py + processador.planejar)."""

from datetime import datetime, timezone

import pytest

from upload_meta.corpo import corpo, mesmo_corpo, titulo
from upload_meta.triagem import Triagem, TriagemIndisponivel

PASTA = "https://drive.google.com/drive/folders/PASTA00001"
JPG = b"\xff\xd8 imagem jpg"


# ── corpo ─────────────────────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("nome, esperado", [
    ("ESP-TresMinutos-PréGancho02-Guilherme-Moraski-WILLIAMCOELHOXYZ169-25-11-2026", "esp:tresminutos"),
    ("BRAND-ESP-LEAD-TRES-MINUTOS-C1G5-MATHEUZMARTINSXYZ136-MORASKI-14112026.mp4", "esp:tresminutos"),
    ("ING-O CAPACETE-Lead-6-C6G6-NATANFERNANDESXYZ076-Itallo-Moraski-15-10-2026", "ing:ocapacete"),
    ("P-Ganchos-2-capacete-ING-2-Moraski-EmanuelMonteiroxyz004-PEDROTORRIXYZ041-20-10-2026", "ing:capacete"),
    ("ESP-A-MAQUINA-DE-CORTAR-CABELO-Pré-Gancho-5—Itallo-Moraski–LUISSAMPAIOXYZ180–25-11-2026",
     "esp:amaquinadecortarcabelo"),
    ("ESP-OEmailDaOferta-PréGancho02-Guilherme-Guilherme-WILLIAMCOELHOXYZ169-25-11-2026", "esp:oemaildaoferta"),
    ("ING-A-LEAD-O-CARTAO-RECUSADO-REALISTA-C1G4-MORASKI-LUCASPINTOXYZ134-29-10-2026", "ing:ocartaorecusado"),
    ("DISC TOP194-ING-O-LEITE-Lead-3-C1G3-PEDROOLIVEIRAXYZ099-SIDNEY-Moraski-29102026.mp4", "ing:oleite"),
    ("[IMG]-Esp-6-ElTrabajo-Guilherme-10-08", "esp:eltrabajo"),
    ("ESP-THE-VIDEO-GAME-C1G4-MORASKI-DOUGLASSILVAXYZ204-27-10-2026", "esp:thevideogame"),
    ("ING-FAB-VAR-ANIMACAO-Pré-Gancho-10-ITALLO- Moraski-EmanuelMonteiroxyz004-21-10-26", "ing:fab"),
])
def test_corpo_tira_lead_pregancho_estilo_editor_e_data(nome, esperado):
    assert str(corpo(nome)) == esperado


def test_sem_idioma_ou_sem_titulo_nao_tem_corpo():
    assert corpo("claudao-2200") is None
    assert corpo("FRA-BRAND-LA-ANIMACAO-C1G4-GUILHERME-EMILLYMANSURXYZ035-24-09-2026") is None
    assert titulo("A-CIDADE-DELE-REALISTA-C1G3") == "acidadedele"
    assert str(corpo("A-CIDADE-DELE-REALISTA-C1G3", idioma="ING")) == "ing:acidadedele"  # idioma da pasta


def test_mesmo_corpo_vale_no_mesmo_idioma_e_sem_artigo():
    assert mesmo_corpo(corpo("ESP-LACINTAMÉTRICA-REALISTA-G2C1"), corpo("ESP-LA-CINTA-METRICA-LEAD2-C1G1"))
    assert mesmo_corpo(corpo("ING-O-CAPACETE-ANIMACAO-C1G6"), corpo("P-Ganchos-9-capacete-ING-2"))
    assert not mesmo_corpo(corpo("ESP-O-CAPACETE-C1G1"), corpo("ING-O-CAPACETE-C1G1"))  # outro idioma
    # começo igual não basta: são histórias diferentes da mesma linha
    assert not mesmo_corpo(corpo("ESP-PEAO-VIRA-DONO-C1G1"), corpo("ESP-PEÃO-VIRA-DONO-TRÊS-MINUTOS-REALISTA"))


# ── índice ────────────────────────────────────────────────────────────────────────────────────────

def _triagem(nomes, modo="bloquear"):
    linhas = [(n, "USD 02", "2026-11-25T15:00:00+00:00", "meta") for n in nomes]
    t = Triagem({"teste": lambda: linhas}, modo=modo, agora=lambda: datetime(2026, 11, 30, tzinfo=timezone.utc))
    t.montar()
    return t


def test_bloqueia_lead_e_pregancho_do_mesmo_corpo():
    t = _triagem(["ESP-TresMinutos-PréGancho02-Guilherme-Moraski-WILLIAMCOELHOXYZ169-25-11-2026"])
    b = t.verificar("BRAND-ESP-LEAD-TRES-MINUTOS-C1G5-OUTROXYZ001-01-12-2026.mp4")
    assert b is not None and str(b.corpo) == "esp:tresminutos"
    assert "USD 02, 25/11" in b.motivo("USD 05") and "(USD 05 pela regra do idioma)" in b.motivo("USD 05")
    assert t.verificar("ESP-OUTRA-HISTORIA-C1G1-OUTROXYZ001.mp4") is None


def test_disc_so_e_barrado_por_reprovado_com_disc():
    t = _triagem(["ESP-O-LEITE-C1G1-XYXYZ001"])
    assert t.verificar("disc ESP-O-LEITE-C1G1-XYXYZ001.mp4") is None  # o "disc" existe para subir de novo
    t = _triagem(["ESP-O-LEITE-C1G1-XYXYZ001", "DISC TOP12-ESP-O-LEITE-C1G2"])
    assert t.verificar("disc ESP-O-LEITE-C1G3.mp4") is not None


def test_sem_indice_avisa_e_fonte_fora_nao_derruba():
    t = Triagem({"fora": lambda: (_ for _ in ()).throw(RuntimeError("caiu"))})
    with pytest.raises(TriagemIndisponivel):
        t.verificar("ESP-O-LEITE-C1G1")
    with pytest.raises(RuntimeError):
        t.montar()
    assert t.rodar_se_for_hora() in (True, False)  # nunca levanta


# ── no pedido ─────────────────────────────────────────────────────────────────────────────────────

def _entrega(falsos):
    falsos.pasta("PASTA00001")
    falsos.arquivo("IMG0000001", "ESP-O-LEITE-Lead-2-C1G1-JOAOXYZ001.jpg", "image/jpeg", JPG, "PASTA00001")
    falsos.arquivo("IMG0000002", "ESP-OUTRA-HISTORIA-C1G1-JOAOXYZ001.jpg", "image/jpeg", JPG + b"2", "PASTA00001")


def test_pedido_barra_o_reprovado_e_vira_pendencia_com_motivo(proc, falsos):
    _entrega(falsos)
    proc.triagem = _triagem(["ESP-O-LEITE-PréGancho-4-C1G1-MARIAXYZ002-20-11-2026"])
    at = proc.atender(f"/criativos {PASTA}")

    assert set(falsos.imagens) == {"ESP-OUTRA-HISTORIA-C1G1-JOAOXYZ001.jpg"}  # o reprovado não subiu
    assert "1 barrado(s) na triagem" in at.texto and "corpo esp:oleite" in at.texto
    [p] = at.pendencias
    assert p["arquivo_drive_id"] == "IMG0000001" and p["motivo"].startswith("Triagem:")
    assert "USD 05 pela regra do idioma" in p["motivo"]
    assert at.resultado["pastas"][0]["bloqueados_triagem"] == 1


def test_liberado_na_tela_sobe_sem_passar_de_novo_pela_triagem(proc, falsos):
    _entrega(falsos)
    proc.triagem = _triagem(["ESP-O-LEITE-PréGancho-4-C1G1-MARIAXYZ002-20-11-2026"])
    assert proc.subir_decidido("USD 01", "IMG0000001", PASTA) == ("enviada", None)
    assert "ESP-O-LEITE-Lead-2-C1G1-JOAOXYZ001.jpg" in falsos.imagens


def test_modo_avisar_sobe_e_avisa(proc, falsos):
    _entrega(falsos)
    proc.triagem = _triagem(["ESP-O-LEITE-C1G9"], modo="avisar")
    at = proc.atender(f"/criativos {PASTA}")
    assert len(falsos.imagens) == 2 and not at.pendencias
    assert "subiram, mas o mesmo corpo já foi reprovado" in at.texto


def test_sem_historico_sobe_e_diz_que_nao_checou(proc, falsos):
    _entrega(falsos)
    proc.triagem = Triagem({})  # nunca montou
    at = proc.atender(f"/criativos {PASTA}")
    assert len(falsos.imagens) == 2
    assert "triagem de reprovados não rodou" in at.texto


def test_bloqueio_sobrevive_ao_estado_do_pedido_no_modo_pc(proc, falsos):
    from upload_meta.processador import Resultado
    _entrega(falsos)
    proc.triagem = _triagem(["ESP-O-LEITE-C1G9"])
    res, _ = proc.planejar(PASTA)
    volta = Resultado.de_dict(res.para_dict())
    assert [p.bloqueio for p in volta.aguardando] == [p.bloqueio for p in res.aguardando] != [None]
