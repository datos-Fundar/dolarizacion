"""Orquestador: descarga, calcula el IPD y publica data/monitor.json.

Uso:
    python -m monitor.build            # descarga todo y recalcula
    python -m monitor.build --offline  # recalcula con las series ya guardadas
"""

from __future__ import annotations

import argparse
import json
import logging
import math
from datetime import date, datetime, timezone

import numpy as np
import pandas as pd

from . import claves, config, indicators, licitaciones, sources

log = logging.getLogger("monitor")


# ---------------------------------------------------------------------------
# Persistencia de series crudas
# ---------------------------------------------------------------------------

def _cache_path(key: str):
    return config.SERIES_DIR / f"{key}.csv"


def load_cached(key: str) -> pd.Series:
    path = _cache_path(key)
    if not path.exists():
        return pd.Series(dtype=float, name=key, index=pd.DatetimeIndex([], name="fecha"))
    df = pd.read_csv(path, parse_dates=["fecha"])
    s = df.set_index("fecha")["valor"].rename(key)
    return s


def save_series(key: str, s: pd.Series) -> None:
    config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
    s = s.rename("valor").rename_axis("fecha")
    s.to_frame().to_csv(_cache_path(key), date_format="%Y-%m-%d", float_format="%.6g")


# Registro de hasta qué fecha hacia atrás ya se pidió cada serie, para que las
# corridas diarias sólo descarguen lo nuevo y la historia se pida una sola vez.
_DOWNLOADS_META = "_descargas.json"


def _downloads_meta() -> dict:
    path = config.SERIES_DIR / _DOWNLOADS_META
    return json.loads(path.read_text()) if path.exists() else {}


def _save_downloads_meta(meta: dict) -> None:
    config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
    (config.SERIES_DIR / _DOWNLOADS_META).write_text(json.dumps(meta, indent=1, sort_keys=True))


def incremental_start(key: str, start: str, overlap_days: int = 60) -> str:
    """Fecha desde la que hay que descargar `key`.

    Si la historia desde `start` ya se pidió alguna vez, se re-descargan sólo
    los últimos `overlap_days` (las fuentes revisan datos recientes).
    """
    cached = load_cached(key) if key != "futuros_dolar" else None
    requested = _downloads_meta().get(key)
    if requested and requested <= start:
        if cached is None:
            return start
        if not cached.empty:
            return (cached.index.max() - pd.Timedelta(days=overlap_days)).strftime("%Y-%m-%d")
    return start


def mark_downloaded(key: str, start: str) -> None:
    meta = _downloads_meta()
    meta[key] = start
    _save_downloads_meta(meta)


def refresh(key: str, fetch) -> tuple[pd.Series, str]:
    """Descarga una serie y la combina con la copia guardada.

    Los datos nuevos tienen prioridad (las fuentes revisan valores), pero si la
    descarga falla o viene vacía se conserva la historia previa.
    """
    cached = load_cached(key)
    try:
        fresh = fetch()
        if fresh is None or fresh.empty:
            raise RuntimeError("respuesta vacía")
        merged = fresh.combine_first(cached).sort_index()
        save_series(key, merged)
        return merged, "ok"
    except Exception as exc:  # noqa: BLE001 - una fuente caída no frena el resto
        log.warning("%s: fallo la descarga (%s); uso copia guardada (%d obs)", key, exc, len(cached))
        return cached, f"error: {exc}"


FUTURES_CACHE = "futuros_dolar"


def load_futures(offline: bool) -> pd.DataFrame:
    """Futuros de A3 (descarga incremental)."""
    path = config.SERIES_DIR / f"{FUTURES_CACHE}.csv"
    cached = pd.read_csv(path) if path.exists() else pd.DataFrame()
    fut = cached
    if not offline:
        requested = _downloads_meta().get(FUTURES_CACHE)
        if requested and requested <= config.FUTUROS_START_DATE and not cached.empty:
            # Se re-descargan los últimos 10 días por si A3 corrige ajustes.
            desde = (pd.to_datetime(cached["fecha"]).max() - pd.Timedelta(days=10)).strftime("%Y-%m-%d")
        else:
            desde = config.FUTUROS_START_DATE
        try:
            fresh = sources.a3_futuros_dolar(desde)
            fut = pd.concat([cached, fresh]).drop_duplicates(["fecha", "contrato"], keep="last")
            fut = fut.sort_values(["fecha", "vencimiento"])
            config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
            fut.to_csv(path, index=False)
            mark_downloaded(FUTURES_CACHE, config.FUTUROS_START_DATE)
            log.info("A3: %d filas de futuros (%d descargadas desde %s)", len(fut), len(fresh), desde)
        except Exception as exc:  # noqa: BLE001
            log.warning("A3 no disponible (%s); uso copia guardada (%d filas)", exc, len(cached))
    return fut


PH_CACHE = "compras_personas_humanas"


