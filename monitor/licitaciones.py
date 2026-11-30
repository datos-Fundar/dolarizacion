"""Licitaciones del Tesoro: instrumentos dólar linked adjudicados.

Lee los comunicados de resultados de la Secretaría de Finanzas
(argentina.gob.ar/economia/finanzas/noticias) y guarda, por licitación y por
instrumento vinculado al dólar, el valor nominal ofrecido y adjudicado (en
millones de USD) y el valor efectivo adjudicado (en millones de pesos). Es la
demanda de cobertura cambiaria que absorbe el Tesoro.

    python -m monitor.licitaciones            # revisa las últimas páginas
    python -m monitor.licitaciones --todas    # rearma la historia (desde 2019)

Sólo licitaciones por efectivo: los canjes y conversiones no son demanda nueva
de cobertura y se dejan afuera.
"""
from __future__ import annotations

import argparse
import html
import logging
import re
import time

import pandas as pd
import requests

from . import config

log = logging.getLogger(__name__)

BASE = "https://www.argentina.gob.ar"
NOTICIAS = BASE + "/economia/finanzas/noticias"
COLUMNAS = ["fecha", "tipo", "ticker", "instrumento", "vno_ofertado_usd", "vno_adjudicado_usd",
            "ve_adjudicado_ars", "url", "vencimiento", "vno_circulacion_usd"]
_UA = {"User-Agent": "monitor-dolarizacion/1.0 (+https://github.com/elibman36/dolarizacion)"}
_MESES = {m: i + 1 for i, m in enumerate(
    "enero febrero marzo abril mayo junio julio agosto septiembre octubre noviembre diciembre".split())}
_DL = re.compile(r"VINCULAD[AO]S? AL D[ÓO]LAR|D[ÓO]LAR LINKED|DOLLAR LINKED|LELINK", re.I)
# Duales con cobertura cambiaria: los "bonos en moneda dual" (en USD) y los
# duales TAMAR / dólar linked. Los duales en pesos (tasa fija / TAMAR, CER /
# TAMAR) no tienen nada que ver con el dólar y quedan afuera.
_DUAL_DL = re.compile(r"MONEDA DUAL|^BONO DUAL|DUAL[^()]*D[ÓO]LAR LINKED", re.I)
_EXCLUIR = re.compile(r"conversi[oó]n|canje", re.I)


def _get(url: str, intentos: int = 3) -> str:
    for k in range(intentos):
        try:
            r = requests.get(url, headers=_UA, timeout=40)
            r.raise_for_status()
            return r.text
        except Exception as exc:  # noqa: BLE001 - se reintenta
            if k == intentos - 1:
                raise
            log.info("licitaciones: reintento %s (%s)", url, exc)
            time.sleep(4)
    return ""


def listar(paginas: range) -> list[str]:
    """URLs de los comunicados de resultados en esas páginas de noticias."""
    urls: list[str] = []
    for p in paginas:
        t = _get(f"{NOTICIAS}?page={p}")
        for h in re.findall(r'href="(/noticias/[^"]*resultado[^"]*)"', t):
            if h not in urls and not _EXCLUIR.search(h):
                urls.append(h)
        time.sleep(0.4)
    return urls


def _lineas(t: str) -> list[str]:
    i = t.find("<article")
    s = t[i:] if i > 0 else t
    j = s.find("Descargas")
    s = s[:j] if j > 0 else s
    s = re.sub(r"<(script|style).*?</\1>", "", s, flags=re.S)
    s = re.sub(r"<br\s*/?>", "\n", s)
    s = re.sub(r"</(p|td|th|tr|li|h\d|div)>", "\n", s)
    txt = html.unescape(re.sub(r"<[^>]+>", "", s))
    return [re.sub(r"\s+", " ", l).strip() for l in txt.splitlines() if l.strip()]


def _num(x: str) -> float | None:
    try:
        return float(x.replace(".", "").replace(",", "."))
    except ValueError:
        return None


