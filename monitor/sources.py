"""Descarga de series desde las fuentes públicas.

Cada función devuelve una `pd.Series` indexada por fecha (DatetimeIndex,
nombre "fecha") o lanza una excepción; el orquestador decide qué hacer si una
fuente falla (usar la última copia guardada).
"""

from __future__ import annotations

import html
import io
import logging
import os
import re
import time
from datetime import date

import pandas as pd
import requests

from . import config

log = logging.getLogger(__name__)

BCRA_BASES = [
    "https://api.bcra.gob.ar/estadisticas/v4.0/monetarias",
    "https://api.bcra.gob.ar/estadisticas/v3.0/monetarias",
]
ARGENTINADATOS_BASE = "https://api.argentinadatos.com/v1"
A3_CLOSING_PRICES = "https://apicem.matbarofex.com.ar/api/v2/closing-prices"
USER_AGENT = "monitor-dolarizacion/1.0 (+https://github.com/elibman36/dolarizacion)"

_session = requests.Session()
_session.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})


def _bcra_verify() -> bool:
    # El certificado de api.bcra.gob.ar tuvo históricamente la cadena
    # incompleta. Sólo si falla en CI, se puede desactivar explícitamente con
    # BCRA_SSL_VERIFY=0 (afecta únicamente a las llamadas al BCRA).
    return os.environ.get("BCRA_SSL_VERIFY", "1") != "0"


def get_json(url: str, params: dict | None = None, verify: bool = True, retries: int = 4):
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            r = _session.get(url, params=params, timeout=60, verify=verify)
            # Errores del cliente (salvo rate limit) no se reintentan.
            if 400 <= r.status_code < 500 and r.status_code != 429:
                r.raise_for_status()
            if r.status_code >= 400:
                raise requests.ConnectionError(f"HTTP {r.status_code} en {url}")
            return r.json()
        except (requests.ConnectionError, requests.Timeout, ValueError) as exc:
            last_exc = exc
        time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"No se pudo descargar {url}: {last_exc}")


def _to_series(records, date_key: str, value_key: str, name: str) -> pd.Series:
    df = pd.DataFrame(records)
    if df.empty:
        return pd.Series(dtype=float, name=name)
    s = pd.Series(
        pd.to_numeric(df[value_key], errors="coerce").values,
        index=pd.to_datetime(df[date_key]).dt.tz_localize(None).dt.normalize(),
        name=name,
    )
    s.index.name = "fecha"
    s = s.dropna()
    return s[~s.index.duplicated(keep="last")].sort_index()


# ---------------------------------------------------------------------------
# BCRA
# ---------------------------------------------------------------------------

def bcra_catalog() -> tuple[str, pd.DataFrame]:
    """Devuelve (base_url, catálogo de variables) de la primera versión que responda."""
    errors = []
    for base in BCRA_BASES:
        try:
            payload = get_json(base, params={"limit": 3000}, verify=_bcra_verify())
            df = pd.DataFrame(payload.get("results", []))
            if not df.empty and "idVariable" in df.columns:
                return base, df
        except Exception as exc:  # noqa: BLE001 - se prueba la siguiente versión
            errors.append(f"{base}: {exc}")
    raise RuntimeError("Catálogo BCRA no disponible. " + " | ".join(errors))


def resolve_bcra_ids(catalog: pd.DataFrame) -> dict[str, int]:
    desc_col = "descripcion" if "descripcion" in catalog.columns else catalog.columns[1]
    ids: dict[str, int] = {}
    for key, spec in config.BCRA_VARIABLES.items():
        if spec.get("id"):
            ids[key] = int(spec["id"])
            continue
        pattern = re.compile(spec["regex"], re.IGNORECASE)
        matches = catalog[catalog[desc_col].astype(str).str.contains(pattern)]
        if matches.empty:
            level = logging.INFO if spec.get("optional") else logging.WARNING
            log.log(level, "BCRA: no se encontró variable para %s (%s)", key, spec["regex"])
            continue
        # Ante varias coincidencias, la de ID más bajo suele ser la serie principal.
        row = matches.sort_values("idVariable").iloc[0]
        ids[key] = int(row["idVariable"])
        log.info("BCRA: %s -> id %s (%s)", key, ids[key], row[desc_col])
    return ids