def falta_mes_anterior(cached: pd.DataFrame, hoy: date | None = None) -> bool:
    """El anexo de un mes sale hacia fin del mes siguiente. Mientras falte el
    mes anterior, se busca todos los días en vez de cada tantos días."""
    if cached.empty:
        return True
    hoy = hoy or datetime.now(timezone.utc).date()
    anterior = (pd.Period(hoy, "M") - 1).strftime("%Y-%m")
    return str(cached["fecha"].max()) < anterior


def load_compras_personas_humanas(offline: bool) -> pd.DataFrame:
    """Compras de USD de personas humanas (anexo del BCRA)."""
    path = config.SERIES_DIR / f"{PH_CACHE}.csv"
    cached = pd.read_csv(path, dtype={"fecha": str}) if path.exists() else pd.DataFrame()
    data = cached
    last = _downloads_meta().get(f"{PH_CACHE}_ultima_descarga")
    due = (last is None or cached.empty or
           (datetime.now(timezone.utc).date() - datetime.fromisoformat(last).date()).days
           >= config.BCRA_ANEXO_DIAS_ENTRE_DESCARGAS
           or falta_mes_anterior(cached)
           or not (config.SERIES_DIR / f"{FLUJOS_CACHE}.csv").exists())
    if not offline and due:
        try:
            datos = sources.bcra_anexo_cambios()
            fresh = sources.bcra_compras_personas_humanas(datos)
            data = pd.concat([cached, fresh]).drop_duplicates("fecha", keep="last").sort_values("fecha")
            config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
            data.to_csv(path, index=False)
            # Del mismo archivo, los flujos de la cuenta financiera.
            try:
                sources.parse_flujos_financieros(datos).to_csv(config.SERIES_DIR / f"{FLUJOS_CACHE}.csv", index=False)
            except Exception as exc:  # noqa: BLE001
                log.warning("Anexo del BCRA: no se pudieron leer los flujos financieros (%s)", exc)
            meta = _downloads_meta()
            meta[f"{PH_CACHE}_ultima_descarga"] = datetime.now(timezone.utc).date().isoformat()
            _save_downloads_meta(meta)
            log.info("BCRA anexo: %d meses de compras de personas humanas", len(data))
        except Exception as exc:  # noqa: BLE001
            log.warning("Anexo del BCRA no disponible (%s); uso copia guardada (%d meses)", exc, len(cached))
    return data


FLUJOS_CACHE = "flujos_financieros"


def load_flujos_financieros() -> pd.DataFrame:
    """Flujos de la cuenta financiera (se descargan junto con la FAE)."""
    path = config.SERIES_DIR / f"{FLUJOS_CACHE}.csv"
    return pd.read_csv(path, dtype={"fecha": str}) if path.exists() else pd.DataFrame()


def licitaciones_neto(offline: bool) -> pd.Series:
    """Financiamiento neto del Tesoro en dólar linked (adjudicado menos
    vencimientos en LICIT_DL_VENTANA días), por día. Baja antes los
    comunicados nuevos de la Secretaría de Finanzas."""
    if not offline:
        try:
            licitaciones.actualizar()
        except Exception as exc:  # noqa: BLE001
            log.warning("Licitaciones del Tesoro no disponibles (%s); uso copia guardada", exc)
        try:
            licitaciones.actualizar_conversiones()
        except Exception as exc:  # noqa: BLE001
            log.warning("Conversiones dólar linked no disponibles (%s); uso copia guardada", exc)
    try:
        return licitaciones.neto_total(config.LICIT_DL_VENTANA)
    except Exception as exc:  # noqa: BLE001
        log.warning("Licitaciones del Tesoro: sin datos para el financiamiento neto (%s)", exc)
        return pd.Series(dtype=float)


FACTORES_RESERVAS = {"compras": "compras_bcra", "organismos": "reservas_organismos", "tesoro": "reservas_sector_publico",
                     "encajes": "reservas_encajes", "otros": "reservas_otros"}


def reservas_por_origen(daily: dict, desde: str = "2010-01-01") -> list[dict]:
    """Variación mensual de las reservas brutas por origen (factores del BCRA),
    en millones de USD: compras de divisas, organismos internacionales, Tesoro
    y resto del sector público, encajes y otros (incluye valuación). El mes en
    curso va marcado como parcial."""
    cols = {k: daily.get(v) for k, v in FACTORES_RESERVAS.items()}
    cols = {k: s for k, s in cols.items() if s is not None and not s.dropna().empty}
    if len(cols) < len(FACTORES_RESERVAS):
        return []
    df = pd.DataFrame(cols)
    df = df[df.index >= desde].dropna(how="all")
    if df.empty:
        return []
    ultimo = df.index.max()
    m = df.resample("ME").sum(min_count=1)
    out = []
    for fin, r in m.iterrows():
        fila = {"fecha": f"{fin:%Y-%m}", **{k: _clean(round(v, 1)) if pd.notna(v) else None for k, v in r.items()}}
        fila["total"] = _clean(round(float(r.sum()), 1))
        if fin.to_period("M") == ultimo.to_period("M"):
            fila["parcial_al"] = f"{ultimo:%Y-%m-%d}"
        out.append(fila)
    return out


