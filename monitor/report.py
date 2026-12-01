"""Reporte semanal en PDF del Termómetro cambiario.

Se genera los lunes con los datos de la semana hábil anterior (lunes a
viernes) a partir de lo que ya calculó `monitor.build`:

    python -m monitor.report                 # semana anterior a hoy
    python -m monitor.report --fecha 2026-10-12

Escribe reportes/reporte-semanal-AAAA-MM-DD.pdf (fecha del viernes de la
semana informada) y reportes/ultimo.pdf.
"""

from __future__ import annotations

import argparse
import base64
import html
import io
import json
import re
import logging
import shutil
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from matplotlib.collections import LineCollection  # noqa: E402

from . import config, indicators  # noqa: E402

log = logging.getLogger("monitor.report")

REPORTS_DIR = config.ROOT / "reportes"
# Racconto de la semana, escrito a mano: reportes/textos/AAAA-MM-DD.md, con la
# fecha del viernes de la semana informada.
TEXTOS_DIR = REPORTS_DIR / "textos"
PANEL_CSV = config.DATA_DIR / "panel_diario.csv"
DASHBOARD_URL = "https://elibman36.github.io/dolarizacion/"

# Paleta Fundar (la misma del tablero, modo claro): tinta casi negra, fondo
# crema, series en verde oscuro, rosa y celeste. Suba = rojo, baja = verde.
INK, INK2, MUTED, GRID, AXIS = "#161615", "#606060", "#8C8B86", "#D9D6CC", "#B8B5AC"
S1, S2, S3 = "#1F6B4E", "#ED8688", "#87B2C1"
SUBE, BAJA = "#C4505A", "#2E8A66"
TRAMO_COLOR = {
    "aprec_fuerte": "#1F6B4E", "aprec": "#6ECFA8", "neutral": "#B8B5AC",
    "deprec": "#ED8688", "deprec_fuerte": "#C4505A",
}
LOGO_FUNDAR = base64.b64encode((Path(__file__).parent / "assets" / "logo_fundar_blanco.png").read_bytes()).decode()


def _fuente_disponible() -> list[str]:
    """Helvetica Neue si está instalada (la tipografía de Fundar); si no, la
    sans más parecida que haya, para que matplotlib no se queje."""
    from matplotlib import font_manager
    hay = {f.name for f in font_manager.fontManager.ttflist}
    return [f for f in ("Helvetica Neue", "Helvetica", "Arial", "Liberation Sans", "Inter", "DejaVu Sans") if f in hay] or ["DejaVu Sans"]
MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]

plt.rcParams.update({
    "font.family": _fuente_disponible(),
    "font.size": 8.5,
    "axes.edgecolor": AXIS, "axes.labelcolor": INK2, "axes.linewidth": 0.8,
    "axes.spines.top": False, "axes.spines.right": False, "axes.spines.left": False,
    "xtick.color": MUTED, "ytick.color": MUTED, "xtick.major.size": 0, "ytick.major.size": 0,
    "axes.grid": True, "axes.grid.axis": "y", "grid.color": GRID, "grid.linewidth": 0.7,
    "svg.fonttype": "none", "figure.dpi": 150,
})


# ---------------------------------------------------------------------------
# Datos
# ---------------------------------------------------------------------------

@dataclass
class Semana:
    lunes: pd.Timestamp
    viernes: pd.Timestamp

    @property
    def etiqueta(self) -> str:
        a, b = self.lunes, self.viernes
        if a.month == b.month:
            return f"{a.day} al {b.day} de {MESES[b.month - 1]}. {b.year}"
        return f"{a.day} de {MESES[a.month - 1]}. al {b.day} de {MESES[b.month - 1]}. {b.year}"


def semana_anterior(ref: date) -> Semana:
    lunes_actual = pd.Timestamp(ref) - pd.Timedelta(days=ref.weekday())
    lunes = lunes_actual - pd.Timedelta(days=7)
    return Semana(lunes, lunes + pd.Timedelta(days=4))


def _hasta(s: pd.Series, fecha: pd.Timestamp):
    s = s.dropna()
    s = s[s.index <= fecha]
    return (s.index[-1], float(s.iloc[-1])) if not s.empty else (None, np.nan)


def fmt(v, dec=1, signo=False, sufijo=""):
    if v is None or not np.isfinite(v):
        return "–"
    if round(v, dec) == 0:
        v = 0.0  # sin "-0"
    txt = f"{v:,.{dec}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    if signo and v > 0:
        txt = "+" + txt
    return txt + sufijo


def fecha_larga(d: pd.Timestamp) -> str:
    return f"{d.day} de {MESES[d.month - 1]}. {d.year}"


# ---------------------------------------------------------------------------
# Gráficos (SVG embebidos)
# ---------------------------------------------------------------------------

def _svg(fig) -> str:
    buf = io.StringIO()
    fig.savefig(buf, format="svg", bbox_inches="tight", transparent=True)
    plt.close(fig)
    svg = buf.getvalue()
    return svg[svg.index("<svg"):]


def _png(fig) -> str:
    buf = io.BytesIO()
    fig.savefig(buf, format="png", bbox_inches="tight", dpi=200, facecolor="white")
    plt.close(fig)
    return '<img alt="" src="data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode() + '">'


def _tramo_de(v: float) -> str:
    for lo, hi, key, _ in config.INDICE_TRAMOS:
        if lo <= v < hi:
            return key
    return "neutral"


def _bandas(ax):
    for lo, hi, key, _ in config.INDICE_TRAMOS:
        if key != "neutral":
            ax.axhspan(lo, min(hi, config.INDICE_MAX), color=TRAMO_COLOR[key], alpha=0.08, lw=0, zorder=0)
    ax.axhline(config.INDICE_NEUTRO, color=AXIS, lw=0.8, zorder=1)
    ax.set_ylim(config.INDICE_MIN, config.INDICE_MAX)
    ax.set_yticks(list(range(34, 41)))


def _linea_tramos(ax, s: pd.Series, lw=1.8):
    s = s.dropna()
    x = mdates.date2num(s.index.to_pydatetime())
    pts = np.column_stack([x, s.values])
    segs = np.stack([pts[:-1], pts[1:]], axis=1)
    colores = [TRAMO_COLOR[_tramo_de((a + b) / 2)] for a, b in zip(s.values[:-1], s.values[1:])]
    ax.add_collection(LineCollection(segs, colors=colores, linewidths=lw, capstyle="round", zorder=3))
    ax.set_xlim(x[0], x[-1])


def chart_indice_anual(indice: pd.Series, semana: Semana) -> str:
    s = indice[semana.viernes - pd.DateOffset(months=18): semana.viernes]
    fig, ax = plt.subplots(figsize=(7.2, 3.15))
    _bandas(ax)
    ax.axvspan(semana.lunes, semana.viernes + pd.Timedelta(days=1), color=INK, alpha=0.08, lw=0, zorder=2)
    _linea_tramos(ax, s)
    ax.xaxis.set_major_locator(mdates.MonthLocator(bymonth=[1, 4, 7, 10]))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%y"))
    return _svg(fig)


def chart_subindices(indice: pd.Series, subs: list[tuple[str, pd.Series, str]], semana: Semana) -> str:
    """Índice y subíndices (cada uno en su termómetro, en grados), últimos 18 meses."""
    desde = semana.viernes - pd.DateOffset(months=18)
    fig, ax = plt.subplots(figsize=(7.2, 3.35))
    _bandas(ax)
    for nombre, s, color in subs:
        s = s[(s.index >= desde) & (s.index <= semana.viernes)].dropna()
        ax.plot(s.index, s.values, color=color, lw=1.3, label=nombre)
    ax.axhline(config.INDICE_NEUTRO, color=AXIS, lw=0.8)
    ax.axvspan(semana.lunes, semana.viernes, color=GRID, alpha=0.6, lw=0)
    ax.set_ylim(config.INDICE_MIN, config.INDICE_MAX); ax.set_yticks(list(range(34, 41)))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%m/%y"))
    ax.legend(loc="lower left", bbox_to_anchor=(0, 1.0), ncol=3, fontsize=7.5, frameon=False, handlelength=1.6, borderaxespad=0.3)
    return _svg(fig)


def _celda_delta(d: float, marca: str = "") -> str:
    if d is None or not np.isfinite(d):
        return "<td class='num muted'>–</td>"
    if abs(d) < 0.005:
        return "<td class='num muted'>0</td>"
    color = SUBE if d > 0 else BAJA
    return f"<td class='num' style='color:{color}'>{'▲' if d > 0 else '▼'} {fmt(d, 2, signo=True)}{marca}</td>"


def _barra(v: float, escala: float) -> str:
    if v is None or not np.isfinite(v) or escala <= 0:
        return "<td></td>"
    w = min(50, abs(v) / escala * 50)
    lado = f"left:50%;width:{w:.1f}%" if v >= 0 else f"right:50%;width:{w:.1f}%"
    color = SUBE if v >= 0 else BAJA
    return f"<td class='bar'><div><i style='{lado};background:{color}'></i></div></td>"


def _var_comp(perfil: dict, comp: str) -> str:
    """Columna de la variable que mide cada componente."""
    return perfil.get("alias", {}).get(comp, comp)


def _unidad_corta(v: dict) -> str:
    """Unidad del nivel (la de la variación la pone _txt_var)."""
    return v["unidad"].split(",")[0].strip()