def _vto(l: str) -> str | None:
    m = re.search(r"VENCIMIENTO (\d{1,2}) DE ([A-ZÁÉÍÓÚ]+) DE (\d{4})", l.upper())
    if not m:
        return None
    mes = _MESES.get(m.group(2).lower().replace("é", "e").replace("á", "a"))
    return f"{m.group(3)}-{mes:02d}-{int(m.group(1)):02d}" if mes else None


def parse(t: str, url: str = "") -> list[dict]:
    """Instrumentos dólar linked de un comunicado de resultados."""
    L = _lineas(t)
    fecha = None
    for l in L[:15]:
        m = re.search(r"(\d{1,2}) de ([a-z]+) de (\d{4})", l)
        if m and m.group(2) in _MESES:
            fecha = f"{m.group(3)}-{_MESES[m.group(2)]:02d}-{int(m.group(1)):02d}"
            break
    if fecha is None:
        return []
    # Algunos comunicados suman, después de la licitación por efectivo, una
    # conversión de títulos: se corta ahí.
    for k, l in enumerate(L[8:], start=8):
        if re.match(r"^([A-Z0-9]\)|\d\.)?\s*(Resultado de la )?Licitaci[oó]n (por|de|para) (la )?conversi", l, re.I):
            L = L[:k]
            break
    out = []
    for i, l in enumerate(L):
        if len(l) < 25 or not (_DL.search(l) or _DUAL_DL.search(l)) or not re.match(r"(LETRA|BONO|LELINK)", l, re.I):
            continue
        vals = []
        for k in range(i + 1, min(i + 16, len(L))):
            # Corta en el próximo instrumento o en el comienzo de otro bloque
            # (p. ej. "2) Instrumentos denominados ... en dólares"), para no
            # tomar números de la tabla siguiente.
            if re.match(r"(LETRA|BONO|\(\*|[a-h]\)|\d\)|Resultado|Total|Seguidamente|Instrumento|VNO|Adicionalmente)", L[k], re.I):
                break
            vals.append(L[k])
        # Las columnas vienen siempre en el mismo orden: VNO ofrecido y
        # adjudicado (millones de USD), valor efectivo adjudicado (millones
        # de pesos), precio... El rótulo de moneda cambió según la época
        # (USD, U$S, $ o nada), así que se toman por posición.
        nums = [0.0 if re.fullmatch(r"Desiert[oa]", v, re.I) else _num(m.group(1)) for v in vals
                for m in [re.fullmatch(r"(?:USD|U\$S|\$)?\s*([\d\.]+(?:,\d+)?)\s*(?:USD)?\s*(?:\((?:\*+|\d)\))?|Desiert[oa]", v, re.I)] if m]
        if len(nums) < 3:
            continue
        usd, pes = nums[:2], nums[2:3]
        if usd[1] == 0:  # desierta: no hay valor efectivo adjudicado
            pes = [0.0]
        # Control: el valor efectivo en pesos sobre el VNO en USD tiene que
        # parecerse a un tipo de cambio; si no, el formato no es el esperado.
        if usd[1] and pes[0] and not (10 < pes[0] / usd[1] < 5000):
            log.warning("licitaciones: montos raros en %s (%s)", url or fecha, l[:60])
            continue
        par = " ".join(re.findall(r"\(([^)]*)\)", l))
        tk = re.search(r"\b(?!OPCI)([A-Z][A-Z0-9]{3,5})\b", par.replace("OPCION", ""))
        tk = tk.group(1) if tk and re.search(r"\d", tk.group(1)) else ""
        if not tk:
            m = re.search(r"VENCIMIENTO (\d{1,2}) DE ([A-ZÁÉÍÓÚ]+) DE (\d{4})", l.upper())
            tk = f"vto {m.group(1)}-{m.group(2).lower()[:3]}-{m.group(3)}" if m else ""
        tipo = "dual" if _DUAL_DL.search(l) else "dl"
        # La última columna es el VNO total en circulación después de la
        # licitación (millones de USD): el stock de ese instrumento.
        circ = nums[-1] if len(nums) >= 5 else None
        out.append({"fecha": fecha, "tipo": tipo, "ticker": tk, "instrumento": l[:200],
                    "vno_ofertado_usd": usd[0], "vno_adjudicado_usd": usd[1],
                    "ve_adjudicado_ars": pes[0] if pes else None, "url": url,
                    "vencimiento": _vto(l), "vno_circulacion_usd": circ})
    if not out:
        # Formato de 2020: un solo bono, con los totales en dólares (no en
        # millones) en el texto.
        txt = " || ".join(L)
        of = re.search(r"Total VNO Ofertado en USD \|\| ([\d\.]+)", txt)
        ad = re.search(r"Total VNO Adjudicado en USD \|\| ([\d\.]+)", txt)
        bono = next((l for l in L if _DL.search(l) and re.match(r"BONO", l, re.I)), None)
        if of and ad and bono:
            m = re.search(r"VENCIMIENTO (\d{1,2}) DE ([A-ZÁÉÍÓÚ]+) DE (\d{4})", bono.upper())
            out.append({"fecha": fecha, "tipo": "dl", "ticker": f"vto {m.group(1)}-{m.group(2).lower()[:3]}-{m.group(3)}" if m else "",
                        "instrumento": bono[:200], "vno_ofertado_usd": _num(of.group(1)) / 1e6,
                        "vno_adjudicado_usd": _num(ad.group(1)) / 1e6, "ve_adjudicado_ars": None, "url": url,
                        "vencimiento": _vto(bono), "vno_circulacion_usd": None})
    return out