def load_licitaciones_dl(offline: bool) -> list[dict]:
    """Totales por licitación (ofrecido y adjudicado en dólar linked), para el
    gráfico del tablero. La descarga la hace licitaciones_neto."""
    g = licitaciones.por_licitacion()
    return [{"fecha": r["fecha"], "ofertado_usd": _clean(r["ofertado_usd"]), "adjudicado_usd": _clean(r["adjudicado_usd"]),
             "duales_usd": _clean(r["duales_usd"]), "instrumentos": r["instrumentos"]} for r in g.to_dict("records")]


POSICION_BCRA_CACHE = "posicion_futuros_bcra"
FMI_PROGRAMA_CACHE = "fmi_programa_2025"


def _meses_planilla(hoy: pd.Timestamp) -> list[str]:
    """Meses cerrados desde BCRA_PLANILLA_DESDE hasta el anterior a `hoy`."""
    fin = (hoy.to_period("M") - 1)
    return [str(p) for p in pd.period_range(config.BCRA_PLANILLA_DESDE, fin, freq="M")]


def load_fmi_programa(offline: bool) -> pd.DataFrame:
    """Monto girado del programa con el FMI de abril de 2025 a cada fin de mes,
    en millones de USD. Se baja sólo lo que falta (un mes cerrado no cambia)."""
    path = config.SERIES_DIR / f"{FMI_PROGRAMA_CACHE}.csv"
    cached = pd.read_csv(path, dtype={"fecha": str}) if path.exists() else pd.DataFrame()
    if offline:
        return cached
    tengo = set(cached["fecha"]) if not cached.empty else set()
    hoy = pd.Timestamp(datetime.now(timezone.utc).date())
    nuevos = []
    for mes in pd.period_range("2025-04", hoy.to_period("M") - 1, freq="M"):
        if str(mes) in tengo:
            continue
        try:
            fila = sources.fmi_programa_girado(mes.end_time.strftime("%Y-%m-%d"))
        except Exception as exc:  # noqa: BLE001
            log.warning("FMI, programa %s: %s", mes, exc)
            break
        # Desde abril de 2025 siempre hay algo girado: un cero es que no se leyó.
        if fila is None or not fila.get("girado_deg_millones"):
            log.warning("FMI, programa %s: no se leyó el monto girado o el tipo de cambio del DEG", mes)
            break
        nuevos.append(fila)
    if nuevos:
        cached = pd.concat([cached, pd.DataFrame(nuevos)]).drop_duplicates("fecha", keep="last").sort_values("fecha")
        config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
        cached.to_csv(path, index=False)
        log.info("FMI, programa 2025: %d meses nuevos", len(nuevos))
    return cached


def load_posicion_bcra(offline: bool) -> pd.DataFrame:
    """Posición del BCRA en futuros de dólar (planilla mensual de reservas).

    Se baja sólo lo que falta: la primera corrida recorre toda la historia y
    las siguientes, el mes nuevo. Los meses sin PDF se reintentan mientras
    sean recientes; los huecos viejos quedan anotados y no se vuelven a pedir.
    """
    path = config.SERIES_DIR / f"{POSICION_BCRA_CACHE}.csv"
    cached = pd.read_csv(path, dtype={"fecha": str}) if path.exists() else pd.DataFrame()
    if offline:
        return cached
    meta = _downloads_meta()
    no_disponibles = set(meta.get(f"{POSICION_BCRA_CACHE}_no_disponibles", []))
    # Las reservas brutas y los pasivos de corto plazo se agregaron después: si
    # el cache no los tiene, se vuelve a bajar toda la historia una vez.
    tengo = set(cached["fecha"]) if not cached.empty and "pasivos_cp_bcra_usd_millones" in cached else set()
    hoy = pd.Timestamp(datetime.now(timezone.utc).date())
    meses = _meses_planilla(hoy)
    recientes = set(meses[-config.BCRA_PLANILLA_REINTENTAR_MESES:])
    pendientes = [m for m in meses if m not in tengo and (m not in no_disponibles or m in recientes)]
    nuevos, errores = [], 0
    for mes in pendientes:
        try:
            fila = sources.bcra_planilla_reservas(mes)
        except Exception as exc:  # noqa: BLE001
            log.warning("planilla de reservas %s: %s", mes, exc)
            errores += 1
            if errores >= 5:  # el BCRA está caído: se sigue en la próxima corrida
                break
            continue
        if fila is None:
            if mes not in recientes:
                no_disponibles.add(mes)
            continue
        nuevos.append(fila)
    if nuevos:
        data = pd.concat([cached, pd.DataFrame(nuevos)]).drop_duplicates("fecha", keep="last")
        data = data.sort_values("fecha")
        config.SERIES_DIR.mkdir(parents=True, exist_ok=True)
        data.to_csv(path, index=False)
        log.info("BCRA planilla de reservas: %d meses nuevos (%d en total)", len(nuevos), len(data))
        cached = data
    meta = _downloads_meta()
    meta[f"{POSICION_BCRA_CACHE}_no_disponibles"] = sorted(no_disponibles)
    _save_downloads_meta(meta)
    return cached