def _celda_aporte(v: float, negrita: bool = False) -> str:
    if v is None or not np.isfinite(v):
        return "<td class='num muted'>–</td>"
    if abs(v) < 0.005:
        return "<td class='num muted'>0</td>"
    color = SUBE if v > 0 else BAJA
    b = "font-weight:700;" if negrita else ""
    return f"<td class='num' style='color:{color};{b}'>{'▲' if v > 0 else '▼'} {fmt(v, 2, signo=True)}</td>"


def _txt_variacion(v: dict | None) -> str:
    """Variación de la variable en la semana, en su unidad: millones de USD,
    pp, pb, % (precios) o % mensualizado (tipo de cambio real). Una serie
    mensual cuyo promedio no se movió dice que no hubo dato nuevo."""
    if not v:
        return ""
    a, d = v["a"], v["d"]
    if "mes" in v["unidad"] and a is not None and abs(a) < 0.5:
        return "<span class='muted'>sin dato nuevo</span>"
    if a is None or not np.isfinite(a):
        return "–"
    if v["tipo"] == "abs":
        return f"{fmt(a, 0, signo=True)} {_unidad_corta(v).replace(' por mes', '')}"
    return _txt_var(d if v["tipo"] in ("pct", "pct_mens") else a, v["tipo"], v["dec"])


def _txt_dato(v: dict | None, previo: bool = False) -> str:
    """Valor de la variable al cierre de la semana (o de la anterior)."""
    if not v:
        return ""
    x = v["v_prev"] if previo else v["v"]
    if x is None or not np.isfinite(x):
        return "–"
    u = _unidad_corta(v).replace(" por mes", "")
    if u.startswith("$"):  # tipo de cambio: el número solo
        return fmt(x, v["dec"])
    if u in ("%", "% anual", "% n.a.", "% TNA"):
        return f"{fmt(x, 1)}{'%' if u == '%' else ' ' + u}"
    return f"{fmt(x, v['dec'] if u.startswith('$') else 0)} {u}"


# Variables que el índice mira por su variación en dinero: en la tabla, sus
# columnas de dato son su variación semanal promedio de los últimos 20 días
# hábiles (lo que mira el índice), al cierre de cada semana.
VARIACION_DE_VARIACION = ("reservas", "depositos_usd")


def tabla_aportes(blocks_cfg: dict, meta: dict, dpts: dict, sub1: dict, sub0: dict, i1: float, i0: float,
                  datos: dict, perfil: dict) -> str:
    """Una fila por subíndice y componente: dato de la semana anterior, dato
    de esta semana, variación y aporte a la suba o a la baja del índice frente
    a la semana anterior (la columna suma el cambio del índice). Al final, el
    índice."""
    def suma(cols):
        vals = [dpts[c] for c in cols if c in dpts and np.isfinite(dpts[c])]
        return sum(vals) if vals else np.nan
    filas = []
    for bkey, b in blocks_cfg.items():
        cols = [c for c in b["components"] if c in dpts]
        if not cols:
            continue
        s1, s0 = sub1.get(bkey, np.nan), sub0.get(bkey, np.nan)
        filas.append(f"<tr class='sub'><td>{html.escape(b['label'])}</td><td class='num muted'>{fmt(s0, 1)} °C</td>"
                     f"<td class='num'>{fmt(s1, 1)} °C</td><td class='num'>{fmt(s1 - s0, 1, signo=True)} °C</td>"
                     f"{_celda_aporte(suma(cols), True)}</tr>")
        for c in sorted(cols, key=lambda c: -(meta.get(c, {}).get("weight") or 0)):
            vk = _var_comp(perfil, c)
            v = datos.get(vk)
            # El tipo de cambio se muestra nominal (dato y variación de la
            # semana); su aporte sí se mide contra la inflación.
            nivel = datos.get("tc_oficial_ref") if vk == "tcr" else v
            var = _txt_variacion(nivel)
            dato0, dato1 = _txt_dato(nivel, previo=True), _txt_dato(nivel)
            if vk in VARIACION_DE_VARIACION and v and "prom20" in v:
                # Lo que mira el índice de estas variables es su variación
                # semanal, promediada en 20 días hábiles: la de la semana
                # anterior, la de esta y cuánto cambió.
                u, dec = {"pp": (" pp", 2), "pb": (" pb", 0)}.get(v["tipo"], (" " + _unidad_corta(v), 0))
                dato0 = fmt(v["prom20_prev"], dec, signo=True) + u
                dato1 = fmt(v["prom20"], dec, signo=True) + u
                var = fmt(v["prom20"] - v["prom20_prev"], dec, signo=True) + u
            filas.append(f"<tr><td class='comp'>{html.escape(b['components'][c]['label'])}</td>"
                         f"<td class='num muted'>{dato0}</td><td class='num'>{dato1}</td>"
                         f"<td class='num'>{var}</td>{_celda_aporte(dpts[c])}</tr>")
    filas.append(f"<tr class='tot'><td>Índice</td><td class='num muted'>{fmt(i0, 1)} °C</td>"
                 f"<td class='num'>{fmt(i1, 1)} °C</td><td class='num'>{fmt(i1 - i0, 1, signo=True)} °C</td>"
                 f"{_celda_aporte(i1 - i0, True)}</tr>")
    cab = ("<thead><tr><th>Subíndice y componente</th>"
           "<th class='num'>Dato semana anterior</th><th class='num'>Dato esta semana</th><th class='num'>Variación</th>"
           "<th class='num'>Aporte a la variación del índice (pts)</th></tr></thead>")
    return f"<table class='vars aportes'>{cab}<tbody>{''.join(filas)}</tbody></table>"


def chart_mini(series: list[tuple], titulo: str, unidad: str, semana: Semana) -> str:
    """Gráfico chico de los últimos seis meses. Una serie con un cuarto
    elemento "der" va en un eje propio a la derecha (p. ej. reservas netas,
    de otra magnitud que las brutas)."""
    fig, ax = plt.subplots(figsize=(3.5, 0.95))
    desde = semana.viernes - pd.DateOffset(months=6)
    der = None
    for nombre, s, color, *eje in series:
        if s is None:
            continue
        s = s[desde: semana.viernes].dropna()
        if s.empty:
            continue
        destino = ax
        if eje == ["der"]:
            if der is None:
                der = ax.twinx()
                # Eje derecho en el color de las netas, para que se lea con cuál va.
                der.tick_params(labelsize=6.5, colors=color, width=0.8, length=2)
                der.spines["right"].set_color(color)
                der.spines["right"].set_linewidth(0.8)
                der.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: fmt(v, 0)))
                der.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(3))
                ax.yaxis.set_major_locator(matplotlib.ticker.MaxNLocator(3))
                for lado in ("top", "left", "bottom"):
                    der.spines[lado].set_visible(False)
            destino = der
        destino.plot(s.index, s.values, color=color, lw=1.4, label=nombre, zorder=3)
    ax.axvspan(semana.lunes, semana.viernes + pd.Timedelta(days=1), color=INK, alpha=0.07, lw=0)
    ax.set_title(titulo, loc="left", fontsize=8, color=INK, fontweight="bold", pad=10)
    ax.text(0, 1.02, unidad, transform=ax.transAxes, fontsize=6.5, color=MUTED)
    # Un rótulo por mes, desde el primer mes del período (abr, may, jun...).
    ax.set_xlim(desde.replace(day=1), semana.viernes + pd.Timedelta(days=3))
    ax.xaxis.set_major_locator(mdates.MonthLocator())
    ax.xaxis.set_major_formatter(plt.FuncFormatter(lambda x, _: MESES[mdates.num2date(x).month - 1]))
    ax.tick_params(labelsize=6)
    if len(series) > 1:
        h, l = ax.get_legend_handles_labels()
        if der is not None:
            h2, l2 = der.get_legend_handles_labels()
            h, l = h + h2, l + l2
        ax.legend(h, l, fontsize=5.8, frameon=False, loc="upper left", ncol=len(series), handlelength=1.0,
                  columnspacing=0.7, handletextpad=0.3, bbox_to_anchor=(-0.02, -0.2), borderaxespad=0)
    return _svg(fig)


def chart_compras_ph(compras: list[dict]) -> str:
    df = pd.DataFrame(compras)
    if df.empty or "netas_usd_millones" not in df:
        return ""
    df = df.tail(36)
    fig, ax = plt.subplots(figsize=(7.2, 1.45))
    ax.bar(range(len(df)), df["netas_usd_millones"], color=S1, width=0.7, zorder=3, label="Compras netas")
    if "netas_prom_12m" in df:
        ax.plot(range(len(df)), df["netas_prom_12m"], color=S2, lw=1.8, zorder=4, label="Promedio móvil 12 meses")
        ax.legend(fontsize=6.5, frameon=False, loc="upper left", ncol=2, handlelength=1.2)
    ax.set_xticks(range(0, len(df), 2), [f"{MESES[int(f[5:7]) - 1]}\n{f[2:4]}" for f in df["fecha"]][::2], fontsize=6.5)
    ax.axhline(0, color=AXIS, lw=0.8)
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: fmt(v, 0)))
    return _svg(fig)


# ---------------------------------------------------------------------------
# Contenido
# ---------------------------------------------------------------------------