def _parse_bcra_records(payload: dict) -> list[dict]:
    """Normaliza las respuestas v3 ({fecha, valor}) y v4 ({detalle: [...]})."""
    out: list[dict] = []
    for item in payload.get("results", []) or []:
        if isinstance(item, dict) and "detalle" in item:
            out.extend(item["detalle"] or [])
        else:
            out.append(item)
    return out


def bcra_series(base: str, var_id: int, name: str, start: str = config.START_DATE) -> pd.Series:
    limit = 3000
    records: list[dict] = []
    # Se pide por tramos anuales para no depender de la paginación.
    start_year = int(start[:4])
    for year in range(start_year, date.today().year + 1):
        desde = max(f"{year}-01-01", start)
        hasta = f"{year}-12-31"
        offset = 0
        while True:
            payload = get_json(
                f"{base}/{var_id}",
                params={"desde": desde, "hasta": hasta, "limit": limit, "offset": offset},
                verify=_bcra_verify(),
            )
            chunk = _parse_bcra_records(payload)
            records.extend(chunk)
            if len(chunk) < limit:
                break
            offset += limit
    return _to_series(records, "fecha", "valor", name)


# ---------------------------------------------------------------------------
# ArgentinaDatos
# ---------------------------------------------------------------------------

def argentinadatos_dolar(casa: str, name: str) -> pd.Series:
    payload = get_json(f"{ARGENTINADATOS_BASE}/cotizaciones/dolares/{casa}")
    # Se usa el precio de venta; si falta, el de compra.
    df = pd.DataFrame(payload)
    if df.empty:
        return pd.Series(dtype=float, name=name)
    df["valor"] = pd.to_numeric(df.get("venta"), errors="coerce")
    if "compra" in df.columns:
        df["valor"] = df["valor"].fillna(pd.to_numeric(df["compra"], errors="coerce"))
    s = _to_series(df.to_dict("records"), "fecha", "valor", name)
    return s[s.index >= config.START_DATE]


def argentinadatos_riesgo_pais(name: str = "riesgo_pais") -> pd.Series:
    payload = get_json(f"{ARGENTINADATOS_BASE}/finanzas/indices/riesgo-pais")
    s = _to_series(payload, "fecha", "valor", name)
    return s[s.index >= config.START_DATE]


# ---------------------------------------------------------------------------
# Ámbito Financiero - cotizaciones y riesgo país
# ---------------------------------------------------------------------------

AMBITO_BASE = "https://mercados.ambito.com/"


# Tope de consultas fallidas por serie y corrida. Cuando Ámbito responde con
# error, cada tramo se parte en dos hasta llegar a días sueltos; sin tope, una
# caída del servidor generaba cientos de consultas y la corrida quedaba horas
# colgada (pasó el 29/12/2026 con el riesgo país).
AMBITO_MAX_FALLOS = 12
AMBITO_TIMEOUT = 30