def combinar_fuentes(key: str, amb: pd.Series | None, ad: pd.Series | None, calendario,
                     ambito_ok: bool = True) -> pd.Series:
    """Ámbito primero y ArgentinaDatos para los días que le faltan, en días
    hábiles y (en el MEP y el CCL) sin valores trabados. Si Ámbito respondió,
    ArgentinaDatos no agrega días posteriores a su último dato: los fecha a
    veces con el día siguiente o con precios de mitad de rueda."""
    rep = key in config.SERIES_SIN_REPETIDOS
    amb = sources.limpiar_diaria(amb if amb is not None else pd.Series(dtype=float), calendario, rep)
    ad = sources.limpiar_diaria(ad if ad is not None else pd.Series(dtype=float), calendario, rep)
    if ambito_ok and not amb.empty:
        ad = ad[ad.index <= amb.index.max()]
    out = amb.combine_first(ad).rename(key)
    if key == "usd_ccl" and calendario is not None and len(calendario):
        out = correr_atraso(out, calendario, pd.Timestamp(config.CCL_ATRASO_HASTA))
    if key == "usd_ccl" and not out.empty:
        out = out[~out.index.isin(feriados_eeuu(out.index.min(), out.index.max()))
                  | (out.index <= pd.Timestamp(config.CCL_ATRASO_HASTA))]
    return out


def feriados_eeuu(desde, hasta) -> pd.DatetimeIndex:
    """Días sin rueda en Nueva York. El CCL de esos días sale de muy pocas
    operaciones locales y suele saltar y volver al día siguiente (Thanksgiving
    2026: +3,1% y −4,4%); se toma como sin dato."""
    from pandas.tseries.holiday import (AbstractHolidayCalendar, GoodFriday, USLaborDay,
                                        USMartinLutherKingJr, USMemorialDay, USPresidentsDay,
                                        USThanksgivingDay, Holiday, nearest_workday)

    class NuevaYork(AbstractHolidayCalendar):
        rules = [Holiday("Año nuevo", month=1, day=1, observance=nearest_workday),
                 USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
                 Holiday("Juneteenth", month=6, day=19, start_date="2022-01-01", observance=nearest_workday),
                 Holiday("Independencia", month=7, day=4, observance=nearest_workday),
                 USLaborDay, USThanksgivingDay,
                 Holiday("Navidad", month=12, day=25, observance=nearest_workday)]

    return NuevaYork().holidays(desde, hasta)


def correr_atraso(s: pd.Series, calendario, hasta: pd.Timestamp) -> pd.Series:
    """Pasa cada dato hasta `hasta` al día hábil anterior del calendario."""
    viejo = s[s.index <= hasta]
    cal = pd.DatetimeIndex(calendario).sort_values()
    pos = cal.searchsorted(viejo.index) - 1
    ok = pos >= 0
    corrido = pd.Series(viejo.to_numpy()[ok], index=cal[pos[ok]])
    corrido = corrido[~corrido.index.duplicated(keep="last")]
    return pd.concat([corrido, s[s.index > hasta]]).sort_index().rename(s.name)