def _cache():
    return config.SERIES_DIR / "licitaciones_dl.csv"


# ---------------------------------------------------------------------------
# Conversiones (canjes) de instrumentos dólar linked
# ---------------------------------------------------------------------------
# Antes de cada vencimiento, Finanzas suele ofrecer convertir la letra que vence
# en otras dólar linked. Eso no es cobertura nueva ni cobertura que se pierde:
# saca VNO del instrumento que vence (lo "rescatado") y lo suma a los nuevos.
# Sin esto, lo que vence se sobreestima (se cuenta como vencido lo que se
# convirtió) y el stock de los instrumentos nuevos queda corto.
CONV_COLUMNAS = ["fecha", "origen", "vencimiento_origen", "vno_rescatado_usd", "pct_convertido", "destino",
                 "vencimiento_destino", "vno_adjudicado_usd", "url"]
_TICKER_DL = re.compile(r"\b(D\d{2}[A-Z]\d|TZV[A-Z0-9]{2,3})\b")


def _conv_cache():
    return config.SERIES_DIR / "conversiones_dl.csv"


def cargar_conversiones() -> pd.DataFrame:
    if _conv_cache().exists():
        return pd.read_csv(_conv_cache(), dtype={"fecha": str, "vencimiento_origen": str, "vencimiento_destino": str})
    return pd.DataFrame(columns=CONV_COLUMNAS)