def _ambito_tramo(ruta: str, desde: date, hasta: date, fallos: list | None = None) -> list[tuple]:
    """Una consulta al histórico de Ámbito. Si el servidor falla (pasa con
    algunos tramos), la parte en dos hasta llegar a días sueltos, con un tope
    de AMBITO_MAX_FALLOS consultas fallidas (después devuelve lo que tenga)."""
    fallos = [0] if fallos is None else fallos
    if fallos[0] >= AMBITO_MAX_FALLOS:
        return []
    url = f"{AMBITO_BASE}/{ruta}/historico-general/{desde:%Y-%m-%d}/{hasta:%Y-%m-%d}"
    try:
        r = _session.get(url, timeout=AMBITO_TIMEOUT,
                         headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        r.raise_for_status()
        filas = r.json()[1:]
    except Exception:  # noqa: BLE001
        fallos[0] += 1
        if desde >= hasta or fallos[0] >= AMBITO_MAX_FALLOS:
            return []
        medio = desde + (hasta - desde) / 2
        return (_ambito_tramo(ruta, desde, medio, fallos)
                + _ambito_tramo(ruta, medio + pd.Timedelta(days=1), hasta, fallos))
    out = []
    for f in filas:
        try:
            fecha = pd.to_datetime(f[0], dayfirst=True)
            valor = float(str(f[-1]).replace(".", "").replace(",", "."))
        except (ValueError, TypeError, IndexError):
            continue
        out.append((fecha, valor))
    return out


def ambito_historico(ruta: str, name: str, desde: str) -> pd.Series:
    """Histórico de Ámbito (venta o referencia) desde `desde`, por años."""
    hoy = pd.Timestamp.today().normalize()
    filas = []
    fallos = [0]
    for y in range(int(desde[:4]), hoy.year + 1):
        d = max(pd.Timestamp(f"{y}-01-01"), pd.Timestamp(desde))
        h = min(pd.Timestamp(f"{y}-12-31"), hoy)
        filas += _ambito_tramo(ruta, d, h, fallos)
    if not filas:
        return pd.Series(dtype=float, name=name)
    s = pd.DataFrame(filas, columns=["fecha", "valor"]).groupby("fecha")["valor"].last().sort_index()
    s.index.name = "fecha"
    return s.rename(name)


def limpiar_diaria(s: pd.Series, calendario: pd.DatetimeIndex | None = None, sin_repetidos: bool = False) -> pd.Series:
    """Deja sólo días hábiles: saca fines de semana y, hasta donde llega el
    calendario del BCRA, los días sin rueda (feriados). Con `sin_repetidos`,
    un valor idéntico al del día hábil anterior cuenta como sin dato."""
    s = s.dropna()
    if s.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]), name=s.name)
    s = s[s.index.day_of_week < 5]
    if calendario is not None and len(calendario):
        desde, hasta = calendario.min(), calendario.max()
        s = s[(s.index < desde) | (s.index > hasta) | s.index.isin(calendario)]
    if sin_repetidos:
        s = s[s.ne(s.shift())]
    return s


# ---------------------------------------------------------------------------
# A3 Mercados (ex Matba-Rofex) - futuros de dólar
# ---------------------------------------------------------------------------

def _a3_expiry(symbol: str) -> pd.Timestamp | None:
    """DLR102026 -> último día hábil de octubre de 2026 (vencimiento de A3)."""
    m = re.fullmatch(r"DLR(\d{2})(\d{4})", symbol)
    if not m:
        return None
    month_start = pd.Timestamp(year=int(m.group(2)), month=int(m.group(1)), day=1)
    return month_start + pd.offsets.BMonthEnd(0)


def a3_futuros_dolar(desde: str, hasta: str | None = None) -> pd.DataFrame:
    """Precios de ajuste e interés abierto de los futuros mensuales de dólar.

    Devuelve una fila por fecha y contrato con las columnas que usa
    indicators.implied_devaluation(). La API pagina de a `pageSize` filas.
    """
    hasta = hasta or date.today().isoformat()
    rows: list[dict] = []
    for year in range(int(desde[:4]), int(hasta[:4]) + 1):
        a, b = max(desde, f"{year}-01-01"), min(hasta, f"{year}-12-31")
        if a > b:
            continue
        page = 1
        while True:
            payload = get_json(A3_CLOSING_PRICES, params={
                "product": "DLR", "segment": "Monedas", "type": "FUT",
                "excludeEmptyVol": "false", "from": a, "to": b,
                "page": page, "pageSize": 1000, "_ds": 1,
            })
            data = payload.get("data", []) or []
            for x in data:
                venc = _a3_expiry(str(x.get("symbol", "")))
                if venc is None:
                    continue
                rows.append({
                    "fecha": str(x["dateTime"])[:10],
                    "contrato": x["symbol"],
                    "vencimiento": venc.strftime("%Y-%m-%d"),
                    "precio_ajuste": x.get("settlement"),
                    "interes_abierto": x.get("openInterest"),
                    "volumen": x.get("volume"),
                    "tasa_implicita_a3": x.get("impliedRate"),
                })
            size = int(payload.get("pageSize") or len(data) or 1)
            total = int(payload.get("totalEntries") or 0)
            if not data or page * size >= total:
                break
            page += 1
            time.sleep(0.3)
    return pd.DataFrame(rows, columns=["fecha", "contrato", "vencimiento", "precio_ajuste",
                                       "interes_abierto", "volumen", "tasa_implicita_a3"])