def fetch_all(offline: bool) -> tuple[dict[str, pd.Series], dict[str, str]]:
    series: dict[str, pd.Series] = {}
    status: dict[str, str] = {}

    keys = list(config.BCRA_VARIABLES) + list(config.ARGENTINADATOS_DOLARES) + ["riesgo_pais"]
    if offline:
        for key in keys:
            series[key] = load_cached(key)
            status[key] = "offline"
        cal = series.get("tc_a3500")
        cal = cal.dropna().index if cal is not None else None
        for key in config.AMBITO_SERIES:
            amb, ad = load_cached(f"ambito_{key}"), load_cached(f"argdatos_{key}")
            if not amb.empty or not ad.empty:
                series[key] = combinar_fuentes(key, amb, ad, cal)
        return series, status

    # BCRA
    try:
        base, catalog = sources.bcra_catalog()
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        catalog.to_csv(config.DATA_DIR / "bcra_catalogo.csv", index=False)
        ids = sources.resolve_bcra_ids(catalog)
    except Exception as exc:  # noqa: BLE001
        log.warning("BCRA no disponible: %s", exc)
        base, ids = None, {}
    for key in config.BCRA_VARIABLES:
        if base and key in ids:
            desde = incremental_start(key, config.START_DATE)
            series[key], status[key] = refresh(
                key, lambda k=key, d=desde: sources.bcra_series(base, ids[k], k, start=d)
            )
            if status[key] == "ok":
                mark_downloaded(key, config.START_DATE)
        elif base:
            series[key], status[key] = load_cached(key), "n/d: variable no encontrada en el catálogo"
        else:
            series[key], status[key] = load_cached(key), "error: API del BCRA no disponible"

    # ArgentinaDatos (respaldo de Ámbito para el MEP, el CCL, el blue y el
    # riesgo país; única fuente del oficial minorista y el mayorista).
    ad: dict[str, pd.Series] = {}
    for key, spec in config.ARGENTINADATOS_DOLARES.items():
        cache = f"argdatos_{key}" if key in config.AMBITO_SERIES else key
        ad[key], status[key] = refresh(cache, lambda k=key, c=spec["casa"]: sources.argentinadatos_dolar(c, k))
    ad["riesgo_pais"], status["riesgo_pais"] = refresh("argdatos_riesgo_pais", sources.argentinadatos_riesgo_pais)
    for key, s in ad.items():
        if key not in config.AMBITO_SERIES:
            series[key] = s

    # Ámbito, fuente principal. Cada serie queda en días hábiles (calendario
    # del A3500 del BCRA) y, en el MEP y el CCL, sin valores trabados.
    calendario = series.get("tc_a3500")
    calendario = calendario.dropna().index if calendario is not None else None
    for key, spec in config.AMBITO_SERIES.items():
        cache = f"ambito_{key}"
        desde = incremental_start(cache, spec["desde"])
        amb, st = refresh(cache, lambda r=spec["ruta"], k=key, d=desde: sources.ambito_historico(r, k, d))
        if st == "ok":
            mark_downloaded(cache, spec["desde"])
        combinada = combinar_fuentes(key, amb, ad.get(key), calendario, ambito_ok=(st == "ok"))
        save_series(key, combinada)
        series[key] = combinada
        if st == "ok":
            status[key] = "ok"
        elif status.get(key) == "ok":
            status[key] = "ok (sólo ArgentinaDatos; Ámbito no respondió)"
        else:
            status[key] = f"error: Ámbito ({st}) y ArgentinaDatos ({status.get(key)})"
    return series, status


# ---------------------------------------------------------------------------
# Publicación
# ---------------------------------------------------------------------------

SERIES_META = {
    "ipd": ("Índice de Dolarización", "desvíos estándar", "ID"),
    "tc_oficial_ref": ("Tipo de cambio oficial mayorista (A3500)", "$ por USD", "BCRA"),
    "cer": ("CER (sigue a la inflación)", "índice", "BCRA"),
    "usd_ccl": ("Dólar contado con liquidación", "$ por USD", "Ámbito (respaldo: ArgentinaDatos)"),
    "usd_mep": ("Dólar MEP", "$ por USD", "Ámbito (respaldo: ArgentinaDatos)"),
    "usd_blue": ("Dólar blue", "$ por USD", "Ámbito (respaldo: ArgentinaDatos)"),
    "brecha_ccl": ("Brecha CCL / oficial", "%", "Cálculo propio"),
    "brecha_mep": ("Brecha MEP / oficial", "%", "Cálculo propio"),
    "canje": ("Canje (CCL / MEP)", "%", "Cálculo propio"),
    "vol_oficial": ("Volatilidad del oficial (20 días, anualizada)", "%", "Cálculo propio"),
    "vol_ccl": ("Volatilidad del CCL (20 días, anualizada)", "%", "Cálculo propio"),
    "riesgo_pais": ("Riesgo país", "pb", "Ámbito (JP Morgan EMBI; respaldo: ArgentinaDatos)"),
    "reservas": ("Reservas internacionales brutas", "millones de USD", "BCRA"),
    "tasa": ("Tasa BADLAR bancos privados", "% n.a.", "BCRA"),
    "licit_dl": ("Financiamiento neto en dólar linked y duales (adjudicado menos vencimientos, 30 días)", "millones de USD",
                 "Secretaría de Finanzas"),
    "depositos_usd": ("Depósitos en dólares", "millones de USD", "BCRA"),
    "deval_implicita": ("Devaluación implícita en futuros a 90 días", "% TNA", "A3 Mercados"),
    "deval_implicita_mensual": ("Devaluación mensual implícita en futuros (90 días)", "% mensual", "A3 Mercados"),
    "futuros_interes_abierto": ("Posición abierta en futuros de dólar", "contratos (USD 1.000 c/u)", "A3 Mercados"),
    "reservas_netas": ("Reservas netas (brutas menos pasivos del BCRA a menos de un año)", "millones de USD (fin de mes)",
                       "BCRA, planilla de reservas (formato FMI)"),
    "reservas_netas_sin_fmi": ("Reservas netas sin los giros del programa con el FMI de 2025", "millones de USD (fin de mes)",
                               "BCRA y FMI"),
    "posicion_bcra": ("Posición vendida neta del BCRA en futuros de dólar", "millones de USD (fin de mes)",
                      "BCRA, Planilla de Reservas Internacionales y Liquidez en Moneda Extranjera"),
}