VARIABLES = [
    # (columna, etiqueta, unidad, decimales, tipo de variación: "pct" | "pp" | "pb" | "abs")
    ("tc_oficial_ref", "Tipo de cambio oficial (A3500)", "$ por USD", 2, "pct"),
    # Tipo de cambio real: el oficial deflactado por el CER; su variación,
    # mensualizada.
    ("tcr", "Tipo de cambio real (oficial / CER)", "índice", 2, "pct_mens"),
    ("usd_mep", "Dólar MEP", "$ por USD", 1, "pct"),
    ("usd_ccl", "Dólar CCL", "$ por USD", 1, "pct"),
    ("brecha_mep", "Brecha MEP / oficial", "%", 1, "pp"),
    ("canje", "Canje (CCL / MEP)", "%", 1, "pp"),
    ("vol_oficial", "Volatilidad del oficial (20 días)", "% anual", 1, "pp"),
    ("riesgo_pais", "Riesgo país", "pb", 0, "pb"),
    ("reservas", "Reservas internacionales brutas", "M USD", 0, "abs"),
    ("tasa", "Tasa BADLAR privados", "% n.a.", 2, "pp"),
    ("deval_implicita", "Devaluación implícita en futuros (90 días)", "% TNA", 1, "pp"),
    ("futuros_oi_musd", "Posición abierta en futuros de dólar (promedio de 21 días)", "M USD", 0, "abs"),
    ("posicion_bcra", "Futuros vendidos por el BCRA (neto)", "M USD, último fin de mes publicado", 0, "abs"),
    ("depositos_usd", "Depósitos en USD del sector privado", "M USD", 0, "abs"),
    ("compras_ph", "Compras netas de USD de personas humanas (FAE)", "M USD por mes, último mes publicado", 0, "abs"),
    ("licit_dl", "Financiamiento neto en dólar linked (30 días)", "M USD", 0, "abs"),
    ("vol_ccl", "Volatilidad del CCL (20 días)", "% anual", 1, "pp"),
]


def _variacion(v1, v0, tipo, dias: float = 7):
    if not (np.isfinite(v1) and np.isfinite(v0)):
        return np.nan
    if tipo == "pct_mens":  # variación de `dias` corridos llevada a 30 días
        return ((v1 / v0) ** (30 / dias) - 1) * 100
    return (v1 / v0 - 1) * 100 if tipo == "pct" else v1 - v0


def _txt_var(d, tipo, dec):
    suf = {"pct": "%", "pct_mens": "% mensual", "pp": " pp", "pb": " pb", "abs": ""}[tipo]
    return fmt(d, 1 if tipo in ("pct", "pct_mens", "pp") else dec, signo=True, sufijo=suf)


def tabla_variables(p: pd.DataFrame, semana: Semana, variables: list | None = None) -> tuple[str, dict]:
    filas, datos = [], {}
    cierre_prev = semana.viernes - pd.Timedelta(days=7)
    hace4 = semana.viernes - pd.Timedelta(days=28)
    for col, label, unidad, dec, tipo in (variables or VARIABLES):
        if col not in p:
            continue
        f1, v1 = _hasta(p[col], semana.viernes)
        _, v0 = _hasta(p[col], cierre_prev)
        _, v4 = _hasta(p[col], hace4)
        d1, d4 = _variacion(v1, v0, tipo), _variacion(v1, v4, tipo, 28)
        a1, a4 = _variacion(v1, v0, "abs"), _variacion(v1, v4, "abs")
        # "nueva": hubo dato en la semana (una serie que la fuente dejó de
        # actualizar no se comenta en el resumen).
        datos[col] = {"v": v1, "d": d1, "d4": d4, "a": a1, "a4": a4, "fecha": f1, "nueva": f1 is not None and f1 >= semana.lunes,
                      "v_prev": v0,
                      "label": label, "unidad": unidad, "dec": dec, "tipo": tipo}
        nota = "" if f1 is None or f1 >= semana.lunes else f' <span class="muted">(al {f1.day}/{f1.month})</span>'
        filas.append(
            f"<tr><td>{label} <span class='unit'>{unidad}</span>{nota}</td>"
            f"<td class='num'>{fmt(v1, dec)}</td><td class='num'>{_txt_var(d1, tipo, dec)}</td>"
            f"<td class='num'>{_txt_var(d4, tipo, dec)}</td></tr>")
    tabla = ("<table class='vars'><thead><tr><th>Variable</th><th class='num'>Cierre</th>"
             "<th class='num'>Var. semanal</th><th class='num'>Var. 4 semanas</th></tr></thead><tbody>"
             + "".join(filas) + "</tbody></table>")
    return tabla, datos


def _minus(txt: str) -> str:
    """Primera letra en minúscula, sin tocar siglas (USD, CCL...)."""
    return txt[:1].lower() + txt[1:]


FRASES = {c: spec["frases"] for b in config.IPD_BLOCKS.values() for c, spec in b["components"].items()}


def _frase(comp: str, pts: float, frases: dict | None = None) -> str:
    sube, baja = (frases or FRASES).get(comp, (comp, comp))
    return f"{sube if pts > 0 else baja} ({fmt(pts, 0, signo=True)} pts)"


def _pts(x: float) -> str:
    """Puntos redondeados con signo; un cambio que redondea a cero se escribe 0."""
    return "0" if round(x) == 0 else fmt(x, 0, signo=True)


def _pts1(x: float) -> str:
    return "0" if abs(x) < 0.005 else fmt(x, 2, signo=True)


def _md_inline(t: str) -> str:
    t = html.escape(t, quote=False)
    t = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", t)
    t = re.sub(r"(?<![*\w])\*(?!\s)(.+?)(?<!\s)\*(?![*\w])", r"<i>\1</i>", t)
    return t


def racconto(viernes: pd.Timestamp, dir_: Path | None = None) -> str:
    """El texto de la semana (Markdown simple: párrafos, **negrita**, *cursiva*
    y listas con «- »), en HTML. Vacío si no hay archivo para ese viernes. Los
    comentarios <!-- ... --> no se publican."""
    f = (dir_ or TEXTOS_DIR) / f"{viernes:%Y-%m-%d}.md"
    if not f.exists():
        return ""
    txt = re.sub(r"<!--.*?-->", "", f.read_text(encoding="utf-8"), flags=re.S).strip()
    bloques = []
    for b in re.split(r"\n\s*\n", txt):
        lineas = [l.strip() for l in b.strip().splitlines() if l.strip()]
        if lineas and lineas[0].startswith("#"):
            bloques.append(f"<h3>{_md_inline(lineas[0].lstrip('#').strip())}</h3>")
            lineas = lineas[1:]
        if not lineas:
            continue
        if all(l.startswith(("- ", "* ")) for l in lineas):
            bloques.append("<ul>" + "".join(f"<li>{_md_inline(l[2:])}</li>" for l in lineas) + "</ul>")
        else:
            bloques.append(f"<p>{_md_inline(' '.join(lineas))}</p>")
    return "".join(bloques)


def _movimiento(label: str, pts: float) -> str:
    """"canje (+0,8 pts)": cuántos puntos movió la variable al índice."""
    return f"{_corto(label)} ({_pts1(pts)} pts)"


def _corto(label: str) -> str:
    return _minus(label.split(" (")[0])


def resumen(indice, semana, dpts: dict, perfil: dict | None = None) -> list[str]:
    """Resumen en palabras: dónde quedó el índice respecto del neutral, cuánto cambió
    frente al viernes anterior, sus principales aportes a la suba y a la baja
    y el aporte de cada subíndice (los aportes suman el cambio del índice)."""
    perfil = perfil or PERFIL_AR
    blocks_cfg = perfil["blocks"]
    _, i1 = _hasta(indice, semana.viernes)
    _, i0 = _hasta(indice, semana.viernes - pd.Timedelta(days=7))
    tramo = indicators.status_for(i1)[1].lower()
    labels = {c: spec["label"] for b in blocks_cfg.values() for c, spec in b["components"].items()}
    puntos = []
    if not np.isfinite(i1):
        return puntos
    dist = i1 - config.INDICE_NEUTRO
    if abs(dist) < 0.03:
        donde = "en el punto neutral"
    else:
        donde = f"{'por encima' if dist > 0 else 'por debajo'} del neutral ({fmt(config.INDICE_NEUTRO, 2)} °C)"
    puntos.append(f"El termómetro cerró la semana en <b>{fmt(i1, 1)} °C</b> ({tramo}): {donde}.")
    if not np.isfinite(i0):
        return puntos
    d = i1 - i0
    cambio = "sin cambios" if abs(d) < 0.05 else f"{'subió' if d > 0 else 'bajó'} {fmt(abs(d), 1)} puntos"
    puntos.append(f"<b>Frente al viernes anterior</b> ({fmt(i0, 1)}), {cambio}.")
    pc = {k: v for k, v in dpts.items() if np.isfinite(v)}
    for signo, titulo in ((1, "Principales aportes a la suba"), (-1, "Principales aportes a la baja")):
        comps = sorted((k for k in pc if signo * pc[k] >= 0.1), key=lambda k: -abs(pc[k]))[:5]
        if comps:
            puntos.append(f"<b>{titulo}</b>: " + "; ".join(_movimiento(labels[k], pc[k]) for k in comps) + ".")
    por_bloque = [f"{_minus(b['label'])} ({_pts1(sum(pc[c] for c in b['components'] if c in pc))} pts)"
                  for b in blocks_cfg.values() if any(c in pc for c in b["components"])]
    if por_bloque:
        puntos.append("<b>Por subíndice</b>: " + "; ".join(por_bloque) + ".")
    return puntos


