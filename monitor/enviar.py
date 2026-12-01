"""Envío por email de las claves de la semana del Termómetro cambiario (SMTP).

    python -m monitor.enviar                  # a REPORTE_PARA
    python -m monitor.enviar --para a@x.com   # prueba a otra lista
    python -m monitor.enviar --dry-run        # arma el mail y lo guarda, sin enviar

Variables de entorno (en GitHub, secretos del repositorio):
  SMTP_USER       cuenta que envía (p. ej. elibman@fund.ar)
  SMTP_PASSWORD   contraseña de aplicación de esa cuenta
  REPORTE_PARA    destinatarios separados por coma
  SMTP_HOST       por defecto smtp.gmail.com (Google Workspace)
  SMTP_PORT       por defecto 587 (STARTTLS)

El mail sale de data/monitor.json: las claves de la última semana cerrada, el
índice y los subíndices al viernes, el texto de la semana si lo hay
(reportes/textos/AAAA-MM-DD.md) y un enlace al tablero. No lleva adjuntos.
Los destinatarios van en copia oculta para no exponer la lista.
"""
from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import make_msgid
from pathlib import Path
from urllib.parse import quote

from . import config

log = logging.getLogger(__name__)

TABLERO = "https://dolar.fund.ar/"
SUSCRIPCION = "elibman@fund.ar"
ASSETS = Path(__file__).parent / "assets"
ICONO = ASSETS / "icono_fundar_blanco.png"
LOGO_NEGRO = ASSETS / "logo_fundar_negro.png"
# Formato de los envíos de Fundar (monitor de empresas, precios relativos):
# banda negra con el ícono, columna angosta en blanco, cifras en rosa,
# gráfico en tarjeta beige, botón con borde y pie negro.
INK, INK2, MUTED, BEIGE, ROSA = "#161615", "#3A3A38", "#8C8B86", "#ECEAE3", "#E46E6B"
FUENTE = "Helvetica Neue,Helvetica,Arial,sans-serif"
ANCHO = 480


def _n(v: float, dec: int = 0) -> str:
    return f"{v:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")


def _tramo(v: float) -> str:
    for desde, hasta, _, label in config.INDICE_TRAMOS:
        if desde <= v < hasta:
            return label
    return ""


def _signo(v: float, dec: int = 1) -> str:
    return ("+" if v > 0 else "−" if v < 0 else "") + _n(abs(v), dec)


def _texto_plano(t: str) -> str:
    t = t.replace("</p>", "\n\n").replace("</li>", "\n").replace("<li>", "- ").replace("</h3>", "\n")
    return html.unescape(re.sub(r"<[^>]+>", "", t)).strip()


def _signo(v: float) -> str:
    """Un valor del termómetro, de 0 a 100 (59,7)."""
    return _n(v, 1)


def grafico_png(d: dict, dias: int = 365) -> bytes | None:
    """El índice del último año en una tarjeta beige, con la marca Fundar al pie,
    como los gráficos de los otros envíos. PNG para incrustar en el mail."""
    try:
        import io
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import numpy as np
        import pandas as pd
        from matplotlib import font_manager
        from matplotlib.collections import LineCollection
    except ImportError:
        return None
    serie = pd.Series({pd.Timestamp(f): v for f, v in (d.get("ipd", {}).get("indice") or []) if v is not None}).sort_index()
    if serie.empty:
        return None
    serie = serie[serie.index >= serie.index[-1] - pd.Timedelta(days=dias)]
    fams = {f.name for f in font_manager.fontManager.ttflist}
    fuente = next((f for f in ("Helvetica Neue", "Inter", "Liberation Sans", "DejaVu Sans") if f in fams), "sans-serif")
    plt.rcParams.update({"font.family": fuente, "font.size": 9})
    colores = {k: c for k, c in [("aprec_fuerte", "#1F6B4E"), ("aprec", "#3B9E78"), ("neutral", "#8C8B86"),
                                 ("deprec", "#ED8688"), ("deprec_fuerte", "#C4505A")]}
    fig = plt.figure(figsize=(4.8, 4.2), dpi=200, facecolor=BEIGE)
    fig.text(0.05, 0.95, "¿Cómo viene la presión sobre el peso?", fontsize=10.5, fontweight="bold", color=INK, va="top")
    fig.text(0.05, 0.895, "Termómetro cambiario, de 0 a 100 (50 = neutral). Último año.", fontsize=8, color="#606060", va="top")
    fig.add_artist(plt.Line2D([0.05, 0.95], [0.86, 0.86], color="#B8B5AC", lw=0.6))
    ax = fig.add_axes([0.1, 0.2, 0.83, 0.62], facecolor=BEIGE)
    for desde, hasta, clave, _ in config.INDICE_TRAMOS:
        if clave != "neutral":
            ax.axhspan(desde, min(hasta, config.INDICE_MAX), color=colores[clave], alpha=0.08, lw=0)
    ax.axhline(config.INDICE_NEUTRO, color="#B8B5AC", lw=0.8)
    x = (serie.index - serie.index[0]).days.to_numpy()
    pts = np.column_stack([x, serie.to_numpy()]).reshape(-1, 1, 2)
    segs = np.concatenate([pts[:-1], pts[1:]], axis=1)
    def color_de(v):
        for desde, hasta, clave, _ in config.INDICE_TRAMOS:
            if desde <= v < hasta:
                return colores[clave]
        return colores["neutral"]
    ax.add_collection(LineCollection(segs, colors=[color_de(v) for v in serie.to_numpy()[1:]], linewidths=1.6))
    ax.set_xlim(0, x[-1] * 1.02 + 1)
    ax.set_ylim(config.INDICE_MIN, config.INDICE_MAX)
    ax.set_yticks([0, 25, 50, 75, 100])

    meses = pd.date_range(serie.index[0], serie.index[-1], freq="2MS")
    ax.set_xticks([(m - serie.index[0]).days for m in meses])
    nombres = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
    ax.set_xticklabels([f"{nombres[m.month - 1]}\n{m:%Y}" if m.month <= 2 else nombres[m.month - 1] for m in meses])
    ax.tick_params(colors="#606060", labelsize=7, length=0)
    for lado in ("top", "right", "left"):
        ax.spines[lado].set_visible(False)
    ax.spines["bottom"].set_color("#B8B5AC")
    ax.grid(axis="y", color="#D9D6CC", lw=0.5)
    ult = serie.iloc[-1]
    ax.scatter([x[-1]], [ult], s=14, color=INK, zorder=3)
    ax.annotate(f"{serie.index[-1].day} {nombres[serie.index[-1].month - 1]}\n{_signo(ult)}", (x[-1], ult),
                xytext=(-4, 10 if ult < 80 else -22), textcoords="offset points", ha="right", fontsize=7.5,
                fontweight="bold", color=INK)
    ax.text(0, config.INDICE_MAX - 3, "presión", fontsize=6.5, color="#C4505A", va="top")
    ax.text(0, config.INDICE_MIN + 3, "alivio", fontsize=6.5, color="#1F6B4E", va="bottom")
    fig.text(0.05, 0.085, "Fuente: elaboración propia con datos de BCRA, Ámbito, ArgentinaDatos, A3 Mercados y Secretaría de Finanzas.",
             fontsize=5.5, color="#606060")
    fig.add_artist(plt.Line2D([0.05, 0.95], [0.06, 0.06], color=INK, lw=1.6))
    fig.add_artist(plt.Line2D([0.05, 0.95], [0.045, 0.045], color=INK, lw=1.6))
    if LOGO_NEGRO.exists():
        logo = plt.imread(str(LOGO_NEGRO))
        lax = fig.add_axes([0.87, 0.005, 0.08, 0.035])
        lax.imshow(logo); lax.axis("off")
    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=BEIGE)
    plt.close(fig)
    return buf.getvalue()