def _clean(v):
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return round(f, 4) if math.isfinite(f) else None


def _pairs(s: pd.Series) -> list[list]:
    s = s.dropna()
    return [[d.strftime("%Y-%m-%d"), _clean(v)] for d, v in s.items()]


def _last(s: pd.Series, lag_days: int = 0):
    s = s.dropna()
    if s.empty:
        return None, None
    if lag_days:
        target = s.index[-1] - pd.Timedelta(days=lag_days)
        s = s[s.index <= target]
        if s.empty:
            return None, None
    return s.index[-1].strftime("%Y-%m-%d"), _clean(s.iloc[-1])


def _bloque_meta(b: str, blocks_cfg: dict, ipd: dict) -> dict:
    """Un subíndice: su serie en desvíos, su propia escala de -10 a +10 y sus puntos
    en el índice (suma de los aportes de sus componentes), hoy y 7 y 30 días antes."""
    cols = [c for c in blocks_cfg[b]["components"] if c in ipd["aportes"]]
    pts = ipd["aportes"][cols].sum(axis=1, min_count=1) if cols else pd.Series(dtype=float)
    ind = ipd.get("indices_bloque", pd.DataFrame()).get(b)
    peso = ipd.get("pesos_bloques", {}).get(b, blocks_cfg[b]["weight"])
    out = {"label": blocks_cfg[b]["label"], "weight": _clean(peso), "data": _pairs(ipd["blocks"][b])}
    if ind is not None:
        out.update({"indice": _pairs(ind), "indice_last": _last(ind)[1], "indice_7d": _last(ind, 7)[1], "indice_30d": _last(ind, 30)[1]})
    if not pts.dropna().empty:
        out.update({"puntos": _last(pts)[1], "puntos_7d": _last(pts, 7)[1], "puntos_30d": _last(pts, 30)[1]})
    return out