CSS = """
@page { size: A4; margin: 14mm 14mm 16mm; }
* { box-sizing: border-box; }
body { font-family: "Helvetica Neue", Helvetica, Arial, "Liberation Sans", Inter, "DejaVu Sans", sans-serif; color: #161615; font-size: 9.5pt; line-height: 1.4; margin: 0; -webkit-font-smoothing: antialiased; }
h1 { font-size: 17pt; font-weight: 700; margin: 0; letter-spacing: -0.015em; }
h2 { font-size: 11pt; font-weight: 700; margin: 0 0 2pt; }
.sub { color: #606060; margin: 2pt 0 0; }
.muted, .unit { color: #8C8B86; font-size: 7.5pt; }
.top { display: flex; justify-content: space-between; align-items: center; gap: 12pt; background: #161615; color: #F2F2F2;
        border-radius: 8px; padding: 10pt 13pt; margin-bottom: 10pt; }
.top .marca { display: flex; align-items: center; gap: 12pt; }
.top .marca img { width: 52pt; height: auto; display: block; }
.top .titulos { border-left: 1px solid rgba(255,255,255,0.2); padding-left: 12pt; }
.top .eyebrow { font-size: 6.5pt; letter-spacing: 0.12em; text-transform: uppercase; color: #999999; }
.top h1 { color: #F2F2F2; }
.top .sub { color: #D9D9D9; }
.top .meta { text-align: right; color: #D9D9D9; font-size: 8.5pt; }
.top .meta a { color: #6ECFA8; }
.hero { display: grid; grid-template-columns: 52mm 1fr; gap: 8pt; margin-bottom: 8pt; }
.card { background: #F4F3EE; border: 1px solid rgba(22,22,21,0.10); border-radius: 8px; padding: 7pt 9pt; break-inside: avoid; }
.num-big { font-size: 36pt; font-weight: 700; line-height: 1; letter-spacing: -0.02em; margin: 6pt 0 4pt; }
.num-big small { font-size: 13pt; color: #8C8B86; font-weight: 500; }
.pill { display: inline-block; padding: 2pt 8pt; border-radius: 999px; font-weight: 600; font-size: 8.5pt; color: #fff; }
.gauge { display: flex; gap: 1.5px; height: 7pt; margin: 9pt 0 2pt; position: relative; }
.gauge span:first-child { border-radius: 4px 0 0 4px; } .gauge span:last-child { border-radius: 0 4px 4px 0; }
.gauge i { position: absolute; top: -3pt; width: 2.5pt; height: 13pt; margin-left: -1.25pt; background: #161615; border-radius: 2px; box-shadow: 0 0 0 1.5px #fff; }
.scale { display: flex; justify-content: space-between; font-size: 6.5pt; color: #8C8B86; }
.kv { display: grid; grid-template-columns: auto auto; gap: 2pt 8pt; margin-top: 8pt; font-size: 8pt; color: #606060; }
.kv b { color: #161615; text-align: right; }
ul.res { margin: 4pt 0 0; padding-left: 13pt; } ul.res li { margin-bottom: 3pt; }
.chart svg, .chart img { width: 100%; height: auto; display: block; }
.note { color: #8C8B86; font-size: 7.5pt; margin: 0 0 4pt; }
.racconto p { margin: 4pt 0 6pt; font-size: 9.5pt; line-height: 1.5; }
.racconto ul { margin: 4pt 0 0; padding-left: 14pt; } .racconto li { margin: 2pt 0; }
.racconto h3 { font-size: 9.5pt; margin: 8pt 0 0; }
table.vars { width: 100%; border-collapse: collapse; font-size: 8.3pt; }
table.vars th { text-align: left; color: #606060; font-weight: 600; border-bottom: 1px solid #B8B5AC; padding: 4pt 4pt; }
table.vars td { border-bottom: 1px solid #E2DFD6; padding: 2.1pt 4pt; vertical-align: top; }
table.vars .num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 10pt; }
.g-sub { grid-template-columns: 1.6fr 1fr; }
.subs-t { margin-top: 8pt; font-size: 7.5pt; color: #8C8B86; }
.kv.subs { margin-top: 3pt; }
.kv.subs span { display: flex; align-items: center; gap: 4pt; }
.kv.subs i { display: inline-block; width: 8pt; height: 2.5pt; border-radius: 1pt; }
.kv.subs small { font-weight: 400; color: #606060; }
table.aportes td.comp { padding-left: 12pt; color: #606060; }
table.aportes tr.sub td { font-weight: 700; color: #161615; border-top: 1px solid #B8B5AC; }
table.aportes tr.tot td { font-weight: 700; border-top: 1.5px solid #161615; }
table.aportes tr.otras td { font-weight: 700; color: #606060; padding-top: 8pt; border-bottom: 1px solid #B8B5AC; }
table.aportes { font-size: 7.8pt; }
.card.partible { break-inside: auto; }
table.aportes tr { break-inside: avoid; }
table.aportes thead { display: table-header-group; }
table.aportes .muted { color: #8C8B86; font-weight: 400; }
table.aportes th.bar, table.aportes td.bar { width: 12%; }
table.aportes th.c { text-align: center; border-bottom: 1px solid #B8B5AC; padding-bottom: 2pt; }
table.aportes tr.grupo th { border-bottom-width: 0; }
table.aportes tr.grupo th.c { border-bottom: 1px solid #B8B5AC; }
table.aportes th[rowspan] { vertical-align: bottom; border-bottom: 1px solid #B8B5AC; }
table.aportes td:first-child, table.aportes th:first-child { width: 25%; }
table.aportes td.bar div { position: relative; height: 8pt; }
table.aportes td.bar div::after { content: ""; position: absolute; left: 50%; top: -2pt; bottom: -2pt; border-left: 1px solid #B8B5AC; }
table.aportes td.bar i { position: absolute; top: 0; bottom: 0; border-radius: 1.5pt; }
.grid3 { display: grid; grid-template-columns: repeat(2, 1fr); gap: 7pt; }
.grid3 .card { padding: 5pt 7pt; }
/* Diseño por páginas (A4, 267 mm de alto útil): cada .pagina es una hoja y
   su contenido la ocupa entera. */
.pagina { break-after: page; display: flex; flex-direction: column; min-height: 262mm; }
.pagina.ultima { break-after: auto; }
.pagina > .estira { flex: 1; display: flex; flex-direction: column; }
.pagina > .estira > .card, .pagina .hero > .card { flex: 1; }
.rotulo { font-size: 7pt; letter-spacing: 0.12em; text-transform: uppercase; color: #8C8B86; margin: 0 0 5pt; }
.rotulo b { color: #1F6B4E; margin-right: 5pt; }
.p1 .hero { flex: 1; align-items: stretch; margin-bottom: 0; }
.p1 .racconto p { font-size: 10pt; line-height: 1.55; }
.p1 ul.res li { font-size: 9.5pt; }
.p2 table.aportes { font-size: 8.4pt; }
.p2 table.aportes td, .p2 table.aportes th { padding-top: 3.1pt; padding-bottom: 3.1pt; }
.p2 table.aportes td:first-child, .p2 table.aportes th:first-child { width: 31%; }
.p2 .card { display: flex; flex-direction: column; }
.p3 .card { display: flex; flex-direction: column; justify-content: center; }
.p3 .card + .card { margin-top: 8pt; }
.p4 .grid3 .card { padding: 3pt 6pt; }
/* --- Diseño editorial (A4 vertical) ------------------------------------ */
.rh { display: flex; justify-content: space-between; font-size: 6.8pt; color: #8C8B86; letter-spacing: 0.02em;
      border-bottom: 0.6pt solid #B8B5AC; padding-bottom: 3pt; margin-bottom: 9pt; }
.rotulo { margin: 0 0 3pt; }
.titular { font-size: 21pt; line-height: 1.12; font-weight: 700; letter-spacing: -0.02em; margin: 4pt 0 4pt; max-width: 165mm; }
.titulo-sec { font-size: 17pt; line-height: 1.15; font-weight: 700; letter-spacing: -0.015em; margin: 0 0 4pt; }
.bajada { font-size: 10pt; line-height: 1.45; color: #606060; margin: 0 0 9pt; max-width: 170mm; }
.kicker { font-size: 7pt; font-weight: 700; letter-spacing: 0.12em; text-transform: uppercase; color: #1F6B4E;
          border-top: 1.5pt solid #161615; padding-top: 4pt; margin: 0 0 6pt; }
.kpis { display: grid; grid-template-columns: 1.25fr 1fr 1fr 1fr; gap: 6pt; margin: 4pt 0 6pt; }
.kpi { background: #F4F3EE; border-radius: 6px; padding: 7pt 9pt; }
.kpi .kl { font-size: 7.4pt; color: #606060; line-height: 1.25; min-height: 18pt; display: flex; gap: 4pt; align-items: flex-start; }
.kpi .kl i { flex: none; width: 8pt; height: 2.5pt; border-radius: 1pt; margin-top: 4pt; }
.kpi .kv1 { font-size: 22pt; font-weight: 700; letter-spacing: -0.02em; line-height: 1; margin-top: 3pt; }
.kpi .kv1 small { font-size: 9pt; font-weight: 400; color: #8C8B86; margin-left: 1pt; }
.kpi .kd { font-size: 7.6pt; font-weight: 600; color: #8C8B86; }
.kpi-main { background: #161615; color: #F2F2F2; }
.kpi-main .kl { color: #D9D9D9; }
.kpi-main .kv1 { font-size: 30pt; }
.kpi-main .kv1 small { color: #999999; }
.kpi-main .kt { display: inline-block; margin: 4pt 0 0 6pt; font-size: 7.4pt; font-weight: 700; color: #161615; padding: 1.5pt 6pt; border-radius: 999px; }
.kpi-main .kd { margin-left: 4pt; }
.gauge-ed { margin: 0 0 10pt; }
.gauge-ed .gauge { margin: 4pt 0 2pt; }
.cols { display: grid; grid-template-columns: 1fr 58mm; gap: 12pt; flex: 1; }
.col-texto p { font-size: 9.7pt; line-height: 1.55; margin: 0 0 6pt; text-align: left; hyphens: auto; }
.col-texto .racconto p { font-size: 9.7pt; line-height: 1.55; margin: 0 0 6pt; }
.col-datos { font-size: 8.2pt; }
.mini-t { font-size: 7.4pt; font-weight: 700; margin: 6pt 0 2pt; color: #161615; }
ul.mov { list-style: none; margin: 0; padding: 0; }
ul.mov li { display: flex; justify-content: space-between; gap: 6pt; padding: 2.4pt 0; border-bottom: 0.5pt solid #D9D6CC; }
ul.mov li b { font-variant-numeric: tabular-nums; white-space: nowrap; }
.nota-al { font-size: 6.8pt; color: #8C8B86; margin: 4pt 0 8pt; }
.col-datos .kv { grid-template-columns: 1fr auto; border-top: 1.5pt solid #161615; padding-top: 5pt; margin-top: 4pt; }
.pie { font-size: 6.8pt; color: #8C8B86; line-height: 1.35; margin: 6pt 0 0; border-top: 0.5pt solid #D9D6CC; padding-top: 3pt; }
.p2 .pie { margin-top: auto; }
.p2 table.aportes { font-size: 8.6pt; }
.p2 table.aportes td, .p2 table.aportes th { padding-top: 3.4pt; padding-bottom: 3.4pt; }
.p2 table.aportes tr.sub td { background: #F4F3EE; }
.p2 table.aportes tr.tot td { background: #161615; color: #F2F2F2; }
.p2 table.aportes tr.tot td .muted { color: #B3B3B3; }
.fig { margin: 0 0 8pt; padding: 0; display: flex; flex-direction: column; }
.fig-t { font-size: 12.5pt; font-weight: 700; letter-spacing: -0.01em; line-height: 1.2; border-top: 1.5pt solid #161615; padding-top: 5pt; }
.fig-s { font-size: 7.6pt; color: #606060; margin: 2pt 0 4pt; }
.p3 .pie, .p4 .pie { margin-top: auto; }
.p4 .grid3 { gap: 6pt 10pt; }
.mini { border-top: 0.8pt solid #161615; padding-top: 2pt; }
.fig-ph { flex: none; margin-top: 8pt; }
.pagina-texto { break-before: auto; }
.p4 .pie { margin-top: auto; }
.apendice p, .apendice li { font-size: 8.1pt; line-height: 1.32; }
.apendice td { font-size: 6.7pt !important; padding: 1.5pt 3pt !important; line-height: 1.22 !important; }
.section { margin-top: 8pt; break-inside: avoid; }
.page { break-before: page; }
.legend { display: flex; flex-wrap: wrap; gap: 4pt 10pt; font-size: 7pt; color: #606060; margin-top: 4pt; }
.legend span::before { content: ""; display: inline-block; width: 8pt; height: 6pt; border-radius: 2px; margin-right: 3pt; background: var(--c); vertical-align: middle; }
.method p { margin: 0 0 6pt; color: #3A3A38; }
.method p.pie { color: #8C8B86; margin: 10pt 0 0; }
.method table { width: 100%; border-collapse: collapse; font-size: 8pt; margin: 4pt 0 8pt; }
.method td, .method th { border-bottom: 1px solid #E2DFD6; padding: 3pt 4pt; text-align: left; }
.method .num { text-align: right; font-variant-numeric: tabular-nums; }
.apendice td { vertical-align: top; font-size: 7.4pt; line-height: 1.3; padding: 2.5pt 4pt; }
.apendice tr.sub td { background: #ECEAE3; padding-top: 4pt; }
.apendice ul { margin: 0 0 6pt; padding-left: 13pt; color: #3A3A38; } .apendice li { margin-bottom: 3pt; }
a { color: #1F6B4E; text-decoration: none; }
"""