def parse_conversion(t: str, url: str = "", vencimientos: dict | None = None) -> list[dict]:
    """Resultado de una licitación de conversión de un instrumento dólar
    linked: una fila por instrumento recibido, con el VNO rescatado del que
    se entrega (el total, repetido en cada fila)."""
    L = _lineas(t)
    fecha = next((f"{m.group(3)}-{_MESES[m.group(2)]:02d}-{int(m.group(1)):02d}" for l in L[:20]
                  for m in [re.fullmatch(r"(\d{1,2}) de ([a-z]+) de (\d{4})", l.strip())] if m and m.group(2) in _MESES), None)
    titulo = next((l for l in L if re.match(r"Resultado de la (licitaci[oó]n para la )?conversi", l, re.I)), "")
    m = _TICKER_DL.search(titulo)
    if not (fecha and m):
        return []
    origen = m.group(1)
    venc_o = _vto(titulo) or (vencimientos or {}).get(origen)
    filas, rescatado = [], None
    # "El total adjudicado representa el 75% del VNO en circulación": con eso
    # se sabe el stock del instrumento que se entrega justo antes del canje.
    pct = next((_num(mp.group(1)) for l in L for mp in [re.search(r"representa (?:el )?([\d\.]+(?:,\d+)?)\s*% del VNO en circulaci", l, re.I)] if mp), None)
    for i, l in enumerate(L):
        mt = re.search(r"rescatado\b.*?\bUSD\s*([\d\.]+(?:,\d+)?)", l, re.I)
        if mt:
            rescatado = _num(mt.group(1))
        if re.fullmatch(r"VNO RESCATADO TOTAL.*", l.strip(), re.I) and i + 1 < len(L):
            mt = re.fullmatch(r"USD\s*([\d\.]+(?:,\d+)?)", L[i + 1].strip())
            if mt:
                rescatado = _num(mt.group(1))
        if not (re.match(r"(LETRA|BONO)", l, re.I) and _DL.search(l)):
            continue
        nums = []
        for k in range(i + 1, min(i + 8, len(L))):
            if re.match(r"(LETRA|BONO|VNO|El VNO|\(\*)", L[k], re.I):
                break
            mt = re.fullmatch(r"USD\s*([\d\.]+(?:,\d+)?)", L[k].strip())
            if mt:
                nums.append(_num(mt.group(1)))
        if len(nums) < 3:
            continue
        td = _TICKER_DL.search(" ".join(re.findall(r"\(([^)]*)\)", l)))
        filas.append({"fecha": fecha, "origen": origen, "vencimiento_origen": venc_o, "destino": td.group(1) if td else "",
                      "vencimiento_destino": _vto(l), "vno_adjudicado_usd": nums[1], "url": url,
                      "_resc": nums[3] if len(nums) >= 4 else None})
    if rescatado is None and filas:
        # Formato con una columna "VNO a ser rescatado": el total viene en la
        # primera fila (si hay una por fila, se suman).
        parciales = [f["_resc"] for f in filas if f["_resc"] is not None]
        rescatado = sum(parciales) if len(parciales) == len(filas) else (parciales[0] if parciales else None)
    for f in filas:
        f.pop("_resc")
        f["vno_rescatado_usd"] = rescatado
        f["pct_convertido"] = pct
    return filas


def actualizar_conversiones(paginas: range = range(0, 3)) -> pd.DataFrame:
    previo = cargar_conversiones()
    vistos = set(previo["url"]) if not previo.empty else set()
    lic = cargar()
    venc = dict(zip(lic["ticker"], lic["vencimiento"]))
    filas = []
    for p in paginas:
        t = _get(f"{NOTICIAS}?page={p}")
        for h in dict.fromkeys(re.findall(r'href="(/noticias/resultado[^"]*conversi[^"]*)"', t)):
            if h in vistos or not re.search(r"lelink|linked", h, re.I):
                continue
            try:
                filas += parse_conversion(_get(BASE + h), h, venc)
            except Exception as exc:  # noqa: BLE001
                log.warning("licitaciones: no se pudo leer la conversión %s (%s)", h, exc)
            time.sleep(0.4)
        time.sleep(0.4)
    if not filas:
        return previo
    nuevo = pd.concat([previo, pd.DataFrame(filas)], ignore_index=True).drop_duplicates(["url", "destino"], keep="last")
    nuevo = nuevo.sort_values(["fecha", "destino"])
    config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
    nuevo[CONV_COLUMNAS].to_csv(_conv_cache(), index=False)
    log.info("licitaciones: %d conversiones dólar linked nuevas", len(filas))
    return nuevo