# ---------------------------------------------------------------------------
# BCRA - Anexo del Informe de Evolución del Mercado de Cambios
# ---------------------------------------------------------------------------

def parse_compras_personas_humanas(datos: pd.DataFrame) -> pd.DataFrame:
    """Compras y ventas mensuales de billetes y divisas de personas humanas.

    `datos` es la hoja larga del anexo (Anexo, Mes, Sector, Monto, A, B, C, D),
    con montos en dólares: las compras de los clientes figuran con signo
    negativo (egresos del mercado) y las ventas con signo positivo. Se toma el
    rubro "Compra-venta de billetes y divisas sin fines específicos"
    (formación de activos externos) del sector personas humanas.
    """
    d = datos.copy()
    d.columns = [str(c).strip() for c in d.columns]
    d = d[d["Sector"].astype(str).str.strip().str.casefold() == config.BCRA_ANEXO_SECTOR.casefold()]
    d = d[d["B"].astype(str).str.contains(r"compra-venta de billetes", case=False, regex=True)]
    d["Monto"] = pd.to_numeric(d["Monto"], errors="coerce")
    d["fecha"] = pd.to_datetime(d["Mes"]).dt.strftime("%Y-%m")
    compras = d[d["C"].astype(str).str.contains(r"^\s*02- compra", case=False, regex=True)]
    ventas = d[d["C"].astype(str).str.contains(r"^\s*01- venta", case=False, regex=True)]
    out = pd.DataFrame({
        "compras_usd_millones": -compras.groupby("fecha")["Monto"].sum() / 1e6,
        "ventas_usd_millones": ventas.groupby("fecha")["Monto"].sum() / 1e6,
    }).fillna(0.0).round(2)
    out.index.name = "fecha"
    out["fuente"] = "BCRA, anexo del Informe de Evolución del Mercado de Cambios"
    return out.reset_index().sort_values("fecha")


def parse_flujos_financieros(datos: pd.DataFrame) -> pd.DataFrame:
    """Flujos de la cuenta financiera por el mercado oficial de cambios, todos
    los sectores, en millones de USD por mes (+ ingresan dólares, − salen):

    - inversión de portafolio de no residentes (ingresos, egresos y neto);
    - inversión directa de no residentes (neto, incluye inmuebles);
    - préstamos financieros, títulos de deuda y líneas de crédito (neto).
    """
    d = datos.copy()
    d.columns = [str(c).strip() for c in d.columns]
    d["Monto"] = pd.to_numeric(d["Monto"], errors="coerce") / 1e6
    d["fecha"] = pd.to_datetime(d["Mes"]).dt.strftime("%Y-%m")
    b = d["B"].astype(str).str.strip()
    dd = d["D"].astype(str).str.strip().str.casefold()
    nr = b.str.startswith("01- Inversión directa y de portafolio de no residentes")
    port = nr & dd.str.startswith("inversión de portafolio")
    suma = lambda m: d[m].groupby("fecha")["Monto"].sum()
    out = pd.DataFrame({
        "portafolio_ingresos": suma(port & dd.str.endswith("ingresos")),
        "portafolio_egresos": suma(port & dd.str.endswith("egresos")),
        "directa_neto": suma(nr & ~port),
        "deuda_neto": suma(b.str.startswith("02- Préstamos financieros")),
    }).fillna(0.0)
    out["portafolio_neto"] = out["portafolio_ingresos"] + out["portafolio_egresos"]
    out = out.round(1)
    out.index.name = "fecha"
    return out.reset_index().sort_values("fecha")