def build_payload(panel: pd.DataFrame, ipd: dict, compras: pd.DataFrame,
                  fetch_status: dict[str, str],
                  raw: dict[str, pd.Series] | None = None, *,
                  series_meta: dict | None = None, blocks_cfg: dict | None = None,
                  events: list | None = None, pais: dict | None = None,
                  flujos: pd.DataFrame | None = None) -> dict:
    """Arma el JSON del tablero. Los parámetros con nombre permiten reusarlo
    para otros países (por defecto, Argentina)."""
    raw = raw or {}
    series_meta = series_meta or SERIES_META
    blocks_cfg = blocks_cfg or config.IPD_BLOCKS
    events = config.EVENTS if events is None else events
    pais = pais or {"codigo": "ar", "nombre": "Argentina", "publicar_desde": config.IPD_PUBLICAR_DESDE}
    series_out = {}
    for key, (label, unit, source) in series_meta.items():
        # Las series descargadas se publican sin el relleno del panel, para que
        # la fecha del último dato sea la real.
        if key == "ipd":
            s = ipd["ipd"]
        elif key in raw:
            s = raw[key][raw[key].index >= panel.index.min()]
        else:
            s = panel.get(key)
        if s is None or s.dropna().empty:
            continue
        d_last, v_last = _last(s)
        _, v_week = _last(s, 7)
        _, v_month = _last(s, 30)
        series_out[key] = {
            "label": label, "unit": unit, "source": source,
            "last_date": d_last, "last": v_last, "prev_7d": v_week, "prev_30d": v_month,
            "data": _pairs(s),
        }

    components_meta = []
    for bkey, block in blocks_cfg.items():
        for ckey, spec in block["components"].items():
            z = ipd["components"].get(ckey)
            d, v = _last(z) if z is not None else (None, None)
            w_bloque = ipd["pesos"].get(bkey, {}).get(ckey)
            pts = ipd["aportes"].get(ckey)
            _, pts_last = _last(pts) if pts is not None else (None, None)
            pts_7d = _last(pts, 7)[1] if pts is not None else None
            pts_30d = _last(pts, 30)[1] if pts is not None else None
            components_meta.append({
                "key": ckey, "block": bkey, "label": spec["label"],
                "transform": spec["transform"],
                "weight": _clean(w_bloque),
                "weight_ipd": _clean(w_bloque * ipd.get("pesos_bloques", {}).get(bkey, block["weight"])) if w_bloque is not None else None,
                "last_date": d, "z": v, "puntos": pts_last, "puntos_7d": pts_7d, "puntos_30d": pts_30d,
                "data": _pairs(z) if z is not None else [],
            })

    d_ipd, v_ipd = _last(ipd["ipd"])
    _, pct = _last(ipd["percentil"])
    d_ind, v_ind = _last(ipd["indice"])
    st_key, st_label = indicators.status_for(v_ind)
    # Dato del día: dónde quedaría el índice si los datos de hoy se repitieran
    # todo el período del promedio (el IPD de hoy, sin promediar, en la misma
    # escala). Es una señal de hacia dónde tira, no un pronóstico.
    sig = ipd["indice_sigma"]
    v_dia = (_clean(config.escala_indice(0.5 * (1 + math.erf(v_ipd / sig / math.sqrt(2)))))
             if v_ipd is not None and sig and np.isfinite(sig) else None)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pais": pais,
        "config": {
            "ponderacion": config.IPD_PONDERACION,
            "pca": {b: {"varianza_explicada": _clean(v["varianza_explicada"])}
                    for b, v in ipd["pesos_info"].items()},
            "horizon": config.IPD_HORIZON,
            "flujos_vida_media": config.IPD_FLUJOS_VIDA_MEDIA,
            "zscore_window": config.IPD_ZSCORE_WINDOW,
            "percentile_window": config.IPD_PERCENTILE_WINDOW,
            "indice_suavizado": config.INDICE_SUAVIZADO,
            "indice_sigma": _clean(ipd["indice_sigma"]),
            "tramos": [{"from": lo, "to": min(hi, config.INDICE_MAX), "key": k, "label": l}
                       for lo, hi, k, l in config.INDICE_TRAMOS],
        },
        "headline": {
            "date": d_ipd, "ipd": v_ipd, "percentile": pct,
            "indice": v_ind, "indice_7d": _last(ipd["indice"], 7)[1], "indice_30d": _last(ipd["indice"], 30)[1],
            "indice_dia": v_dia,
            "status": st_key, "status_label": st_label,
            "ipd_7d": _last(ipd["ipd"], 7)[1], "ipd_30d": _last(ipd["ipd"], 30)[1],
        },
        "ipd": {
            "data": _pairs(ipd["ipd"]),
            "percentile": _pairs(ipd["percentil"]),
            "indice": _pairs(ipd["indice"]),
            "n_components": _pairs(ipd["n_componentes"]),
            "n_components_total": sum(len(b["components"]) for b in blocks_cfg.values()),
            "blocks": {b: _bloque_meta(b, blocks_cfg, ipd) for b in ipd["blocks"].columns},
            "components": components_meta,
        },
        "series": series_out,
        "monthly": {
            "compras_personas_humanas": [
                {k: (v.strftime("%Y-%m") if isinstance(v, pd.Timestamp) else
                     (_clean(v) if not isinstance(v, str) else v))
                 for k, v in row.items()}
                for row in compras.to_dict("records")
            ] if compras is not None and not compras.empty else [],
            "flujos_financieros": [
                {k: (v if isinstance(v, str) else _clean(v)) for k, v in row.items()}
                for row in flujos.to_dict("records")
            ] if flujos is not None and not flujos.empty else [],
        },
        "events": events,
        "sources_status": fetch_status,
    }


def calendario_local(index: pd.DatetimeIndex, daily: dict) -> pd.DatetimeIndex:
    """Saca los feriados locales del calendario. Hasta donde llega el A3500 del
    BCRA (sólo se publica en días hábiles), el calendario es el suyo. Después
    de su último dato (el A3500 del día sale tarde), un día cuenta sólo si
    tuvo mercado local: dato del MEP o del CCL. Sin esto, en un feriado el
    riesgo país y el oficial de respaldo, que traen dato igual, armaban un
    día hábil con los valores del anterior."""
    a3500 = daily.get("tc_a3500")
    if not getattr(config, "CALENDARIO_BCRA", True) or a3500 is None or a3500.dropna().empty:
        return index
    cal = a3500.dropna().index
    index = index[(index < cal.min()) | (index > cal.max()) | index.isin(cal)]
    mercado = pd.DatetimeIndex([])
    for key in ("usd_mep", "usd_ccl"):
        s = daily.get(key)
        if s is not None and not s.dropna().empty:
            mercado = mercado.union(s.dropna().index)
    if mercado.empty:
        return index
    return index[(index <= cal.max()) | index.isin(mercado)]