def _serie_payload(payload: dict | None, key: str) -> pd.Series | None:
    datos = ((payload or {}).get("series", {}).get(key) or {}).get("data")
    if not datos:
        return None
    return pd.Series([v for _, v in datos], index=pd.to_datetime([f for f, _ in datos]), dtype=float)


def _minis_ar(p: pd.DataFrame, semana: Semana, payload: dict | None = None) -> list[str]:
    return [
        chart_mini([("Oficial", p["tc_oficial_ref"], S1), ("MEP", p.get("usd_mep"), S2), ("CCL", p.get("usd_ccl"), S3)],
                   "Tipo de cambio", "$ por USD", semana),
        chart_mini([("Brecha MEP", p.get("brecha_mep"), S1), ("Canje", p.get("canje"), S2)],
                   "Brecha MEP / oficial y canje", "%", semana),
        chart_mini([("Riesgo país", p["riesgo_pais"], S1)], "Riesgo país", "pb", semana),
        # Netas: dato de fin de mes de la planilla de reservas (formato FMI).
        chart_mini([("Brutas", p["reservas"], S1), ("Netas", _serie_payload(payload, "reservas_netas"), S2, "der"),
                    ("Sin FMI", _serie_payload(payload, "reservas_netas_sin_fmi"), S3, "der")],
                   "Reservas", "M USD; netas, eje derecho", semana),
        chart_mini([("Futuros", p.get("deval_implicita"), S1)], "Devaluación implícita", "% TNA a 90 días", semana),
        # Cada contrato es de USD 1.000: miles de contratos = millones de USD.
        chart_mini([("Posición abierta", p.get("futuros_interes_abierto") / 1000 if "futuros_interes_abierto" in p else None, S1),
                    ("Vendida por el BCRA", p.get("posicion_bcra"), S2)],
                   "Futuros de dólar", "millones de USD", semana),
        chart_mini([("Depósitos", p.get("depositos_usd"), S1)], "Depósitos en USD", "millones de USD", semana),
        chart_mini([("Oficial", p.get("vol_oficial"), S1), ("CCL", p.get("vol_ccl"), S2)],
                   "Volatilidad cambiaria", "% anualizada, 20 días", semana),
    ]



# Clave de lo que deja de contar de la semana anterior (no se muestra: los
# aportes de la semana no suman el cambio del índice).
APENDICE_FLUJOS = '<b>Por su movimiento de la semana</b> (tipo de cambio real, reservas, BADLAR y depósitos en dólares). Se miden por cuánto se movieron en los últimos 5 días, centrado en cero: unas reservas que suben restan y una BADLAR que sube suma. Su aporte al cambio del índice compara el movimiento de esta semana con el de la anterior: si las reservas suben menos que la semana pasada, el índice sube; si la BADLAR sube lo mismo dos semanas seguidas, no lo mueve.'