def cargar() -> pd.DataFrame:
    if _cache().exists():
        return pd.read_csv(_cache(), dtype={"fecha": str, "vencimiento": str}).reindex(columns=COLUMNAS)
    return pd.DataFrame(columns=COLUMNAS)


def actualizar(paginas: range = range(0, 3)) -> pd.DataFrame:
    """Agrega al CSV los comunicados nuevos de esas páginas de noticias."""
    previo = cargar()
    vistos = set(previo["url"]) if not previo.empty else set()
    filas = []
    for h in listar(paginas):
        if h in vistos:
            continue
        try:
            filas += parse(_get(BASE + h), h)
        except Exception as exc:  # noqa: BLE001 - un comunicado roto no frena el resto
            log.warning("licitaciones: no se pudo leer %s (%s)", h, exc)
        time.sleep(0.4)
    if not filas:
        return previo
    nuevo = pd.concat([previo, pd.DataFrame(filas)], ignore_index=True)
    nuevo = nuevo.drop_duplicates(["fecha", "ticker", "instrumento"], keep="last").sort_values(["fecha", "ticker"])
    config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
    nuevo[COLUMNAS].to_csv(_cache(), index=False)
    log.info("licitaciones: %d instrumentos dólar linked nuevos", len(filas))
    return nuevo


def por_licitacion(df: pd.DataFrame | None = None) -> pd.DataFrame:
    """Totales por licitación: ofrecido y adjudicado en dólar linked (M USD)."""
    df = cargar() if df is None else df
    if df.empty:
        return pd.DataFrame(columns=["fecha", "ofertado_usd", "adjudicado_usd", "instrumentos"])
    tipo = df["tipo"].fillna("dl")
    g = df[tipo == "dl"].groupby("fecha").agg(ofertado_usd=("vno_ofertado_usd", "sum"),
                                              adjudicado_usd=("vno_adjudicado_usd", "sum"),
                                              instrumentos=("ticker", lambda s: ", ".join(x for x in s if isinstance(x, str) and x)))
    # Los duales con dólar linked, aparte: lo adjudicado por licitación.
    du = df[tipo == "dual"].groupby("fecha")["vno_adjudicado_usd"].sum().rename("duales_usd")
    g = g.join(du, how="outer")
    g[["ofertado_usd", "adjudicado_usd", "duales_usd"]] = g[["ofertado_usd", "adjudicado_usd", "duales_usd"]].fillna(0.0)
    g["instrumentos"] = g["instrumentos"].fillna("")
    return g.reset_index()


def neto_total(ventana: int = 30, df: pd.DataFrame | None = None, conv: pd.DataFrame | None = None) -> pd.Series:
    """Financiamiento neto del Tesoro en instrumentos con cobertura
    cambiaria, por día (millones de USD): dólar linked (adjudicado menos lo
    que vence de su stock) más duales con dólar linked (lo licitado en
    efectivo menos esa misma parte cuando vence: casi todo su stock vino de
    canjes, que no se cuentan)."""
    if df is None:
        df, conv = cargar(), (cargar_conversiones() if conv is None else conv)
    dl = flujo_neto(ventana, df, conv=conv)["neto"]
    if (df["tipo"] == "dual").any():
        du = flujo_neto(ventana, df, tipo="dual", solo_efectivo=True)["neto"]
        dl = dl.add(du, fill_value=0.0)
    return dl