def armar_mensaje(remitente: str, para: list[str], datos: Path | None = None) -> EmailMessage:
    d = json.loads((datos or config.OUTPUT_JSON).read_text(encoding="utf-8"))
    cl = d.get("claves") or {}
    items = cl.get("items") or []
    if not items:
        raise SystemExit("No hay claves de la semana en los datos: corré monitor.build.")
    semana = cl.get("semana_txt") or cl.get("fecha", "")
    i1, i0 = cl.get("indice"), cl.get("indice_previo")

    # La bajada la puede escribir la usuaria en reportes/claves/<viernes>.md.
    intro = cl.get("bajada") or "Seguimos semana a semana la presión sobre el peso y la demanda de cobertura en dólares en la Argentina."

    m = EmailMessage()
    m["Subject"] = f"Termómetro cambiario · La semana del {semana}"
    m["From"] = remitente
    m["To"] = remitente
    m["Bcc"] = ", ".join(para)

    # Las cifras: el índice y los tres subíndices al viernes, con su cambio
    # contra el viernes anterior y los colores del tablero. Debajo, las claves.
    colores = {"cambiaria": "#1F6B4E", "dolarizacion": "#E46E6B", "extranjerizacion": "#5E97AB"}
    cifras = []
    if i1 is not None:
        cifras.append((_signo(i1), "Termómetro cambiario", i1 - i0 if i0 is not None else None, INK))
    for k, b in (cl.get("bloques") or {}).items():
        if b.get("v1") is not None:
            v0 = b.get("v0")
            cifras.append((_signo(b["v1"]), b["label"], b["v1"] - v0 if v0 is not None else None, colores.get(k, INK)))
    claves = list(cl.get("noticias") or []) + items

    def _delta(dv):
        if dv is None:
            return "", MUTED
        if abs(dv) < 0.05:
            return "sin cambios", MUTED
        return f"{'↑' if dv > 0 else '↓'} {_n(abs(dv), 1)} pts", "#C4505A" if dv > 0 else "#2E8A66"

    plano = [f"DOLARÓMETRO · LA SEMANA DEL {semana.upper()}", "",
             intro, "", "Al cierre del viernes (de 0 a 100; 50 es neutral):"]
    for num, nombre, dv, _ in cifras:
        plano.append(f"- {nombre}: {num} ({_delta(dv)[0] or 's/d'} frente al viernes anterior)")
    plano.append("")
    for it in claves:
        plano += [f"• {it['titular']} {it['bajada']}", ""]
    if cl.get("texto"):
        plano += ["¿QUÉ PASÓ EN LA SEMANA?", "", _texto_plano(cl["texto"]), ""]
    plano += [f"Ver el Termómetro cambiario: {TABLERO}", "", "Fundar · Buenos Aires, Argentina"]
    m.set_content("\n".join(plano))

    icono_cid, graf_cid = make_msgid(domain="fund.ar"), make_msgid(domain="fund.ar")
    grafico = grafico_png(d)
    p = f"font-family:{FUENTE};margin:0"
    col = (100 // max(len(cifras), 1))
    cifras_html = "".join(
        f"<td valign='top' width='{col}%' style='padding:0 8px 0 0'>"
        f"<div style='height:4px;background:{color};margin-bottom:8px'></div>"
        f"<div style='{p};font-size:24px;font-weight:700;color:{color};line-height:1.1'>{html.escape(num)}</div>"
        f"<div style='{p};font-size:11px;font-weight:700;color:{INK};line-height:1.3;margin-top:6px'>{html.escape(nombre)}</div>"
        f"<div style='{p};font-size:11px;font-weight:700;color:{_delta(dv)[1]};line-height:1.3;margin-top:4px'>{_delta(dv)[0]}</div></td>"
        for num, nombre, dv, color in cifras)
    resto_html = (f"<p style='{p};font-size:10.5px;color:{MUTED};margin-top:10px'>Al cierre del viernes, de 0 a 100: 50 es neutral; "
                  f"arriba hay presión sobre el peso y abajo, alivio. El cambio es contra el viernes anterior.</p>"
                  + "".join(
        f"<p style='{p};font-size:12.5px;line-height:1.55;color:{INK2};margin-top:14px'><b style='color:{INK}'>{html.escape(it['titular'])}</b> {html.escape(it['bajada'])}</p>"
        for it in claves))
    texto_html = ""
    if cl.get("texto"):
        t = re.sub(r"<p>", f"<p style='{p};font-size:12px;line-height:1.55;color:{INK2};margin-bottom:10px'>", cl["texto"])
        t = re.sub(r"<h3>", f"<h3 style='{p};font-size:13px;color:{INK};margin:14px 0 6px'>", t)
        texto_html = (f"<tr><td style='padding:28px 0 0'><h2 style='{p};font-size:15px;font-weight:700;color:{INK};margin-bottom:12px'>"
                      f"¿Qué pasó en la semana?</h2>{t}</td></tr>")
    graf_html = ("" if grafico is None else
                 f"<tr><td align='center' style='padding:28px 0 0'><img src='cid:{graf_cid[1:-1]}' width='{ANCHO}' "
                 f"alt='Índice de Dolarización en el último año' style='display:block;width:100%;max-width:{ANCHO}px;border:0'></td></tr>")
    baja = f"mailto:{SUSCRIPCION}?subject=" + "Baja%20del%20Term%C3%B3metro%20cambiario"
    cuerpo = f"""<!doctype html><html lang="es"><body style="margin:0;padding:0;background:#FFFFFF">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFFFFF">
<tr><td align="center" style="padding:10px 12px 4px"><table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%">
  <tr><td align="right" style="font-family:{FUENTE};font-size:10px"><a href="{TABLERO}#claves" style="color:{INK}">Ver en el explorador</a></td></tr></table></td></tr>
<tr><td align="center" style="background:#000000;padding:14px 12px 10px">
  <img src="cid:{icono_cid[1:-1]}" alt="Fundar" width="40" style="display:block;border:0;margin:0 auto"></td></tr>
<tr><td align="center" style="padding:28px 12px 32px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%">
  <tr><td><h1 style="{p};font-size:19px;font-weight:700;color:{INK}">Termómetro cambiario</h1>
    <p style="{p};font-size:12px;font-weight:700;line-height:1.5;color:{INK};margin-top:14px">{html.escape(intro)}</p>
    <p style="{p};font-size:11.5px;line-height:1.55;color:{INK2};margin-top:10px">El Índice de Dolarización resume 13 indicadores del mercado de cambios, las reservas, la tasa en pesos, la devaluación esperada en futuros, los depósitos en dólares y la deuda en un termómetro de 0 a 100, con 50 como neutral. Se calcula todos los días con datos del BCRA, Ámbito, ArgentinaDatos, A3 Mercados y la Secretaría de Finanzas.</p></td></tr>
  <tr><td style="padding:34px 0 18px"><h2 style="{p};font-size:16px;font-weight:700;color:{INK}">¿Qué nos dice la última semana ({html.escape(semana)})?</h2></td></tr>
  <tr><td><table role="presentation" width="100%" cellpadding="0" cellspacing="0"><tr>{cifras_html}</tr></table>{resto_html}</td></tr>
  {texto_html}
  {graf_html}
  <tr><td align="center" style="padding:26px 0 0">
    <a href="{TABLERO}" style="display:inline-block;font-family:{FUENTE};font-size:11px;color:{INK};text-decoration:none;border:1.5px solid {INK};border-radius:99px;padding:9px 38px;background:#F4F3EE">Ver → Termómetro cambiario</a></td></tr>
</table></td></tr>
<tr><td align="center" style="background:#000000;padding:22px 12px 20px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%"><tr>
  <td valign="top" style="font-family:{FUENTE};font-size:11px;color:#FFFFFF;line-height:1.6"><b>Fundar</b><br><span style="font-size:10px">Buenos Aires, Argentina</span><br>
    <a href="https://fund.ar" style="color:#FFFFFF;font-size:10px">fund.ar</a></td>
  <td valign="bottom" align="right" style="font-family:{FUENTE};font-size:10px;line-height:1.8">
    <a href="mailto:{SUSCRIPCION}?subject=Preferencias%20del%20Term%C3%B3metro%20cambiario" style="color:#FFFFFF">Cambiar mis preferencias.</a><br>
    <a href="{baja}" style="color:#FFFFFF">Dejar de recibir el Termómetro cambiario.</a></td>
</tr></table></td></tr>
</table></body></html>"""
    m.add_alternative(cuerpo, subtype="html")
    rel = m.get_payload()[1]
    if ICONO.exists():
        rel.add_related(ICONO.read_bytes(), maintype="image", subtype="png", cid=icono_cid)
    if grafico is not None:
        rel.add_related(grafico, maintype="image", subtype="png", cid=graf_cid)
    return m


# ---------------------------------------------------------------------------
# "El Termómetro cambiario, explicado fácil": la misma pieza del botón del tablero,
# maquetada para mail (tablas e estilos en línea).
# ---------------------------------------------------------------------------
VOCES = [
    ("Presión cambiaria", "#1F6B4E", [
        ("El dólar oficial sube más que los precios", True, "el peso vale menos de verdad"),
        ("El dólar oficial se mueve más de lo habitual", True, "hay nervios en el mercado"),
        ("El Banco Central suma reservas", False, "tiene más respaldo para defender el peso"),
        ("Sube la tasa en pesos", True, "hay que pagar más para que la gente se quede en pesos"),
        ("Se agranda la brecha entre el MEP y el oficial", True, "el dólar libre se despega")]),
    ("Dolarización de portafolios", "#E46E6B", [
        ("Los futuros anticipan más devaluación", True, "el mercado espera un dólar más caro"),
        ("El Banco Central vende más dólar a futuro", True, "da cobertura a quienes la buscan"),
        ("Crecen los depósitos en dólares", False, "la gente confía y deja sus dólares en el banco"),
        ("Los ahorristas compran más dólares que de costumbre", True, "se pasan del peso al dólar"),
        ("El Tesoro coloca más dólar linked del que vence", True, "el mercado toma cobertura")]),
    ("Extranjerización de portafolios", "#5E97AB", [
        ("Se agranda la diferencia entre el CCL y el MEP", True, "cuesta más sacar la plata del país"),
        ("El CCL se mueve más de lo habitual", True, "hay apuro por salir"),
        ("Baja el riesgo país", False, "los inversores confían más en la Argentina")]),
]
TRAMO_COLOR = {"aprec_fuerte": "#1F6B4E", "aprec": "#6ECFA8", "neutral": "#B8B5AC", "deprec": "#ED8688", "deprec_fuerte": "#C4505A"}


def armar_facil(remitente: str, para: list[str], datos: Path | None = None) -> EmailMessage:
    d = json.loads((datos or config.OUTPUT_JSON).read_text(encoding="utf-8"))
    h = d.get("headline") or {}
    p = f"font-family:{FUENTE};margin:0"
    txt = f"{p};font-size:13px;line-height:1.6;color:{INK2}"
    m = EmailMessage()
    m["Subject"] = "El Termómetro cambiario, explicado fácil"
    m["From"] = remitente
    m["To"] = ", ".join(para)

    hoy = ""
    if h.get("indice") is not None:
        barra = "".join(f"<td width='{(min(hi, config.INDICE_MAX) - lo) / (config.INDICE_MAX - config.INDICE_MIN) * 100:.0f}%' style='background:{TRAMO_COLOR[k]};height:8px;font-size:0;line-height:0'>&nbsp;</td>"
                        for lo, hi, k, _ in config.INDICE_TRAMOS)
        fecha = h.get("date", "")
        hoy = (f"<tr><td style='padding:16px 0 4px'><table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='background:#F4F3EE;border-radius:8px'>"
               f"<tr><td style='padding:12px 14px'><p style='{p};font-size:12px;color:{MUTED}'>Al {html.escape(fecha[8:10] + '/' + fecha[5:7] + '/' + fecha[:4]) if fecha else 'último dato'} marca</p>"
               f"<p style='{p};font-size:28px;font-weight:700;color:{INK};line-height:1.2'>{_signo(h['indice'])} "
               f"<span style='font-size:13px;font-weight:400;color:{INK2}'>{html.escape(_tramo(h['indice']).lower())}</span></p>"
               f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='margin-top:8px'><tr>{barra}</tr></table>"
               f"<table role='presentation' width='100%' cellpadding='0' cellspacing='0' style='margin-top:4px'><tr>"
               f"<td style='{p};font-size:10px;color:{MUTED}'>0 · enfriamiento</td><td align='center' style='{p};font-size:10px;color:{MUTED}'>50 · normal</td>"
               f"<td align='right' style='{p};font-size:10px;color:{MUTED}'>100 · ebullición</td></tr></table></td></tr></table></td></tr>")

    def voz(t, sube, porque):
        ef = ("<span style='color:#C4505A;font-weight:700'>↑ sube</span>" if sube
              else "<span style='color:#2E8A66;font-weight:700'>↓ baja</span>")
        return (f"<tr><td valign='top' width='56' style='{p};font-size:11.5px;padding:8px 0;border-bottom:1px solid #E2DED4;white-space:nowrap'>{ef}</td>"
                f"<td valign='top' style='padding:8px 0;border-bottom:1px solid #E2DED4'><p style='{p};font-size:12.5px;line-height:1.35;color:{INK}'>{html.escape(t)}</p>"
                f"<p style='{p};font-size:11px;line-height:1.35;color:{MUTED};margin-top:2px'>{html.escape(porque)}</p></td></tr>")

    bloques = ""
    for nombre, color, items in VOCES:
        filas = "".join(voz(t, s_, q) for t, s_, q in items)
        bloques += (f"<tr><td style='padding:16px 0 2px'><p style='{p};font-size:11px;letter-spacing:1px;text-transform:uppercase;color:{INK2}'>"
                    f"<span style='display:inline-block;width:9px;height:9px;background:{color};border-radius:2px'></span>&nbsp; {html.escape(nombre)}</p></td></tr>"
                    f"<tr><td><table role='presentation' width='100%' cellpadding='0' cellspacing='0'>{filas}</table></td></tr>")

    icono_cid = make_msgid(domain="fund.ar")
    cuerpo = f"""<!doctype html><html lang="es"><body style="margin:0;padding:0;background:#FFFFFF">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFFFFF">
<tr><td align="center" style="background:#000000;padding:14px 12px 10px">
  <img src="cid:{icono_cid[1:-1]}" alt="Fundar" width="40" style="display:block;border:0;margin:0 auto"></td></tr>
<tr><td align="center" style="padding:28px 12px 32px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%">
  <tr><td><p style="{p};font-size:11px;letter-spacing:1px;text-transform:uppercase;color:{MUTED}">Termómetro cambiario · Fundar</p>
    <h1 style="{p};font-size:21px;font-weight:700;color:{INK};margin-top:6px">El Termómetro cambiario, explicado fácil</h1></td></tr>
  <tr><td style="padding:22px 0 0"><h2 style="{p};font-size:15px;font-weight:700;color:{INK}">Qué es</h2>
    <p style="{txt};margin-top:6px">Es un <b style="color:{INK}">termómetro de la presión sobre el peso</b>. Va de 0 a 100. Cerca de 50 todo está normal; arriba de 65 sube la tensión y, cerca de 100, el termómetro entra en ebullición: cada vez más gente quiere sacarse los pesos de encima; abajo de 35 hay enfriamiento y calma.</p></td></tr>
  {hoy}
  <tr><td style="padding:22px 0 0"><h2 style="{p};font-size:15px;font-weight:700;color:{INK}">Cómo funciona: un coro de 13 voces</h2>
    <p style="{txt};margin-top:6px">Mira 13 señales todos los días. Pensalas como un coro: cada señal es una voz que, según lo que pase, empuja el termómetro para arriba o para abajo (y si pasa lo contrario, empuja para el otro lado).</p>
    <p style="{txt};margin-top:10px">Para saber qué canta un coro no alcanza con escuchar una voz suelta: importa lo que canta la mayoría a la vez. Por eso las señales que se mueven junto con las demás pesan más, y las que van por su cuenta, o desafinan, pesan menos. Así, un dato raro de un día no cambia la canción. El nombre técnico de esta forma de ponderar es <b style="color:{INK}">componentes principales</b>.</p>
    <p style="{txt};margin-top:10px">Las voces están agrupadas en tres cuerdas, los subíndices:</p></td></tr>
  {bloques}
  <tr><td style="padding:10px 0 0"><p style="{txt}">No mira un día suelto: hace el <b style="color:{INK}">promedio del último mes</b>, para que un día raro no lo vuelva loco. Y cada señal se compara con lo que pasó en los <b style="color:{INK}">dos años anteriores</b>: si algo se mueve mucho más que de costumbre, pesa más.</p></td></tr>
  <tr><td align="center" style="padding:26px 0 0">
    <a href="{TABLERO}" style="display:inline-block;font-family:{FUENTE};font-size:11px;color:{INK};text-decoration:none;border:1.5px solid {INK};border-radius:99px;padding:9px 38px;background:#F4F3EE">Ver → Termómetro cambiario</a></td></tr>
</table></td></tr>
<tr><td align="center" style="background:#000000;padding:22px 12px 20px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%"><tr>
  <td valign="top" style="font-family:{FUENTE};font-size:11px;color:#FFFFFF;line-height:1.6"><b>Fundar</b><br><span style="font-size:10px">Buenos Aires, Argentina</span><br>
    <a href="https://fund.ar" style="color:#FFFFFF;font-size:10px">fund.ar</a></td>
</tr></table></td></tr>
</table></body></html>"""
    plano = ["EL DOLARÓMETRO, EXPLICADO FÁCIL", "",
             "Es un termómetro de la presión sobre el peso. Va de 0 a 100. Cerca de 50 todo está normal; arriba de 65 sube la tensión y, cerca de 100, el termómetro entra en ebullición: cada vez más gente quiere sacarse los pesos de encima; abajo de 35 hay enfriamiento y calma.", ""]
    if h.get("indice") is not None:
        plano += [f"Hoy marca {_signo(h['indice'])} ({_tramo(h['indice']).lower()}).", ""]
    plano += ["CÓMO FUNCIONA: UN CORO DE 13 VOCES", "", "Cada señal es una voz que empuja el termómetro para arriba o para abajo. Las que se mueven junto con las demás pesan más; las que van por su cuenta, menos (componentes principales).", ""]
    for nombre, _, items in VOCES:
        plano.append(nombre.upper())
        plano += [f"- {t}: {'sube' if s_ else 'baja'} ({q})" for t, s_, q in items]
        plano.append("")
    plano += [f"Ver el Termómetro cambiario: {TABLERO}", "", "Fundar · Buenos Aires, Argentina"]
    m.set_content("\n".join(plano))
    m.add_alternative(cuerpo, subtype="html")
    if ICONO.exists():
        m.get_payload()[1].add_related(ICONO.read_bytes(), maintype="image", subtype="png", cid=icono_cid)
    return m


def armar_invitacion(remitente: str, para: list[str], datos: Path | None = None) -> EmailMessage:
    """Mailing interno de Fundar: presenta el Termómetro cambiario y pide feedback."""
    d = json.loads((datos or config.OUTPUT_JSON).read_text(encoding="utf-8"))
    h = d.get("headline") or {}
    pesos = {k: b.get("weight") for k, b in (d.get("ipd", {}).get("blocks") or {}).items()}
    n = len(d.get("ipd", {}).get("components") or []) or 13
    p = f"font-family:{FUENTE};margin:0"
    txt = f"{p};font-size:13.5px;line-height:1.6;color:{INK2};margin-top:10px"
    h2 = f"{p};font-size:15px;font-weight:700;color:{INK};margin-top:26px"
    b = lambda t: f"<b style='color:{INK}'>{t}</b>"
    li = lambda t: f"<li style='{p};font-size:13.5px;line-height:1.55;color:{INK2};margin:4px 0'>{t}</li>"
    ul = lambda xs: f"<ul style='margin:8px 0 0;padding-left:20px'>{''.join(li(x) for x in xs)}</ul>"
    hoy = (f" Hoy marca {b(_signo(h['indice']))}: zona {html.escape(_tramo(h['indice']).lower())}." if h.get("indice") is not None else "")
    pc = lambda k: f"{round((pesos.get(k) or 0) * 100):.0f}%"
    m = EmailMessage()
    m["Subject"] = "[Borrador para el mailing] Les presentamos el Termómetro cambiario (y necesitamos que lo rompan)"
    m["From"] = remitente
    m["To"] = ", ".join(para)
    cuerpo_txt = f"""
<p style="{txt};margin-top:0">Hace unos meses nos hicimos una pregunta simple: ¿cómo sabemos si hay presión sobre el peso? La respuesta rápida es "miren el dólar". Pero en Argentina el precio del dólar cuenta sólo una parte de la historia. Puede estar quietito mientras el Banco Central vende reservas, sube la tasa o da cobertura para que nadie corra. Es como mirar el agua que sale de una represa para saber cuánta hay detrás.</p>
<p style="{txt}">Así nació el {b("Termómetro cambiario")}, un monitor que se actualiza todos los días y que queremos lanzar en breve. Antes de mostrarlo afuera, queremos que lo miren ustedes.</p>
<h2 style="{h2}">¿Qué es?</h2>
<p style="{txt}">Un termómetro de la presión sobre el peso. Junta {n} indicadores y los resume en un solo número, de 0 a 100. Cerca de 50 está todo normal; arriba de 65 sube la tensión y, cerca de 100, entra en ebullición: cada vez más gente quiere sacarse los pesos de encima; abajo de 35 hay enfriamiento y calma.{hoy}</p>
<h2 style="{h2}">¿Qué mira?</h2>
<p style="{txt}">Tres cosas, que son los tres subíndices:</p>
{ul([b("La presión cambiaria:") + " el dólar oficial, las reservas, la tasa y la brecha.",
     b("La dolarización de portafolios:") + " si los ahorristas compran dólares, si se mueven los depósitos, cuánta devaluación esperan los futuros y cuánta cobertura da el Estado: el Tesoro con el dólar linked y el Banco Central con futuros.",
     b("La extranjerización:") + " el contado con liqui y el riesgo país, o sea, cuántos quieren irse de los activos argentinos."])}
<h2 style="{h2}">¿Cómo se arma el número?</h2>
<p style="{txt}">Piensen en un coro de {n} voces. Cada indicador es una voz que empuja el termómetro para arriba o para abajo. Para saber qué canta un coro no alcanza con escuchar una voz suelta: importa lo que canta la mayoría a la vez. Cuando aparece presión sobre el peso, muchos indicadores se mueven juntos: caen las reservas, sube el contado con liqui, sube el riesgo país. Las voces que acompañan ese movimiento común pesan más; las que van por su cuenta, o desafinan, pesan menos. Así, un dato raro de un día no cambia la canción.</p>
<p style="{txt}">El nombre técnico de esta forma de ponderar es {b("componentes principales")}, y lo decide la estadística, no nosotros a ojo. Hoy los tres subíndices pesan parecido: presión cambiaria {pc("cambiaria")}, dolarización {pc("dolarizacion")} y extranjerización {pc("extranjerizacion")}. Tres reglas para que la estadística no se desboque:</p>
{ul(["ningún indicador puede empujar en contra de su sentido económico;", "ninguno pesa menos del 10% de su subíndice;", "los pesos se recalculan con cada actualización."])}
<p style="{txt}">Arriba de todo hay un botón, "Explicado fácil", que lo cuenta sin una sola fórmula. Al lado está el anexo metodológico, con la tabla de pesos y la bibliografía, para quienes quieran ver el motor.</p>
<h2 style="{h2}">¿Para qué sirve?</h2>
<p style="{txt}">Para ver la tormenta mientras se arma, y no cuando ya está encima. En los tres meses previos a las elecciones de octubre de 2019, 2023 y 2025, el termómetro estuvo casi siempre arriba de 65, en zona de tensión. Y 2027 es año de elecciones presidenciales. Hay mil datos sueltos y cada uno dice algo distinto; acá están todos juntos, todos los días, con reglas fijas y públicas.</p>
<h2 style="{h2}">¿Qué más tiene?</h2>
<p style="{txt}">Armamos "las claves": cuatro o cinco cosas que pasaron con el dólar, contadas en criollo, que mandamos por mail. Hay además gráficos para descargar, datos abiertos en un solo CSV y un seguimiento de las licitaciones del Tesoro y de la cobertura cambiaria.</p>
<h2 style="{h2}">¿Qué les pedimos?</h2>
<p style="{txt}">Que entren, lo toqueteen y nos digan:</p>
{ul(["qué no se entiende;", "qué le falta;", "qué les sobra;", "qué número les parece raro;", "si lo usarían, y para qué."])}
<p style="{txt}">Todo sirve, desde "este gráfico no lo entendí" hasta "esto está mal calculado". Respondan este mail o escríbanme directo.</p>
<h2 style="{h2}">¿Cómo sigue?</h2>
<p style="{txt}">Con lo que nos digan lo pulimos y salimos a mostrarlo afuera. Y si les gusta, se pueden suscribir a las claves desde el mismo sitio.</p>
<p style="{txt};margin-top:22px;color:{INK};font-weight:700">¡Abrazo, Emi!</p>"""
    icono_cid = make_msgid(domain="fund.ar")
    cuerpo = f"""<!doctype html><html lang="es"><body style="margin:0;padding:0;background:#FFFFFF">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFFFFF">
<tr><td align="center" style="background:#000000;padding:14px 12px 10px">
  <img src="cid:{icono_cid[1:-1]}" alt="Fundar" width="40" style="display:block;border:0;margin:0 auto"></td></tr>
<tr><td align="center" style="padding:28px 12px 32px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%">
  <tr><td><p style="{p};font-size:11px;letter-spacing:1px;text-transform:uppercase;color:{MUTED}">Fundar · Termómetro cambiario</p>
    <h1 style="{p};font-size:21px;font-weight:700;line-height:1.25;color:{INK};margin:6px 0 18px">Les presentamos el Termómetro cambiario (y necesitamos que lo rompan)</h1>
    {cuerpo_txt}</td></tr>
  <tr><td align="center" style="padding:28px 0 0">
    <a href="{TABLERO}" style="display:inline-block;font-family:{FUENTE};font-size:12px;color:{INK};text-decoration:none;border:1.5px solid {INK};border-radius:99px;padding:10px 40px;background:#F4F3EE">Entrar al Termómetro cambiario →</a></td></tr>
</table></td></tr>
<tr><td align="center" style="background:#000000;padding:22px 12px 20px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%"><tr>
  <td valign="top" style="font-family:{FUENTE};font-size:11px;color:#FFFFFF;line-height:1.6"><b>Fundar</b><br><span style="font-size:10px">Buenos Aires, Argentina</span><br>
    <a href="https://fund.ar" style="color:#FFFFFF;font-size:10px">fund.ar</a></td>
</tr></table></td></tr>
</table></body></html>"""
    plano = re.sub(r"<li[^>]*>", "- ", cuerpo_txt)
    plano = re.sub(r"</(p|h2|li|ul)>", "\n\n", plano)
    plano = html.unescape(re.sub(r"<[^>]+>", "", plano))
    plano = re.sub(r"\n{3,}", "\n\n", plano).strip() + f"\n\nEntrar al Termómetro cambiario: {TABLERO}\n"
    m.set_content(plano)
    m.add_alternative(cuerpo, subtype="html")
    if ICONO.exists():
        m.get_payload()[1].add_related(ICONO.read_bytes(), maintype="image", subtype="png", cid=icono_cid)
    return m


def armar_periodistas(remitente: str, para: list[str], datos: Path | None = None) -> EmailMessage:
    """Mailing de prensa: presenta el Termómetro cambiario a periodistas. Lo firma Fundar."""
    d = json.loads((datos or config.OUTPUT_JSON).read_text(encoding="utf-8"))
    h = d.get("headline") or {}
    n = len(d.get("ipd", {}).get("components") or []) or 13
    p = f"font-family:{FUENTE};margin:0"
    txt = f"{p};font-size:13.5px;line-height:1.6;color:{INK2};margin-top:10px"
    h2 = f"{p};font-size:15px;font-weight:700;color:{INK};margin-top:26px"
    b = lambda t: f"<b style='color:{INK}'>{t}</b>"
    li = lambda t: f"<li style='{p};font-size:13.5px;line-height:1.55;color:{INK2};margin:4px 0'>{t}</li>"
    ul = lambda xs: f"<ul style='margin:8px 0 0;padding-left:20px'>{''.join(li(x) for x in xs)}</ul>"
    MES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre"]
    f = h.get("date") or ""
    fecha = f"{int(f[8:10])} de {MES[int(f[5:7]) - 1]} de {f[:4]}" if f else ""
    hoy = (f" Al {fecha}, el índice se ubica en {b(_signo(h['indice']))}, dentro de la zona {html.escape(_tramo(h['indice']).lower())}."
           if h.get("indice") is not None else "")
    m = EmailMessage()
    # Alta con un clic: un mail ya armado, desde la casilla de quien lo recibe.
    alta = (f"mailto:{SUSCRIPCION}?subject={quote('Suscripción a las claves del Termómetro cambiario')}"
            f"&body={quote('Hola, quiero recibir las claves del Termómetro cambiario en este correo.' + chr(10) + chr(10) + 'Nombre:' + chr(10) + 'Medio:')}")
    m["Subject"] = "[Borrador para prensa] Fundar presenta el Termómetro cambiario, un índice diario de la presión sobre el peso"
    m["From"] = remitente
    m["To"] = ", ".join(para)
    cuerpo_txt = f"""
<p style="{txt};margin-top:0">En la Argentina, el precio del dólar cuenta sólo una parte de la historia. El tipo de cambio puede mantenerse estable mientras el Banco Central pierde reservas, sube la tasa de interés u ofrece cobertura cambiaria para contener la demanda. Mirar sólo el precio es como mirar el agua que sale de una represa para saber cuánta hay detrás.</p>
<p style="{txt}">Para medir esa presión que el precio no muestra, Fundar desarrolló el {b("Termómetro cambiario")}: un monitor de actualización diaria que resume en un solo indicador la presión sobre el peso y la demanda de cobertura en dólares.</p>
<h2 style="{h2}">Qué es</h2>
<p style="{txt}">El Termómetro cambiario mide la presión sobre el peso en una escala de 0 a 100. Un valor cercano a 50 indica una situación normal; por encima de 65 hay tensión, con presión hacia la depreciación del peso, y por debajo de 35, enfriamiento y calma.{hoy}</p>
<h2 style="{h2}">Qué mide</h2>
<p style="{txt}">El índice combina {n} indicadores, agrupados en tres dimensiones:</p>
{ul([b("Presión cambiaria:") + " la evolución del tipo de cambio oficial en relación con los precios, su volatilidad, las reservas del Banco Central, la tasa de interés en pesos y la brecha entre el dólar MEP y el oficial.",
     b("Dolarización de portafolios:") + " la devaluación esperada en el mercado de futuros, las ventas de futuros del Banco Central, los depósitos en dólares, las compras de dólares de las personas y el financiamiento neto del Tesoro en instrumentos atados al dólar.",
     b("Extranjerización de portafolios:") + " la diferencia entre el contado con liquidación y el MEP, la volatilidad del contado con liquidación y el riesgo país."])}
<h2 style="{h2}">Cómo se construye</h2>
<p style="{txt}">Cada indicador se compara con su comportamiento habitual de los dos años anteriores. Los pesos se determinan con una técnica estadística, el análisis de {b("componentes principales")}, que identifica el movimiento común entre los indicadores. Puede pensarse como un coro: lo que importa no es una voz aislada, sino lo que canta la mayoría a la vez. Los indicadores que acompañan ese movimiento común pesan más; los que se mueven por su cuenta, menos.</p>
<p style="{txt}">El valor diario es el promedio del último mes. De este modo, el índice refleja la presión de fondo y no las oscilaciones de una jornada.</p>
<h2 style="{h2}">Qué muestra la historia</h2>
<p style="{txt}">En los tres meses previos a las elecciones de octubre de 2019, 2023 y 2025, el índice se ubicó por encima de 65 entre el 81% y el 100% de los días. Con las elecciones presidenciales de 2027 en el horizonte, el Termómetro cambiario busca ofrecer una señal temprana y basada en reglas públicas sobre la evolución de la presión cambiaria.</p>
<h2 style="{h2}">Qué ofrece</h2>
{ul([b("Datos diarios:") + " el índice, sus tres subíndices y el aporte de cada indicador a su variación semanal.",
     b("Claves:") + " una síntesis de los principales movimientos del mercado cambiario, que se distribuye por correo electrónico. Para recibirla en este correo, basta con usar el botón al pie de este mensaje.",
     b("Gráficos descargables,") + " listos para su publicación.",
     b("Datos abiertos:") + " la serie completa desde 2003, en un único archivo.",
     b("Documentación:") + " una explicación accesible de su funcionamiento y un anexo metodológico con la bibliografía de referencia."])}
<p style="{txt}">Solicitamos citar la fuente como "Termómetro cambiario de Fundar". Los datos están sujetos a revisión, ya que las fuentes oficiales y de mercado corrigen sus series y el índice se recalcula con toda la historia en cada actualización. Por ese motivo, se recomienda interpretarlo por su tendencia y su zona antes que por variaciones menores.</p>
<h2 style="{h2}">Contacto</h2>
<p style="{txt}">Para consultas o entrevistas, pueden escribir a [mail de prensa de Fundar].</p>
<p style="{txt};margin-top:22px;color:{INK};font-weight:700">Fundar</p>"""
    icono_cid = make_msgid(domain="fund.ar")
    cuerpo = f"""<!doctype html><html lang="es"><body style="margin:0;padding:0;background:#FFFFFF">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:#FFFFFF">
<tr><td align="center" style="background:#000000;padding:14px 12px 10px">
  <img src="cid:{icono_cid[1:-1]}" alt="Fundar" width="40" style="display:block;border:0;margin:0 auto"></td></tr>
<tr><td align="center" style="padding:28px 12px 32px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%">
  <tr><td><p style="{p};font-size:11px;letter-spacing:1px;text-transform:uppercase;color:{MUTED}">Fundar · Prensa</p>
    <h1 style="{p};font-size:21px;font-weight:700;line-height:1.25;color:{INK};margin:6px 0 18px">Fundar presenta el Termómetro cambiario, un índice diario de la presión sobre el peso</h1>
    {cuerpo_txt}</td></tr>
  <tr><td align="center" style="padding:28px 0 0">
    <a href="{TABLERO}" style="display:inline-block;font-family:{FUENTE};font-size:12px;color:{INK};text-decoration:none;border:1.5px solid {INK};border-radius:99px;padding:10px 40px;background:#F4F3EE">Ver el Termómetro cambiario →</a></td></tr>
  <tr><td align="center" style="padding:12px 0 0">
    <a href="{alta}" style="display:inline-block;font-family:{FUENTE};font-size:12px;color:#FFFFFF;text-decoration:none;border:1.5px solid {INK};border-radius:99px;padding:10px 40px;background:{INK}">Recibir las claves en este correo</a></td></tr>
</table></td></tr>
<tr><td align="center" style="background:#000000;padding:22px 12px 20px">
<table role="presentation" width="{ANCHO}" cellpadding="0" cellspacing="0" style="max-width:{ANCHO}px;width:100%"><tr>
  <td valign="top" style="font-family:{FUENTE};font-size:11px;color:#FFFFFF;line-height:1.6"><b>Fundar</b><br><span style="font-size:10px">Buenos Aires, Argentina</span><br>
    <a href="https://fund.ar" style="color:#FFFFFF;font-size:10px">fund.ar</a></td>
</tr></table></td></tr>
</table></body></html>"""
    plano = re.sub(r"<li[^>]*>", "- ", cuerpo_txt)
    plano = re.sub(r"</(p|h2|li|ul)>", "\n\n", plano)
    plano = html.unescape(re.sub(r"<[^>]+>", "", plano))
    plano = (re.sub(r"\n{3,}", "\n\n", plano).strip() + f"\n\nVer el Termómetro cambiario: {TABLERO}\n"
             + f"Recibir las claves en este correo: escribí a {SUSCRIPCION}\n")
    m.set_content(plano)
    m.add_alternative(cuerpo, subtype="html")
    if ICONO.exists():
        m.get_payload()[1].add_related(ICONO.read_bytes(), maintype="image", subtype="png", cid=icono_cid)
    return m


def enviar(m: EmailMessage, usuario: str, clave: str, host: str = "smtp.gmail.com", puerto: int = 587) -> None:
    with smtplib.SMTP(host, puerto, timeout=60) as s:
        s.starttls(context=ssl.create_default_context())
        s.login(usuario, clave)
        s.send_message(m)


ENVIOS = config.ROOT / "data" / "envios.json"
MINIMO_LISTA = 5  # un envío a 5 o más direcciones cuenta como el envío de la semana


def ya_enviada(fecha: str) -> str | None:
    """Cuándo salió la semana que cierra `fecha` a la lista completa, si salió."""
    try:
        return json.loads(ENVIOS.read_text(encoding="utf-8")).get(fecha)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def registrar_envio(fecha: str) -> None:
    try:
        reg = json.loads(ENVIOS.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        reg = {}
    from datetime import datetime, timezone
    reg[fecha] = datetime.now(timezone.utc).isoformat(timespec="minutes")
    ENVIOS.write_text(json.dumps(reg, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--para", help="destinatarios separados por coma (por defecto, REPORTE_PARA)")
    ap.add_argument("--dry-run", action="store_true", help="no envía: guarda el mail en reportes/ultimo.eml")
    ap.add_argument("--semanal", action="store_true",
                    help="envío automático del lunes: no manda si esa semana ya salió a la lista completa")
    ap.add_argument("--contar", action="store_true", help="sólo informa cuántos destinatarios hay (sin mostrarlos)")
    ap.add_argument("--pieza", choices=["claves", "facil", "invitacion", "periodistas"], default="claves",
                    help="qué mandar: las claves de la semana (por defecto) o el 'explicado fácil'")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    usuario = os.environ.get("SMTP_USER", "")
    para = [x.strip() for x in (a.para or os.environ.get("REPORTE_PARA", "")).split(",") if x.strip()]
    if a.contar:
        print(f"Destinatarios configurados: {len(para)}")
        return
    if not para:
        raise SystemExit("Faltan destinatarios (--para o REPORTE_PARA).")
    fecha = (json.loads(config.OUTPUT_JSON.read_text(encoding="utf-8")).get("claves") or {}).get("fecha", "")
    if a.semanal and len(para) < MINIMO_LISTA:
        raise SystemExit(f"REPORTE_PARA tiene {len(para)} destinatarios y la lista semanal tiene que tener "
                         f"al menos {MINIMO_LISTA}: no se manda. Revisá el secreto en GitHub.")
    if a.semanal and fecha and ya_enviada(fecha):
        log.info("La semana que cierra el %s ya salió (%s): no se manda de nuevo.", fecha, ya_enviada(fecha))
        return
    if a.pieza in ("facil", "invitacion", "periodistas"):
        a.semanal = False
        m = {"facil": armar_facil, "invitacion": armar_invitacion, "periodistas": armar_periodistas}[a.pieza](usuario or "monitor@localhost", para)
    else:
        m = armar_mensaje(usuario or "monitor@localhost", para)
    if a.dry_run:
        destino = config.ROOT / "reportes" / "ultimo.eml"
        destino.write_bytes(bytes(m))
        log.info("Mail armado (sin enviar): %s", destino)
        return
    clave = os.environ.get("SMTP_PASSWORD", "")
    if not usuario or not clave:
        raise SystemExit("Faltan SMTP_USER o SMTP_PASSWORD.")
    enviar(m, usuario, clave, os.environ.get("SMTP_HOST", "smtp.gmail.com"), int(os.environ.get("SMTP_PORT", "587")))
    if a.pieza in ("facil", "invitacion", "periodistas"):
        log.info("%s enviado a %d destinatarios.", {"facil": "Explicado fácil", "invitacion": "Mailing de presentación", "periodistas": "Mailing de prensa"}[a.pieza], len(para))
        return
    log.info("Termómetro cambiario de la semana enviado a %d destinatarios.", len(para))
    if fecha and len(para) >= MINIMO_LISTA:
        registrar_envio(fecha)


if __name__ == "__main__":
    main()
