from monitor import claves


def _semana(i1=-0.46, i0=-0.62):
    return {
        "i1": i1, "i0": i0,
        "componentes": {"reservas": -0.4, "vol_ccl": 0.16},
        "bloques": {
            "cambiaria": {"label": "Presión cambiaria", "v1": -1.2, "v0": -1.4},
            "dolarizacion": {"label": "Dolarización de portafolios", "v1": -4.8, "v0": -4.2},
            "extranjerizacion": {"label": "Extranjerización de portafolios", "v1": 3.6, "v0": 3.0},
        },
    }


def test_claves_automaticas(tmp_path):
    c = claves.generar("2026-11-13", _semana(-1.0, -0.4), dir_=tmp_path)
    assert c["origen"] == "automatico" and c["semana_txt"] == "9 al 13 de noviembre"
    tit = [i["titular"] for i in c["items"]]
    assert tit[0] == "Se amplía el alivio sobre el peso."
    assert tit[1] == "Las reservas subieron."  # bajó el índice: lo explica la suba de reservas
    assert any("demanda de cobertura" in t for t in tit)
    assert any("activos argentinos" in t for t in tit)
    assert 3 <= len(c["items"]) <= 4


def test_etiqueta_semana_entre_meses():
    assert claves.etiqueta_semana("2026-10-02") == "28 de septiembre al 2 de octubre"


def test_claves_editoriales(tmp_path):
    (tmp_path / "2026-11-15.md").write_text("<!-- nota -->\n**Se modera la presión.** El índice bajó.\n\n**Segunda.** Texto\nen dos líneas.\n", encoding="utf-8")
    (tmp_path / "2026-11-06.md").write_text("**De la semana anterior.** No va.\n", encoding="utf-8")
    c = claves.generar("2026-11-13", _semana(), dir_=tmp_path)
    assert c["origen"] == "editorial" and c["fecha"] == "2026-11-13"
    assert c["items"] == [{"titular": "Se modera la presión.", "bajada": "El índice bajó."},
                          {"titular": "Segunda.", "bajada": "Texto en dos líneas."}]


def test_noticias_se_suman(tmp_path):
    (tmp_path / "2026-11-20-noticia.md").write_text("**El riesgo país superó los 1.000 puntos.** Saltó 14%.\n", encoding="utf-8")
    (tmp_path / "2026-11-13-noticia.md").write_text("**De otra semana.** No va.\n", encoding="utf-8")
    c = claves.generar("2026-11-20", _semana(), dir_=tmp_path)
    assert c["origen"] == "automatico" and len(c["items"]) >= 3
    assert c["noticias"] == [{"titular": "El riesgo país superó los 1.000 puntos.", "bajada": "Saltó 14%.", "fecha": "2026-11-20"}]


def test_bajada_del_mail(tmp_path):
    (tmp_path / "2026-11-20.md").write_text("Semana de tensión.\n\n**Clave uno.** Texto.\n", encoding="utf-8")
    c = claves.generar("2026-11-20", _semana(), dir_=tmp_path)
    assert c["bajada"] == "Semana de tensión." and c["items"] == [{"titular": "Clave uno.", "bajada": "Texto."}]
    (tmp_path / "2026-11-20.md").write_text("Sólo la bajada.\n", encoding="utf-8")
    c = claves.generar("2026-11-20", _semana(), dir_=tmp_path)
    assert c["bajada"] == "Sólo la bajada." and c["origen"] == "automatico"