def bcra_anexo_cambios() -> pd.DataFrame:
    """Hoja larga del anexo del Informe de Evolución del Mercado de Cambios."""
    r = _session.get(config.BCRA_ANEXO_CAMBIOS_URL, timeout=180, verify=_bcra_verify(),
                     headers={"Accept": "*/*"})
    r.raise_for_status()
    return pd.read_excel(io.BytesIO(r.content), sheet_name=config.BCRA_ANEXO_HOJA, engine="openpyxl")


def bcra_compras_personas_humanas(datos: pd.DataFrame | None = None) -> pd.DataFrame:
    out = parse_compras_personas_humanas(bcra_anexo_cambios() if datos is None else datos)
    if out.empty:
        raise RuntimeError("el anexo no trae operaciones de personas humanas")
    return out


# ---------------------------------------------------------------------------
# BCRA - Planilla de Reservas Internacionales y Liquidez en Moneda Extranjera
# ---------------------------------------------------------------------------

def _numero_planilla(x: str) -> float:
    """Número de la planilla: los PDF viejos usan punto decimal ("-6,904.60") y
    los nuevos coma ("-1.248,77"). El separador decimal es el último seguido
    de uno o dos dígitos."""
    x = x.strip()
    m = re.search(r"[.,](\d{1,2})$", x)
    entero, dec = (x[:m.start()], m.group(1)) if m else (x, "0")
    return float(re.sub(r"[.,]", "", entero) + "." + dec)


# Número con decimales (descarta las llamadas a notas pegadas al texto, como el
# "6" de "depósitos 6 -16.754,11").
_NUM_DEC = r"(-?\d[\d.,]*[.,]\d{2})(?!\d)"


def _reservas_netas_planilla(t: str) -> dict:
    """Reservas brutas (I.A) y pasivos del BCRA a menos de un año (sección II,
    columna de las autoridades monetarias): II.1 préstamos, valores y depósitos
    (encajes en dólares, depósitos del Tesoro, BIS), II.2 posiciones cortas en
    contratos a término (el swap con China) y II.3 otros (pases pasivos). Los
    pasivos van con signo negativo, como en la planilla. None si no se leen."""
    out = {"reservas_brutas_usd_millones": None, "pasivos_cp_bcra_usd_millones": None}
    m = re.search(r"A\. Activos de reserva oficiales\s*" + _NUM_DEC, t)
    if m:
        out["reservas_brutas_usd_millones"] = _numero_planilla(m.group(1))
    i, j = t.find("II. Flujos netos predeterminados"), t.find("III. Flujos")
    if m is None or i < 0 or j < i:
        return out
    sec = t[i:j]
    total = 0.0
    for patron in (r"1\. Pr[ée]stamos en moneda extranjera[^\n]*?" + _NUM_DEC,
                   r"swaps de monedas\)\s*\d*\s*" + _NUM_DEC,
                   r"3\. Otros \(especificar\)[ \t]*" + _NUM_DEC):
        x = re.search(patron, sec)
        if x:  # ítem en blanco = sin pasivos de ese tipo
            total += _numero_planilla(x.group(1))
    out["pasivos_cp_bcra_usd_millones"] = round(-abs(total) if total else 0.0, 2) + 0.0
    return out