def run(offline: bool = False) -> dict:
    raw, status = fetch_all(offline)
    daily = {k: v for k, v in raw.items() if v is not None and not v.empty}
    if not daily:
        raise SystemExit("No hay ninguna serie disponible (ni descargada ni guardada).")
    index = indicators.business_days(daily)
    # Feriados afuera: hasta donde llega el A3500 del BCRA (sólo se publica en
    # días hábiles), el calendario es el suyo. Otras series (riesgo país,
    # reservas) traen dato en feriados locales y los colaban como días hábiles.
    index = calendario_local(index, daily)
    panel = indicators.align(daily, index)

    futuros = load_futures(offline)
    compras = indicators.monthly_fx_purchases(load_compras_personas_humanas(offline))
    posicion_bcra = load_posicion_bcra(offline)
    panel = indicators.derived_series(panel, futuros, compras, posicion_bcra)
    panel["licit_dl"] = licitaciones_neto(offline).reindex(panel.index)
    ipd = indicators.compute_ipd(panel)

    # La posición del BCRA se publica con su fecha real (fin de mes), no con
    # la de entrada al índice.
    publicar = {**daily, "posicion_bcra": indicators.posicion_bcra_mensual(posicion_bcra),
                **indicators.reservas_netas_mensual(posicion_bcra, load_fmi_programa(offline))}
    payload = build_payload(panel, ipd, compras, status, publicar, flujos=load_flujos_financieros())
    payload["monthly"]["licitaciones_dl"] = load_licitaciones_dl(offline)
    payload["monthly"]["licitaciones_mes"] = [{k: (v if k == "mes" else _clean(v)) for k, v in r.items()}
                                              for r in licitaciones.flujo_mensual().to_dict("records")]
    payload["monthly"]["reservas_factores"] = reservas_por_origen(daily)

    # Panel diario completo, útil para análisis en Excel / R / Stata.
    out_panel = panel.copy()
    out_panel["ipd"] = ipd["ipd"]
    out_panel["indice_0_100"] = ipd["indice"]
    out_panel["ipd_percentil"] = ipd["percentil"]
    out_panel["ipd_n_componentes"] = ipd["n_componentes"]
    for b in ipd["blocks"].columns:
        out_panel[f"ipd_bloque_{b}"] = ipd["blocks"][b]
        out_panel[f"indice_bloque_{b}"] = ipd["indices_bloque"][b]
    for c in ipd["components"].columns:
        out_panel[f"z_{c}"] = ipd["components"][c]
    for c in ipd["aportes"].columns:
        out_panel[f"pts_{c}"] = ipd["aportes"][c]
    for c, a in ipd.get("acumulados", {}).items():
        out_panel[f"noticia_{c}"] = a["noticia"]
        out_panel[f"escala_{c}"] = a["escala"]
    out_panel.to_csv(config.DATA_DIR / "panel_diario.csv", date_format="%Y-%m-%d", float_format="%.6g")

    # Aporte de cada componente a la suba o a la baja del índice en la última
    # semana (contra 7 días antes), con el mismo cálculo que el reporte.
    fecha = ipd["indice"].dropna().index[-1]
    meta = {c["key"]: c for c in payload["ipd"]["components"]}
    cambio = indicators.cambio_por_componente(out_panel, fecha, [k for k in meta if f"pts_{k}" in out_panel])
    for c in payload["ipd"]["components"]:
        c["cambio_semana"] = _clean(cambio.get(c["key"]))
    # Qué mide cada componente (para la ayuda del tablero) y las claves de la semana.
    from .report import APENDICE_AR
    for c in payload["ipd"]["components"]:
        if c["key"] in APENDICE_AR:
            c["ayuda"] = APENDICE_AR[c["key"]][0]
    payload["claves"] = claves_de_la_semana(out_panel, ipd, payload)
    config.OUTPUT_JSON.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    h = payload["headline"]
    log.info("IPD %s = %s | índice = %s (%s)", h["date"], h["ipd"], h["indice"], h["status_label"])
    return payload


def claves_de_la_semana(p: pd.DataFrame, ipd: dict, payload: dict) -> dict:
    """Claves de la última semana cerrada: del lunes al viernes, contra el
    viernes anterior (si el viernes fue feriado, el último dato de la semana)."""
    from .report import racconto

    fechas = ipd["indice"].dropna().index
    viernes = fechas[-1] - pd.Timedelta(days=(fechas[-1].weekday() - 4) % 7)
    hasta = indicators._ultimo_hasta
    meta = {c["key"]: c for c in payload["ipd"]["components"]}
    comps = [k for k in meta if f"pts_{k}" in p]
    semana = {
        "i1": _clean(hasta(p["indice_0_100"], viernes)),
        "i0": _clean(hasta(p["indice_0_100"], viernes - pd.Timedelta(days=7))),
        "componentes": {k: _clean(v) for k, v in indicators.cambio_por_componente(p, viernes, comps).items()},
        "bloques": {b: {"label": spec["label"],
                        "v1": _clean(hasta(p[f"indice_bloque_{b}"], viernes)),
                        "v0": _clean(hasta(p[f"indice_bloque_{b}"], viernes - pd.Timedelta(days=7)))}
                    for b, spec in config.IPD_BLOCKS.items() if f"indice_bloque_{b}" in p},
    }
    return claves.generar(f"{viernes:%Y-%m-%d}", semana, texto=racconto(viernes))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="no descargar; usar series guardadas")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(offline=args.offline)


if __name__ == "__main__":
    main()