def flujo_mensual(df: pd.DataFrame | None = None, conv: pd.DataFrame | None = None) -> pd.DataFrame:
    """Por mes (millones de USD): lo colocado y lo vencido en dólar linked y en
    duales con dólar linked (de éstos, sólo lo licitado en efectivo), lo
    ofrecido en dólar linked y el neto. Es lo mismo que suma licit_dl, por mes
    calendario en vez de 30 días."""
    if df is None:
        df, conv = cargar(), (cargar_conversiones() if conv is None else conv)
    if df.empty:
        return pd.DataFrame(columns=["mes", "dl_colocado", "dl_vencido", "duales_colocado", "duales_vencido",
                                     "ofrecido", "neto", "dl_stock", "duales_stock"])
    dl = flujo_neto(1, df, conv=conv)
    cols = {"dl_colocado": dl["adjudicado"], "dl_vencido": dl["vencido"]}
    if (df["tipo"] == "dual").any():
        du = flujo_neto(1, df, tipo="dual", solo_efectivo=True)
        cols |= {"duales_colocado": du["adjudicado"], "duales_vencido": du["vencido"]}
    m = pd.DataFrame(cols).fillna(0.0).resample("MS").sum()
    for c in ("duales_colocado", "duales_vencido"):
        if c not in m:
            m[c] = 0.0
    # Stock en circulación a fin de mes (incluye lo que entró por canjes): el
    # último valor en circulación que informó Finanzas para cada instrumento.
    m["dl_stock"] = dl["stock"].resample("MS").last().reindex(m.index).fillna(0.0)
    m["duales_stock"] = (flujo_neto(1, df, tipo="dual")["stock"].resample("MS").last().reindex(m.index).fillna(0.0)
                         if (df["tipo"] == "dual").any() else 0.0)
    of = df[df["tipo"].fillna("dl") == "dl"].assign(fecha=lambda x: pd.to_datetime(x["fecha"]))
    m["ofrecido"] = of.groupby(pd.Grouper(key="fecha", freq="MS"))["vno_ofertado_usd"].sum().reindex(m.index, fill_value=0.0)
    m["neto"] = m["dl_colocado"] + m["duales_colocado"] - m["dl_vencido"] - m["duales_vencido"]
    m.index = m.index.strftime("%Y-%m")
    return m.rename_axis("mes").reset_index()


def fusionar(otro: str) -> pd.DataFrame:
    """Une el CSV guardado con otra copia (p. ej. la que ya está en GitHub):
    la serie sólo se agranda, así que ninguna de las dos pierde filas."""
    df = pd.concat([pd.read_csv(otro, dtype={"fecha": str}), cargar()], ignore_index=True)
    df = df.drop_duplicates(["fecha", "ticker", "instrumento"], keep="last").sort_values(["fecha", "ticker"])
    df[COLUMNAS].to_csv(_cache(), index=False)
    return df


def flujo_neto(ventana: int = 30, df: pd.DataFrame | None = None, tipo: str = "dl",
               solo_efectivo: bool = False, conv: pd.DataFrame | None = None) -> pd.DataFrame:
    """Por día: lo adjudicado en dólar linked en los últimos `ventana` días,
    lo que venció en esos días y la diferencia (financiamiento neto), más el
    stock en circulación. Millones de USD. Cada instrumento se identifica por
    su vencimiento; lo que vence es su último VNO en circulación conocido (o,
    si el comunicado no lo trae, la suma de lo adjudicado)."""
    if df is None:
        df = cargar()
        conv = cargar_conversiones() if conv is None else conv
    df = df[(df["tipo"].fillna("dl") == tipo) & df["vencimiento"].notna()].copy()
    df["fecha"] = pd.to_datetime(df["fecha"])
    df["vencimiento"] = pd.to_datetime(df["vencimiento"])
    df = df.sort_values("fecha")
    df["acum"] = df.groupby("vencimiento")["vno_adjudicado_usd"].cumsum()
    # Con solo_efectivo, lo que vence es lo que se colocó por licitación en
    # efectivo (sin lo que entró por canjes): entradas y salidas simétricas.
    df["stock"] = df["acum"] if solo_efectivo else df["vno_circulacion_usd"].fillna(df["acum"])
    hoy = pd.Timestamp.today().normalize()
    dias = pd.date_range(df["fecha"].min(), max(hoy, df["fecha"].max()), freq="D")
    adj = df.groupby("fecha")["vno_adjudicado_usd"].sum().reindex(dias, fill_value=0.0)
    if conv is not None and not conv.empty and tipo == "dl" and not solo_efectivo:
        stock, venc = _stock_con_conversiones(df, conv, dias)
    else:
        ult = df.groupby("vencimiento")["stock"].last()
        venc = ult[ult.index <= dias[-1]].groupby(level=0).sum().reindex(dias, fill_value=0.0)
        stock = pd.Series(0.0, index=dias)
        for v, g in df.groupby("vencimiento"):
            s = g.groupby("fecha")["stock"].last().reindex(dias).ffill().fillna(0.0)
            stock += s.where(dias < v, 0.0)
    w = f"{ventana}D"
    out = pd.DataFrame({"adjudicado": adj.rolling(w).sum(), "vencido": venc.rolling(w).sum(), "stock": stock})
    out["neto"] = out["adjudicado"] - out["vencido"]
    return out