def construir_html(semana: Semana, p: pd.DataFrame, payload: dict, perfil: dict | None = None) -> str:
    perfil = perfil or PERFIL_AR
    blocks_cfg = perfil["blocks"]
    indice = p["indice_0_100"]
    f_cierre, i1 = _hasta(indice, semana.viernes)
    if f_cierre is None:
        raise SystemExit("No hay datos del índice para la semana pedida.")
    _, i0 = _hasta(indice, semana.viernes - pd.Timedelta(days=7))
    _, i4 = _hasta(indice, semana.viernes - pd.Timedelta(days=28))
    tramo_key, tramo_label = indicators.status_for(i1)

    labels = {c: spec["label"] for b in blocks_cfg.values() for c, spec in b["components"].items()}
    meta = {c["key"]: c for c in payload["ipd"]["components"]}
    pts_cierre = {c: _hasta(p[f"pts_{c}"], semana.viernes)[1] for c in labels if f"pts_{c}" in p}
    sub1 = {b: _hasta(p[f"indice_bloque_{b}"], semana.viernes)[1] for b in blocks_cfg if f"indice_bloque_{b}" in p}
    sub0 = {b: _hasta(p[f"indice_bloque_{b}"], semana.viernes - pd.Timedelta(days=7))[1] for b in blocks_cfg if f"indice_bloque_{b}" in p}
    colores_sub = dict(zip(blocks_cfg, [S1, S2, S3]))
    dpts = indicators.cambio_por_componente(p, semana.viernes, list(pts_cierre))
    sub_pts = {b: sum(dpts[c] for c in blocks_cfg[b]["components"] if c in dpts and np.isfinite(dpts[c]))
                for b in blocks_cfg}
    subs_hero = "".join(
        f"<span><i style='background:{colores_sub[b]}'></i>{html.escape(blocks_cfg[b]['label'])}</span>"
        f"<b>{fmt(sub1[b], 1)} °C <small>({_pts1(sub_pts.get(b, np.nan))} pts)</small></b>"
        for b in blocks_cfg if b in sub1 and np.isfinite(sub1[b]))
    sub_svg = chart_subindices(indice, [(blocks_cfg[b]["label"], p[f"indice_bloque_{b}"], colores_sub[b]) for b in sub1], semana) if sub1 else ""

    if "futuros_oi" in p:
        # Cada contrato es de USD 1.000: miles de contratos = millones de USD. Es
        # el promedio de 21 días que usa el índice, no el dato del día.
        p = p.assign(futuros_oi_musd=p["futuros_oi"] / 1000)
    if "cer" in p and "tc_oficial_ref" in p:
        p = p.assign(tcr=p["tc_oficial_ref"] / p["cer"].ffill() * 100)
    tabla, datos = tabla_variables(p, semana, perfil["variables"])
    # Los datos de la tabla son, como el índice, promedios de los últimos
    # INDICE_SUAVIZADO días hábiles (en el calendario del índice).
    dias = p["indice_0_100"].dropna().index
    prom = pd.DataFrame({col: p[col].ffill().reindex(dias).rolling(config.INDICE_SUAVIZADO).mean()
                         for col, *_ in perfil["variables"] if col in p}, index=dias)
    _, datos_prom = tabla_variables(prom, semana, perfil["variables"])
    for col, dp in datos_prom.items():
        datos[col].update({k: dp[k] for k in ("v", "v_prev", "a", "d", "a4", "d4")})
    for b in blocks_cfg.values():
        for c, spec in b["components"].items():
            vk = _var_comp(perfil, c)
            if spec.get("transform") in ("level", "desvio_12m") and vk in datos and vk in p:
                x = p[vk][p.index <= semana.viernes].dropna()
                datos[vk]["habitual"] = (x.tail(config.IPD_ZSCORE_WINDOW).median() if spec["transform"] == "level"
                                         else x.tail(252).mean())
    # Reservas y depósitos: su variación semanal (5 días hábiles) promediada
    # en INDICE_SUAVIZADO días, en el calendario del índice.
    for vk in VARIACION_DE_VARIACION:
        if vk in datos and vk in p:
            x = p[vk].ffill().reindex(dias)
            prom = (x - x.shift(config.IPD_HORIZON)).rolling(config.INDICE_SUAVIZADO).mean()
            datos[vk]["prom20"] = _hasta(prom, semana.viernes)[1]
            datos[vk]["prom20_prev"] = _hasta(prom, semana.viernes - pd.Timedelta(days=7))[1]
    pesos_b = {b: (payload["ipd"]["blocks"].get(b, {}).get("weight") or blocks_cfg[b]["weight"]) for b in blocks_cfg}
    tabla_html = tabla_aportes(blocks_cfg, meta, dpts, sub1, sub0, i1, i0, datos, perfil)
    puntos = resumen(indice, semana, dpts, perfil)
    texto_semana = racconto(semana.viernes)

    gauge = "".join(f"<span style='flex:{min(hi, config.INDICE_MAX) - lo};background:{TRAMO_COLOR[k]}'></span>"
                    for lo, hi, k, _ in config.INDICE_TRAMOS)
    gauge += f"<i style='left:{max(0, min(100, (i1 - config.INDICE_MIN) / (config.INDICE_MAX - config.INDICE_MIN) * 100)):.1f}%'></i>"
    leyenda = "".join(f"<span style='--c:{TRAMO_COLOR[k]}'>{html.escape(l)} ({lo:+g} a {min(hi, config.INDICE_MAX):+g})</span>"
                      for lo, hi, k, l in config.INDICE_TRAMOS)

    # --- Piezas editoriales -------------------------------------------------
    d_sem = i1 - i0 if np.isfinite(i0) else np.nan
    tramo_txt = tramo_label.lower()
    if not np.isfinite(d_sem) or abs(d_sem) < 0.05:
        titular = f"El termómetro se mantuvo en {fmt(i1, 1)} °C: {tramo_txt}"
    else:
        titular = (f"El termómetro {'subió' if d_sem > 0 else 'bajó'} {fmt(abs(d_sem), 1)} °C "
                   f"y cerró en {fmt(i1, 1)} °C: {tramo_txt}")
    subs_ok = [b for b in blocks_cfg if b in sub1 and np.isfinite(sub1[b])]
    if subs_ok:
        b_max = max(subs_ok, key=lambda b: sub1[b]); b_min = min(subs_ok, key=lambda b: sub1[b])
        bajada = (f"{blocks_cfg[b_max]['label']} es el subíndice con más presión ({fmt(sub1[b_max], 1)} °C); "
                  f"{_minus(blocks_cfg[b_min]['label'])}, el de menos ({fmt(sub1[b_min], 1)} °C).")
    else:
        b_max = b_min = None
        bajada = ""

    def _cambio(v1, v0):
        if not (np.isfinite(v1) and np.isfinite(v0)):
            return ""
        d = v1 - v0
        if abs(d) < 0.05:
            return "<span class='kd'>sin cambios</span>"
        return f"<span class='kd' style='color:{SUBE if d > 0 else BAJA}'>{'▲' if d > 0 else '▼'} {fmt(abs(d), 1)} °C</span>"

    kpis = (f"<div class='kpi kpi-main'><div class='kl'>Índice de Dolarización</div>"
            f"<div class='kv1'>{fmt(i1, 1)} °C</div>{_cambio(i1, i0)}"
            f"<div class='kt' style='background:{TRAMO_COLOR.get(tramo_key, MUTED)}'>{html.escape(tramo_label)}</div></div>")
    kpis += "".join(
        f"<div class='kpi'><div class='kl'><i style='background:{colores_sub[b]}'></i>{html.escape(blocks_cfg[b]['label'])}</div>"
        f"<div class='kv1'>{fmt(sub1[b], 1)} °C</div>{_cambio(sub1[b], sub0.get(b, np.nan))}</div>"
        for b in subs_ok)

    pc = {k: v for k, v in dpts.items() if np.isfinite(v)}

    def _lista(signo):
        comps = sorted((k for k in pc if signo * pc[k] >= 0.1), key=lambda k: -abs(pc[k]))[:4]
        if not comps:
            return "<li class='muted'>Ninguno relevante</li>"
        return "".join(f"<li><span>{html.escape(labels[k].split(' (')[0])}</span>"
                       f"<b style='color:{SUBE if signo > 0 else BAJA}'>{_pts1(pc[k])}</b></li>" for k in comps)

    _, i_anio = _hasta(indice, semana.viernes - pd.DateOffset(years=1))
    titulo_ind = (f"El índice está {'por encima' if i1 > config.INDICE_NEUTRO else 'por debajo'} del neutral"
                  + (f"; hace un año estaba en {fmt(i_anio, 0)}" if np.isfinite(i_anio) else ""))
    titulo_sub = (f"{blocks_cfg[b_max]['label']} es el subíndice más alto"
                  if b_max else "Subíndices")

    minis = perfil["minis"](p, semana, payload)
    compras = payload.get("monthly", {}).get("compras_personas_humanas", []) if perfil.get("fae") else []
    ph_svg = chart_compras_ph(compras)
    ph_ult = compras[-1] if compras else None

    comp_rows = "".join(
        f"<tr><td>{html.escape(b['label'])}</td><td>{html.escape(spec['label'])}</td>"
        f"<td class='num'>{fmt((meta.get(c, {}).get('weight') or 0) * 100, 0)}%</td>"
        f"<td class='num'>{fmt((meta.get(c, {}).get('weight_ipd') or 0) * 100, 1)}%</td></tr>"
        for b in blocks_cfg.values() for c, spec in b["components"].items())
    pca_cfg = payload.get("config", {}).get("pca", {})
    pca_txt = "; ".join(f"{blocks_cfg[k]['label'] if k in blocks_cfg else 'entre subíndices'}, {fmt(v['varianza_explicada'] * 100, 0)}%"
                        for k, v in pca_cfg.items())
    generado = pd.Timestamp.now(tz="America/Argentina/Buenos_Aires")

    return f"""<!doctype html><html lang="es"><head><meta charset="utf-8"><style>{CSS}</style></head><body>
<div class="pagina p1">
<header class="top">
  <div class="marca"><img src="data:image/png;base64,{LOGO_FUNDAR}" alt="Fundar">
  <div class="titulos"><div class="eyebrow">Reporte semanal</div><h1>Termómetro cambiario{perfil["titulo"]}</h1>
  <p class="sub">Semana del {semana.etiqueta}</p></div></div>
  <div class="meta">Datos al {fecha_larga(f_cierre)}<br><a href="{DASHBOARD_URL}{perfil["query"]}">Tablero diario</a></div>
</header>
{perfil.get("aviso", "")}
<h2 class="titular">{html.escape(titular)}</h2>
<p class="bajada">{html.escape(bajada)}</p>
<div class="kpis">{kpis}</div>
<div class="gauge-ed"><div class="gauge">{gauge}</div>
  <div class="scale"><span>34 °C · apreciación</span><span>36,75 °C · neutral</span><span>depreciación · 40 °C</span></div></div>
<div class="cols">
  <div class="col-texto">
    <p class="kicker">La semana</p>
    {texto_semana or "<p>" + "</p><p>".join(puntos[:2]) + "</p>"}
  </div>
  <aside class="col-datos">
    <p class="kicker">Qué movió el índice</p>
    <p class="mini-t">Empujaron hacia arriba</p><ul class="mov">{_lista(1)}</ul>
    <p class="mini-t">Empujaron hacia abajo</p><ul class="mov">{_lista(-1)}</ul>
    <p class="nota-al">Puntos del índice en la semana. Detalle por variable en la página 2.</p>
    <div class="kv">
      <span>Semana anterior</span><b>{fmt(i0, 0)}</b>
      <span>Hace 4 semanas</span><b>{fmt(i4, 0)}</b>
      {f"<span>Hace un año</span><b>{fmt(i_anio, 0)}</b>" if np.isfinite(i_anio) else ""}
    </div>
  </aside>
</div>
</div>

<div class="pagina p2">
<div class="rh"><span>Termómetro cambiario · Reporte semanal</span><span>Semana del {semana.etiqueta}</span></div>
<p class="rotulo"><b>02</b>Componentes</p>
<h2 class="titulo-sec">Qué movió el índice esta semana</h2>
<p class="bajada">{"".join(x + " " for x in puntos[1:2])}Cada fila muestra el dato de la variable el viernes anterior y este, y cuántos puntos movió el índice. Los aportes suman el cambio del índice.</p>
{tabla_html}
<p class="pie">Rojo: suba del índice; verde: baja. Todos los datos son promedios de los últimos {config.INDICE_SUAVIZADO} días hábiles, igual que el índice (en reservas y depósitos, de su variación semanal). El aporte del tipo de cambio se mide contra la inflación. {perfil["nota_variables"]}</p>
</div>

<div class="pagina p3">
<div class="rh"><span>Termómetro cambiario · Reporte semanal</span><span>Semana del {semana.etiqueta}</span></div>
<p class="rotulo"><b>03</b>Evolución</p>
<figure class="fig">
  <figcaption class="fig-t">{html.escape(titulo_ind)}</figcaption>
  <p class="fig-s">Índice de Dolarización, últimos 18 meses (en grados; 36 a 37,5 °C = normal). <a href="{DASHBOARD_URL}{perfil["query"]}">Versión interactiva</a></p>
  <div class="chart">{chart_indice_anual(indice, semana)}</div>
  <div class="legend">{leyenda}</div>
</figure>
{f'''<figure class="fig">
  <figcaption class="fig-t">{html.escape(titulo_sub)}</figcaption>
  <p class="fig-s">Subíndices, cada uno en su propio termómetro, en grados, con el mismo método que el índice.</p>
  <div class="chart">{sub_svg}</div>
</figure>''' if sub_svg else ""}
<p class="pie">Fuente: elaboración propia con datos de BCRA, ArgentinaDatos, A3 Mercados y Secretaría de Finanzas. La franja sombreada marca la semana del reporte.</p>
</div>

<div class="pagina p4">
<div class="rh"><span>Termómetro cambiario · Reporte semanal</span><span>Semana del {semana.etiqueta}</span></div>
<p class="rotulo"><b>04</b>Variables</p>
<h2 class="titulo-sec">Las variables, en los últimos seis meses</h2>
<p class="bajada">Datos diarios sin promediar. La franja sombreada marca la semana del reporte.</p>
<div class="grid3">{"".join(f"<div class='mini'>{m}</div>" for m in minis)}</div>
{"" if not ph_svg else f'''<figure class="fig fig-ph">
  <figcaption class="fig-t">Compras netas de dólares de personas humanas (FAE)</figcaption>
  <p class="fig-s">Millones de USD por mes y promedio de 12 meses.</p>
  <div class="chart">{ph_svg}</div>
</figure>'''}
<p class="pie">Fuente: BCRA, ArgentinaDatos y A3 Mercados.</p>
</div>

<section class="method pagina-texto">
  <div class="rh"><span>Termómetro cambiario · Reporte semanal</span><span>Semana del {semana.etiqueta}</span></div>
  <p class="rotulo"><b>05</b>Metodología</p>
  <h2>Metodología</h2>
  {perfil["metodo"](pca_txt, pesos_b) if perfil["codigo"] == "ar" else perfil["metodo"](pca_txt)}
  <table><thead><tr><th>Subíndice</th><th>Componente</th><th class="num">Peso en el subíndice</th><th class="num">Peso en el índice</th></tr></thead><tbody>{comp_rows}</tbody></table>
  <p>El promedio ponderado de cada día se promedia con los {config.INDICE_SUAVIZADO - 1} días hábiles anteriores ({config.INDICE_SUAVIZADO} días) y se lleva a un termómetro en grados con la normal acumulada: entre 36 y 37,5 °C es neutral; debajo hay presión apreciatoria (alivio) y arriba, presión depreciatoria. Un valor de 39 °C indica una presión tan alta como la del 10% de los días más tensos desde 2003. Los aportes en puntos reparten la distancia del índice a 50 entre los componentes, así que suman exactamente esa distancia. Si falta un componente, su peso se reparte entre los demás de su subíndice. Cada subíndice también se lleva a su propia escala de 0 a 100 con el mismo método, para leerlo solo; en puntos del índice, los tres subíndices suman la distancia del índice a 50.{perfil["metodo_extra"]}</p>
  <p class="pie">Fuentes: {perfil["fuentes"]}<br>Generado el {generado.day}/{generado.month}/{generado.year} a las {generado:%H:%M} (hora argentina). Tablero diario y datos: <a href="{DASHBOARD_URL}">{DASHBOARD_URL}</a></p>
</section>
{apendice(perfil, meta)}
</body></html>"""