def parse_planilla_reservas(texto: str) -> dict | None:
    """Posición del BCRA en derivados de moneda extranjera liquidados en pesos.

    Es el ítem IV.(1)(b) de la planilla del FMI (NEDD): "Instrumentos
    financieros denominados en moneda extranjera y liquidados por otros medios
    (por ejemplo, en moneda nacional) - derivados financieros (forwards,
    futuros y opciones)". En la práctica, los futuros de dólar en A3/ROFEX.
    Devuelve fecha de cierre y posiciones cortas y largas en millones de USD
    (cortas con signo negativo, como en la planilla).
    """
    t = re.sub(r"[ \t]+", " ", texto)
    fecha = re.search(r"final del per[ií]odo\)?\s*(\d{2}/\d{2}[/.]\d{2,4})", t)
    i = t.find("liquidados por otros medios")
    if fecha is None or i < 0:
        return None
    tramo = t[i:i + 700]
    num = r"(-?\d[\d.,]*)"
    cortas = re.search(r"Posiciones cortas[^\d\n-]*" + num, tramo)
    largas = re.search(r"Posiciones largas[^\d\n-]*" + num, tramo)
    fecha_cierre = re.sub(r"[.]", "/", fecha.group(1))
    out = {"fecha": pd.to_datetime(fecha_cierre, dayfirst=True).strftime("%Y-%m"), **_reservas_netas_planilla(t)}
    if cortas is None and largas is None:
        # Ítem en blanco: hasta 2011 el BCRA no lo informaba ("no disponibles").
        # Desde 2012 siempre trae un número, aunque sea 0.
        return {**out, "cortas_usd_millones": None, "largas_usd_millones": None,
                "vendida_neta_usd_millones": None}
    c = _numero_planilla(cortas.group(1)) if cortas else 0.0
    l = _numero_planilla(largas.group(1)) if largas else 0.0
    return {**out,
            "cortas_usd_millones": round(-abs(c), 2) + 0.0,  # sin "-0.0"
            "largas_usd_millones": round(abs(l), 2),
            "vendida_neta_usd_millones": round(abs(c) - abs(l), 2)}


def fmi_programa_girado(fecha: str) -> dict | None:
    """Monto girado del programa con el FMI de abril de 2025 (Extended Fund
    Facility del 11/04/2025) a una fecha, en millones de USD, y el tipo de
    cambio USD por DEG de esa fecha. None si la página no trae el dato."""
    r = _session.get("https://www.imf.org/external/np/fin/tad/extarr2.aspx",
                     params={"memberKey1": 30, "date1key": fecha}, timeout=60)
    r.raise_for_status()
    t = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", r.text)))
    m = re.search(r"Extended Fund Facility\s+Apr 11, 2025\s+\w{3} \d{1,2}, \d{4}\s+([\d,]+)\s+([\d,]+)", t)
    girado_deg = float(m.group(2).replace(",", "")) / 1000 if m else 0.0  # miles de DEG -> millones
    usd_por_deg = fmi_usd_por_deg(fecha)
    if usd_por_deg is None:
        return None
    return {"fecha": fecha[:7], "girado_deg_millones": girado_deg, "usd_por_deg": usd_por_deg,
            "girado_usd_millones": round(girado_deg * usd_por_deg, 2)}


def fmi_usd_por_deg(fecha: str) -> float | None:
    """Dólares por DEG del último día hábil del mes de `fecha` (FMI)."""
    r = _session.get("https://www.imf.org/external/np/fin/data/rms_mth.aspx",
                     params={"SelectDate": fecha, "reportType": "CVSDR"}, timeout=60)
    r.raise_for_status()
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))
    m = re.search(r"U\.S\. dollar\s+((?:(?:\d\.\d+|NA)\s+)+)", t)
    if not m:
        return None
    valores = [float(v) for v in m.group(1).split() if v != "NA"]
    # "Currency units per SDR": para el dólar ronda 1,3-1,5.
    return valores[-1] if valores and 1 < valores[-1] < 2 else None


def bcra_planilla_reservas(mes: str) -> dict | None:
    """Descarga y lee la planilla de un mes ("YYYY-MM"). None si no está publicada."""
    import pdfplumber  # dependencia sólo de esta fuente

    for plantilla in config.BCRA_PLANILLA_URLS:
        url = plantilla.format(mm=mes[5:7], yy=mes[2:4], yyyy=mes[:4])
        r = _session.get(url, timeout=60, verify=_bcra_verify(), headers={"Accept": "*/*"})
        if r.status_code != 404 and r.content.startswith(b"%PDF"):
            break
        if r.status_code not in (200, 404):
            r.raise_for_status()
    else:
        return None
    with pdfplumber.open(io.BytesIO(r.content)) as pdf:
        texto = "\n".join((p.extract_text() or "") for p in pdf.pages)
    out = parse_planilla_reservas(texto)
    if out is None:
        raise RuntimeError(f"no se encontró la posición en derivados en {url}")
    if out["fecha"] != mes:
        log.warning("planilla %s: la fecha de cierre es %s", url, out["fecha"])
    out["fecha"] = mes
    return out