def _stock_con_conversiones(df: pd.DataFrame, conv: pd.DataFrame, dias: pd.DatetimeIndex) -> tuple[pd.Series, pd.Series]:
    """Stock diario y vencimientos (millones de USD) con las conversiones:
    en cada licitación el stock de un instrumento pasa a ser el VNO en
    circulación que informa Finanzas (o se le suma lo adjudicado si no lo
    informa); una conversión le resta lo rescatado al que se entrega y le suma
    lo adjudicado al que se recibe. Vence lo que queda el día anterior."""
    conv = conv.copy()
    conv["fecha"] = pd.to_datetime(conv["fecha"])
    for c in ("vencimiento_origen", "vencimiento_destino"):
        conv[c] = pd.to_datetime(conv[c])
    eventos: dict = {}
    for _, r in df.iterrows():
        circ = r["vno_circulacion_usd"]
        eventos.setdefault(r["vencimiento"], []).append(
            (r["fecha"], 0, ("fijar", circ) if pd.notna(circ) else ("sumar", r["vno_adjudicado_usd"])))
    for _, r in conv.iterrows():
        if pd.notna(r["vencimiento_destino"]):
            eventos.setdefault(r["vencimiento_destino"], []).append((r["fecha"], 1, ("sumar", r["vno_adjudicado_usd"])))
    for _, r in conv.drop_duplicates("url").iterrows():
        if pd.notna(r["vencimiento_origen"]) and pd.notna(r["vno_rescatado_usd"]):
            ev = eventos.setdefault(r["vencimiento_origen"], [])
            pct = r.get("pct_convertido")
            if pd.notna(pct) and pct > 0:
                ev.append((r["fecha"], 0.5, ("fijar", r["vno_rescatado_usd"] / (pct / 100))))
            ev.append((r["fecha"], 1, ("sumar", -r["vno_rescatado_usd"])))
    stock = pd.Series(0.0, index=dias)
    venc = pd.Series(0.0, index=dias)
    for v, evs in eventos.items():
        nivel, puntos = 0.0, {}
        for f, _, (op, x) in sorted(evs, key=lambda e: (e[0], e[1])):
            nivel = x if op == "fijar" else nivel + x
            puntos[f] = max(nivel, 0.0)
        s = pd.Series(puntos).sort_index()
        s = s[~s.index.duplicated(keep="last")].reindex(dias.union(s.index)).ffill().fillna(0.0).reindex(dias)
        stock += s.where(dias < v, 0.0)
        if v <= dias[-1] and v >= dias[0]:
            antes = s[dias < v]
            venc[v] += float(antes.iloc[-1]) if len(antes) else 0.0
    return stock, venc


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--todas", action="store_true", help="recorre todas las páginas de noticias")
    ap.add_argument("--fusionar", metavar="CSV", help="sólo une el CSV guardado con esta otra copia")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    if a.fusionar:
        print(f"{len(fusionar(a.fusionar))} instrumentos")
        return
    df = actualizar(range(0, 110) if a.todas else range(0, 3))
    print(por_licitacion(df).tail(12).to_string(index=False))


if __name__ == "__main__":
    main()