# ---------------------------------------------------------------------------
# Perfiles por país
# ---------------------------------------------------------------------------

def _metodo_ar(pca_txt: str, pesos_b: dict | None = None) -> str:
    pesos_sub_txt = (": " + ", ".join(f"{_minus(config.IPD_BLOCKS[b]['label'])} {fmt(w * 100, 0)}%" for b, w in pesos_b.items())
                     if pesos_b else "")
    return f"""<p>El Índice de Dolarización adapta el <i>Exchange Market Pressure Index</i> (Girton y Roper, 1977; Eichengreen, Rose y Wyplosz, 1996) a la economía bimonetaria argentina. Cada componente se transforma para que un valor más alto signifique más presión y se compara con los últimos dos años (mediana y desvío absoluto mediano, para que un episodio extremo no infle la escala). Para el oficial, las reservas, la BADLAR y los depósitos en dólares, que se miden por su cambio en 5 días hábiles, el centro es cero y no la mediana: así una semana en que las reservas suben siempre resta presión, y una en que caen siempre suma (con la escala de sus dos años anteriores). Los componentes se agrupan en tres subíndices: <b>presión cambiaria</b> (tipo de cambio real (oficial deflactado por el CER), su volatilidad, reservas, tasa en pesos, brecha MEP / oficial y futuros de dólar vendidos por el BCRA, que son intervención como la venta de reservas), <b>dolarización de portafolios</b> (devaluación implícita y posición abierta en futuros de dólar, depósitos en dólares, compras de dólares de personas humanas y financiamiento neto del Tesoro en dólar linked: la demanda de cobertura) y <b>extranjerización de portafolios</b> (canje CCL / MEP, volatilidad del CCL y riesgo país). Dentro de cada subíndice, los pesos salen de componentes principales: cada componente pesa según cuánto se mueve junto con el resto (cargas del primer componente principal de los promedios mensuales desde 2003). Los tres subíndices se ponderan con el mismo método{pesos_sub_txt}. Las cargas negativas valen cero y ningún componente pesa menos del 10% de su subíndice. Varianza explicada por el primer componente: {pca_txt}.</p>"""


# Apéndice metodológico: para cada componente, cómo se mide, qué lo hace
# subir o bajar en la semana.
APENDICE_AR = {
    "tc_a3500": ("Variación del tipo de cambio real (oficial A3500 / CER) en 5 días hábiles.",
                 "Subió el tipo de cambio real: el peso se deprecia en términos reales.",
                 "Bajó el tipo de cambio real: apreciación real."),
    "vol_oficial": ("Volatilidad del oficial en los últimos 20 días hábiles, comparada con la de los dos años anteriores.",
                    "Subió la volatilidad del oficial: más incertidumbre sobre el precio del dólar.",
                    "Bajó la volatilidad del oficial: más calma en el mercado oficial."),
    "reservas": ("Variación de las reservas brutas del BCRA en 5 días hábiles.",
                 "Las reservas cayeron: el BCRA pierde poder de fuego para defender el peso.",
                 "Las reservas subieron: el BCRA acumula respaldo."),
    "tasa": ("Variación de la tasa BADLAR de bancos privados en 5 días hábiles (puntos porcentuales).",
             "Subió la tasa en pesos: hace falta pagar más para que no se pasen al dólar.",
             "Bajó la tasa en pesos: no hace falta convalidar tasas altas para sostener el peso."),
    "brecha_mep": ("Brecha entre el dólar MEP y el oficial, comparada con los dos años anteriores.",
                   "Subió la brecha: el mercado paga más por el dólar libre que por el oficial.",
                   "Bajó la brecha: el oficial y el MEP se acercan."),
    "posicion_bcra": ("Cambio en un mes de la posición vendida en futuros de dólar del BCRA (planilla de reservas). Una posición comprada cuenta como cero.",
                      "El BCRA vendió más futuros que el mes anterior: interviene ofreciendo cobertura para contener la devaluación esperada.",
                      "El BCRA vendió menos futuros que el mes anterior, o redujo su posición."),
    "deval_implicita": ("Devaluación anual implícita en los futuros de dólar a 90 días (A3 Mercados), comparada con los dos años anteriores.",
                        "Los futuros anticipan más devaluación que la semana anterior.",
                        "Los futuros anticipan menos devaluación que la semana anterior."),
    "futuros_oi": ("Posición abierta en futuros de dólar, en millones de USD (promedio de 21 días hábiles), comparada con los dos años anteriores.",
                   "Subió la posición abierta: más gente busca cubrirse contra una devaluación.",
                   "Bajó la posición abierta: menos demanda de cobertura."),
    "depositos_usd": ("Variación de los depósitos en dólares del sector privado en 5 días hábiles.",
                      "Cayeron los depósitos en dólares: retiran dólares de los bancos, señal de desconfianza.",
                      "Crecieron los depósitos en dólares: más confianza en el sistema."),
    "compras_ph": ("Compras netas de dólares de personas humanas en el mes (FAE, balance cambiario del BCRA), comparadas con su promedio de 12 meses. Entra un mes después, cuando el BCRA la publica.",
                   "Las personas compraron más dólares que el mes anterior.",
                   "Las personas compraron menos dólares que el mes anterior."),
    "licit_dl": ("Financiamiento neto del Tesoro en dólar linked y en bonos duales con dólar linked: lo adjudicado en las licitaciones de los últimos 30 días menos lo que venció, en millones de USD, comparado con su promedio de 12 meses (Secretaría de Finanzas).",
                 "El Tesoro colocó más dólar linked del que venció: el mercado sumó cobertura cambiaria.",
                 "Venció más dólar linked del que se renovó: el mercado desarmó cobertura."),
    "canje": ("Diferencia entre el dólar CCL y el MEP, comparada con los dos años anteriores.",
              "Subió el canje: se paga más por tener los dólares afuera que adentro.",
              "Bajó el canje: tener dólares afuera tiene menos premio."),
    "vol_ccl": ("Volatilidad del CCL en los últimos 20 días hábiles, comparada con la de los dos años anteriores.",
                "Subió la volatilidad del CCL: más incertidumbre en el dólar financiero.",
                "Bajó la volatilidad del CCL."),
    "riesgo_pais": ("Riesgo país (EMBI Argentina), en puntos básicos, comparado con los dos años anteriores.",
                    "Subió el riesgo país: más riesgo en la deuda argentina y más incentivo a salir de activos locales.",
                    "Bajó el riesgo país: mejora la confianza en los activos argentinos."),
}


def apendice(perfil: dict, meta: dict) -> str:
    """Apéndice metodológico: una fila por componente con cómo se mide y qué
    significa que haga subir o bajar el índice."""
    textos = perfil.get("apendice") or {}
    filas = []
    for b in perfil["blocks"].values():
        filas.append(f"<tr class='sub'><td colspan='4'><b>{html.escape(b['label'])}</b></td></tr>")
        for c, spec in b["components"].items():
            if c not in textos:
                continue
            como, sube, baja = textos[c]
            peso = meta.get(c, {}).get("weight_ipd")
            peso_txt = f"<br><span class='muted'>{fmt(peso * 100, 1)}% del índice</span>" if peso else ""
            filas.append(f"<tr><td><b>{html.escape(spec['label'])}</b>{peso_txt}</td><td>{html.escape(como)}</td>"
                         f"<td>{html.escape(sube)}</td><td>{html.escape(baja)}</td></tr>")
    if not filas:
        return ""
    return f"""<section class="page method apendice">
  <div class="rh"><span>Termómetro cambiario · Reporte semanal</span><span>Qué mueve el índice</span></div>
  <p class="rotulo"><b>06</b>Apéndice</p>
  <h2>Qué mueve el índice</h2>
  <p>El índice mide cuánta presión hay sobre el peso: arriba de 37,5 °C, presión hacia la depreciación; abajo, alivio. El reporte muestra primero cuántos puntos empuja cada variable el índice por encima o por debajo de 50 (suman la distancia del índice a 50) y después cuánto lo movió frente a la semana anterior. Lo que mueve el índice depende de cómo entra cada variable:</p>
  <ul>
    <li><b>Por su nivel</b> (volatilidades del oficial y del CCL, brecha, canje y devaluación implícita). Si la variable sube en la semana, el índice sube; si baja, baja. Que esté por encima o por debajo de lo habitual de los dos años anteriores define si, en el nivel, cuenta como presión o como calma: una volatilidad baja que sube empuja el índice hacia arriba, aunque todavía cuente como calma.</li>
    <li>{perfil.get("apendice_flujos", APENDICE_FLUJOS)}</li>
    <li><b>Contra una referencia</b>. Las compras de dólares de personas humanas se miden contra su promedio de 12 meses.</li>
  </ul>
  <p>Cuánto mueve el índice cada variable depende de qué tan grande es su cambio frente a lo que suele moverse en los dos años anteriores, y de su peso.</p>
  <table><thead><tr><th style="width:17%">Componente</th><th style="width:27%">Cómo se mide</th><th style="width:28%">Sube el índice en la semana si…</th><th style="width:28%">Baja el índice en la semana si…</th></tr></thead><tbody>{"".join(filas)}</tbody></table>
</section>"""


PERFIL_AR = {
    "codigo": "ar", "titulo": "", "query": "", "blocks": config.IPD_BLOCKS, "variables": VARIABLES,
    # Componente -> variable que lo mide, cuando no tienen el mismo nombre.
    "alias": {"tc_a3500": "tcr", "futuros_oi": "futuros_oi_musd"},
    "minis": _minis_ar, "fae": True, "metodo": _metodo_ar, "apendice": APENDICE_AR,
    "metodo_extra": " Las compras de dólares de personas humanas son mensuales, entran al índice un mes después del cierre de cada mes (cuando el BCRA las publica) y se miden contra su promedio de 12 meses, para no confundir la salida del cepo con presión.",
    "nota_variables": "Las reservas y los depósitos se publican con dos o tres días de rezago.",
    "fuentes": """BCRA (reservas, tipo de cambio A3500, BADLAR, depósitos en dólares, anexo del balance cambiario y planilla de reservas y liquidez en moneda extranjera), ArgentinaDatos (dólar MEP, CCL y blue; riesgo país), A3 Mercados (futuros de dólar) y Secretaría de Finanzas (resultados de las licitaciones del Tesoro). Todas las series se descargan automáticamente.""",
    "panel": config.DATA_DIR / "panel_diario.csv", "json": config.OUTPUT_JSON, "salida": REPORTS_DIR,
}


PERFILES = {"ar": lambda: PERFIL_AR}


def html_a_pdf(html_txt: str, destino: Path, titulo: str = "Termómetro cambiario") -> None:
    from playwright.sync_api import sync_playwright

    footer = ("<div style='font-family:Helvetica Neue,Helvetica,Arial,Liberation Sans,Inter,DejaVu Sans,sans-serif;font-size:7px;color:#8C8B86;width:100%;"
              "padding:0 14mm;display:flex;justify-content:space-between'><span>" + titulo + " · "
              "Reporte semanal</span><span><span class='pageNumber'></span> / "
              "<span class='totalPages'></span></span></div>")
    with sync_playwright() as pw:
        kwargs = {}
        exe = shutil.which("chromium") or shutil.which("chromium-browser")
        # Chromium preinstalado en el contenedor de trabajo (la ruta cambia
        # entre versiones); en GitHub Actions se usa el que instala playwright.
        local = next((c for c in (Path("/opt/pw-browsers/chromium"),
                                  Path("/opt/pw-browsers/chromium-1194/chrome-linux/chrome")) if c.is_file()), None)
        if local:
            kwargs["executable_path"] = str(local)
        elif exe:
            kwargs["executable_path"] = exe
        browser = pw.chromium.launch(**kwargs)
        page = browser.new_page()
        page.set_content(html_txt, wait_until="load")
        page.pdf(path=str(destino), format="A4", print_background=True, display_header_footer=True,
                 header_template="<div></div>", footer_template=footer,
                 margin={"top": "14mm", "bottom": "16mm", "left": "14mm", "right": "14mm"})
        browser.close()


def generar(ref: date, pais: str = "ar") -> Path:
    perfil = PERFILES[pais]()
    semana = semana_anterior(ref)
    p = pd.read_csv(perfil["panel"], index_col=0, parse_dates=True)
    payload = json.loads(perfil["json"].read_text(encoding="utf-8"))
    html_txt = construir_html(semana, p, payload, perfil)
    salida = perfil["salida"]
    salida.mkdir(parents=True, exist_ok=True)
    destino = salida / f"reporte-semanal-{semana.viernes:%Y-%m-%d}.pdf"
    (salida / "ultimo.html").write_text(html_txt, encoding="utf-8")
    html_a_pdf(html_txt, destino, "Termómetro cambiario" + perfil["titulo"])
    shutil.copyfile(destino, salida / "ultimo.pdf")
    log.info("Reporte de la semana del %s: %s", semana.etiqueta, destino)
    return destino


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fecha", help="fecha de referencia AAAA-MM-DD (se informa la semana anterior)")
    parser.add_argument("--pais", default="ar", choices=sorted(PERFILES), help="país (ar por defecto)")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ref = date.fromisoformat(args.fecha) if args.fecha else date.today()
    generar(ref, args.pais)


if __name__ == "__main__":
    main()
