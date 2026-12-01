# Termómetro cambiario (Argentina)

Tablero diario de Fundar para seguir la presión cambiaria y la dolarización
de portafolios en Argentina. Su eje es el **Índice de Dolarización (ID)**, una
adaptación del *Exchange Market Pressure Index* a la economía bimonetaria
argentina. Cada semana, las claves de la semana salen también por mail.

> **Datos sujetos a revisión.** Las fuentes oficiales y de mercado corrigen sus
> datos con el tiempo y el índice se recalcula con toda la historia en cada
> actualización, así que los valores pasados pueden cambiar (en general, una o dos
> décimas de grado; más cuando se corrige un error en una fuente o en cómo se lee).
Los módulos de Perú, Uruguay, Brasil, Chile, Colombia y el núcleo comparable
siguen en el código (el monitor de dolarización financiera usa algunas de sus
piezas), pero no se muestran en el tablero.

```
.
├── index.html              ← tablero (estático, lee data/monitor.json)
├── monitor/
│   ├── config.py           ← fuentes, componentes, pesos, umbrales, eventos
│   ├── sources.py          ← descarga (BCRA, Ámbito, ArgentinaDatos, A3 Mercados)
│   ├── indicators.py       ← series derivadas e ID
│   ├── build.py            ← orquestador de Argentina: python -m monitor.build
│   ├── peru.py … colombia.py, comparado.py ← otros países (sin uso en el tablero)
│   ├── comun.py            ← piezas comunes a los países
│   ├── licitaciones.py     ← licitaciones dólar linked del Tesoro
│   ├── claves.py           ← claves de la semana (automáticas o escritas a mano)
│   ├── enviar.py           ← mail semanal: python -m monitor.enviar
│   ├── artefacto.py        ← versión del tablero para claude.ai
│   ├── prom5.py, dia.py    ← versiones paralelas (promedio de 5 días, dato del día)
│   └── report.py           ← textos de la metodología y del racconto (el PDF ya no se envía)
├── data/
│   ├── monitor.json        ← lo que consume el tablero (generado)
│   ├── panel_diario.csv    ← panel diario completo, para Excel/R/Stata (generado)
│   ├── bcra_catalogo.csv   ← catálogo de variables del BCRA (generado)
│   ├── series/*.csv        ← historia cruda de cada serie (generado)
│   ├── pe/ uy/ br/ cl/ co/ ← datos históricos de otros países (ya no se actualizan)
│   └── comparado.json      ← núcleo comparable (ya no se actualiza)
├── reportes/
│   ├── claves/             ← claves y bajada de cada semana (AAAA-MM-DD.md, opcional)
│   └── textos/             ← texto «La semana» (AAAA-MM-DD.md, opcional)
└── tests/
```

## Cómo se actualiza

El workflow `.github/workflows/actualizar.yml` corre los días hábiles a
las 19:17 y 22:47 (hora argentina). En cada corrida:

1. Descarga las series.
2. Recalcula el ID.
3. Commitea `data/`.

Si una fuente falla, se usa la última copia guardada y el tablero marca la
fuente con ✕. También se puede correr a mano desde *Actions → Run workflow*.

El tablero se publica con **GitHub Pages** (Settings → Pages → Deploy from
branch `main`, carpeta `/`) en
<https://elibman36.github.io/dolarizacion/>.

Para correrlo localmente:

```bash
pip install -r requirements-dev.txt
python -m pytest -q
python -m monitor.build             # descarga y recalcula
python -m monitor.build --offline   # recalcula con lo ya guardado
python -m http.server               # y abrir http://localhost:8000
```

## Claves de la semana y mail semanal

El tablero abre con las claves de la última semana cerrada (de lunes a
viernes, contra el viernes anterior): quedan fijas hasta el viernes
siguiente aunque el resto del tablero cambie todos los días. Por defecto se
escriben solas con los datos. Para escribirlas a mano, crear
`reportes/claves/AAAA-MM-DD.md` con la fecha del viernes (ver
`reportes/claves/PLANTILLA.md`): los párrafos sin negrita del principio son la
bajada del mail y cada párrafo que empieza en negrita es una clave. El texto
«La semana», si lo hay, va en `reportes/textos/AAAA-MM-DD.md`.

El mail (`monitor/enviar.py`) sale de `data/monitor.json`: el índice y los
tres subíndices al cierre del viernes, las claves, el texto de la semana, un
gráfico del último año y un enlace al tablero, sin adjuntos y con los
destinatarios en copia oculta. Necesita tres secretos del repositorio
(*Settings → Secrets and variables → Actions*): `SMTP_USER`, `SMTP_PASSWORD`
(contraseña de aplicación de Google) y `REPORTE_PARA`. Para mandarlo:
*Actions → Enviar las claves por email → Run workflow* (se puede poner otra
lista de destinatarios). Localmente, `python -m monitor.enviar --dry-run`
arma el mail sin enviarlo.

## Variables y fuentes

Los datos están sujetos a revisión: las fuentes corrigen valores y el índice se
recalcula con toda la historia en cada corrida, así que los valores pasados pueden
cambiar (en general, una o dos décimas de grado; más cuando se corrige un error en una
fuente o en cómo se lee).

El MEP, el CCL, el blue y el riesgo país salen de Ámbito, que fecha cada dato
por la rueda en que se operó; ArgentinaDatos completa los días que Ámbito no
trae. Las series quedan en días hábiles (calendario del A3500 del BCRA) y, en
el MEP y el CCL, un valor idéntico al del día anterior cuenta como sin dato
(fuente trabada).

| Variable | Desde | Frecuencia | Fuente | Carga |
|---|---|---|---|---|
| Reservas internacionales brutas | 1996 | diaria | BCRA, API de Estadísticas v4 | automática |
| Tasa BADLAR privados (TAMAR como respaldo) | 1999 | diaria | BCRA | automática |
| Tipo de cambio mayorista A3500 | 2002 | diaria | BCRA | automática |
| CER (para descontar la inflación) | 2002 | diaria | BCRA | automática |
| Depósitos en dólares del sector privado | 2002 | diaria | BCRA | automática |
| Riesgo país (EMBI) | 1999 | diaria | Ámbito (respaldo: [ArgentinaDatos](https://argentinadatos.com)) | automática |
| Dólar oficial y mayorista | 2011 | diaria | ArgentinaDatos | automática |
| Dólar blue | 2011 | diaria | Ámbito (respaldo: ArgentinaDatos) | automática |
| Dólar CCL | 2013 | diaria | Ámbito (respaldo: ArgentinaDatos) | automática |
| Dólar MEP | 2018 | diaria | Ámbito desde 2020 (antes, ArgentinaDatos) | automática |
| Brechas CCL, MEP y blue | 2011 | diaria | cálculo propio (CCL; antes de 2013, blue) | derivada |
| Futuros de dólar: devaluación implícita e interés abierto | 2020 | diaria | A3 Mercados (API pública de precios de cierre) | automática |
| Posición del BCRA en futuros de dólar (ítem IV.1.b) | 2003 | mensual (fin de mes) | BCRA, Planilla de Reservas Internacionales y Liquidez en Moneda Extranjera (PDF, formato FMI) | automática |
| Compras de USD de personas humanas | 2003 | mensual | BCRA, anexo del Informe de Evolución del Mercado de Cambios | automática (semanal) |

**Historia.** El ID se publica desde 2003 (`IPD_PUBLICAR_DESDE`). Las series
se descargan desde 1996, pero 1996–2002 sólo sirve como ventana de referencia:
con la convertibilidad el tipo de cambio no se movía, la BADLAR oscilaba 20–45
puntos por semana y se desplomó con el corralito, y hay huecos en los datos.
Desde 2003 hay 7 de los 9 componentes; la brecha se suma en 2011 y los futuros
en 2020. El panel diario incluye la columna `ipd_n_componentes`.

Todas las fuentes son automáticas: no hay datos que cargar a mano.

**IDs del BCRA.** Las variables se buscan con una expresión regular sobre su
descripción. Después de la primera corrida conviene revisar
`data/bcra_catalogo.csv` y fijar los IDs en `BCRA_VARIABLES` para que no cambien
de forma silenciosa. Si el certificado del BCRA falla en CI, existe la opción
`BCRA_SSL_VERIFY=0`. Esa variable sólo afecta a las llamadas al BCRA.

## Metodología del ID

Se parte del EMP de Girton y Roper (1977) y Eichengreen, Rose y Wyplosz (1996):
*EMP = Δe/σₑ − Δr/σᵣ + Δi/σᵢ*. La versión argentina tiene tres subíndices,
ponderados por componentes principales (a diciembre de 2026, 37%, 33% y 30%; se recalculan en cada corrida):

| Subíndice | Componente | Transformación | Signo |
|---|---|---|---|
| Presión cambiaria | Tipo de cambio A3500 descontada la inflación (÷ CER) | Δlog 5 días | + |
| | Volatilidad del oficial | desvío de variaciones diarias, 20 días, anualizado | + |
| | Reservas brutas | Δlog 5 días | − |
| | Tasa BADLAR | Δ 5 días | + |
| | Brecha MEP / oficial | nivel (antes de 2018, brecha CCL; antes de 2013, blue) | + |
| Dolarización de portafolios | Devaluación implícita en futuros | nivel (TNA a 90 días) | + |
| | Futuros de dólar vendidos por el BCRA (neto) | Δ 21 días de la posición vendida neta (una posición comprada cuenta como 0); entra 35 días después de cada fin de mes | + |
| | Depósitos en USD del sector privado | Δlog 5 días | − |
| | Compras netas de USD de personas humanas (FAE) | desvío respecto de su promedio de 12 meses; entra 30 días después del cierre de cada mes | + |
| Extranjerización de portafolios | Canje (CCL / MEP) | nivel | + |
| | Volatilidad del CCL | desvío de variaciones diarias, 20 días, anualizado | + |
| | Riesgo país | Δ 5 días | + |

El cálculo sigue estos pasos:

1. **Estandarización.** Cada componente se estandariza contra los últimos 504
   días hábiles (unos 2 años) con mediana y MAD (desvío absoluto mediano ×
   1,4826), recortado a ±4. Equivale a ponderar por la inversa de la
   dispersión, como en el EMP clásico, pero sin que un episodio extremo (la
   devaluación de dic-23) infle la escala durante dos años. La versión con
   media y desvío estándar sigue disponible (`IPD_ZSCORE_METODO = "clasico"`).
   Los flujos (oficial, reservas, BADLAR, depósitos en USD y riesgo país, medidos
   por su cambio en 5 días) se centran en cero y no en la mediana
   (`centro_cero` en `config.py`): reservas que suben en la semana siempre
   restan presión y que caen siempre suman.
2. **Promedio ponderado.** Los subíndices se ponderan por componentes principales
   (primer componente principal de los subíndices mensuales, con el mismo piso
   de 10%; con dos subíndices el método da 50/50). Dentro de cada
   bloque, los pesos salen de **componentes principales**: se calcula la matriz
   de correlaciones de los promedios mensuales de los z-scores desde 2003 y cada
   componente pesa según su carga en el primer componente principal (cuánto se
   mueve junto con el resto). Las cargas negativas valen cero, para no invertir
   el sentido económico de ninguna variable, y ningún componente pesa menos del
   10% de su bloque (`IPD_PCA_PESO_MINIMO`). Los pesos se recalculan en cada
   corrida y se publican en `monitor.json` y el tablero
   (`IPD_PONDERACION = "fija"` vuelve a los pesos manuales). Si falta un
   componente, su peso se reparte entre los demás; el índice sólo se publica si
   está disponible al menos el 40% del peso.
3. **Termómetro cambiario (en grados).** El ID, promediado en 20 días hábiles
   (`INDICE_SUAVIZADO` en `config.py`), se lleva primero a una escala de −10 a
   +10 con la normal acumulada (20 × Φ(ID / σ) − 10, con σ el desvío histórico
   del ID promediado) y se publica como una temperatura: cada tramo se traduce
   a una franja de grados, lineal dentro de cada tramo
   (`INDICE_ESCALA_X` / `INDICE_ESCALA_T`). Tramos:
   - 34 a 35 °C (−10 a −8): fuerte presión apreciatoria;
   - 35 a 36 °C (−8 a −3): presión apreciatoria;
   - 36 a 37,5 °C (−3 a +3): neutral (36,75 °C es el centro);
   - 37,5 a 39 °C (+3 a +8): presión depreciatoria (fiebre);
   - 39 a 40 °C (+8 a +10): fuerte presión depreciatoria (fiebre alta).

   Hasta diciembre de 2026 el índice se publicó de 0 a 100 (50 neutral) y,
   brevemente, de −10 a +10. Es la misma medida en otra escala.

   También se publica el percentil del ID en los últimos 2 años y el aporte de
   cada componente en grados (los aportes suman la distancia del termómetro al
   neutral, 36,75 °C). Los aportes se agrupan por subíndice y se publica también
   su cambio en 7 y 30 días: los cambios suman exactamente lo que se movió el
   índice, así que se puede decir qué subíndice y qué componente lo movieron.
   Cada subíndice tiene además su propio termómetro, calculado igual que el
   índice.

Todo es configurable en `monitor/config.py`: horizonte, ventanas, pesos,
componentes, suavizado y tramos del índice, y eventos.

**Cuidados al leerlo.**

- Las reservas brutas también se mueven por pagos de deuda, desembolsos y
  valuación.
- Los cambios de régimen (cepo, desdoblamiento, bandas de abril de 2025) alteran
  la comparabilidad histórica. Un z-score móvil se adapta, pero puede
  "normalizar" un período largo de tensión.
- El índice mide presión relativa a la historia reciente, no niveles de
  equilibrio.

## Referencias

El Termómetro cambiario adapta a la economía bimonetaria argentina el índice de presión
cambiaria (*exchange market pressure*, EMP).

**Índices de presión cambiaria: origen y definición**

- Girton, L. y Roper, D. (1977). “A Monetary Model of Exchange Market Pressure Applied to the Postwar Canadian Experience”. *American Economic Review*, 67(4), 537–548.
- Weymark, D. N. (1995). “Estimating Exchange Market Pressure and the Degree of Exchange Market Intervention for Canada”. *Journal of International Economics*, 39(3–4), 273–295.
- Eichengreen, B., Rose, A. K. y Wyplosz, C. (1995). “Exchange Market Mayhem: The Antecedents and Aftermath of Speculative Attacks”. *Economic Policy*, 10(21), 249–312.
- Eichengreen, B., Rose, A. K. y Wyplosz, C. (1996). “Contagious Currency Crises: First Tests”. *Scandinavian Journal of Economics*, 98(4), 463–484.
- Sachs, J., Tornell, A. y Velasco, A. (1996). “Financial Crises in Emerging Markets: The Lessons from 1995”. *Brookings Papers on Economic Activity*, 1996(1), 147–215.

**Ponderación, medición y comparaciones entre países**

- Pentecost, E. J., Van Hooydonk, C. y Van Poeck, A. (2001). “Measuring and Estimating Exchange Market Pressure in the EU”. *Journal of International Money and Finance*, 20(3), 401–418. (Pondera los componentes con componentes principales, como el Termómetro cambiario.)
- Tanner, E. (2001). “Exchange Market Pressure and Monetary Policy: Asia and Latin America in the 1990s”. *IMF Staff Papers*, 47(3), 311–333.
- Klaassen, F. y Jager, H. (2011). “Definition-Consistent Measurement of Exchange Market Pressure”. *Journal of International Money and Finance*, 30(1), 74–95.
- Patnaik, I., Felman, J. y Shah, A. (2017). “An Exchange Market Pressure Measure for Cross Country Analysis”. *Journal of International Money and Finance*, 73, 62–77.
- Goldberg, L. S. y Krogstrup, S. (2023). “International Capital Flow Pressures and Global Factors”. *Journal of International Economics*, 146, 103749.

**Crisis cambiarias, indicadores de alerta y reservas**

- Kaminsky, G., Lizondo, S. y Reinhart, C. M. (1998). “Leading Indicators of Currency Crises”. *IMF Staff Papers*, 45(1), 1–48.
- Kaminsky, G. L. y Reinhart, C. M. (1999). “The Twin Crises: The Causes of Banking and Balance-of-Payments Problems”. *American Economic Review*, 89(3), 473–500.
- Calvo, G. A. y Reinhart, C. M. (2002). “Fear of Floating”. *Quarterly Journal of Economics*, 117(2), 379–408.
- Aizenman, J. y Hutchison, M. M. (2012). “Exchange Market Pressure and Absorption by International Reserves: Emerging Markets and Fear of Reserve Loss During the 2008–2009 Crisis”. *Journal of International Money and Finance*, 31(5), 1076–1091.
- Frankel, J. y Saravelos, G. (2012). “Can Leading Indicators Assess Country Vulnerability? Evidence from the 2008–09 Global Financial Crisis”. *Journal of International Economics*, 87(2), 216–231.

**Dolarización financiera**

- Ize, A. y Levy Yeyati, E. (2003). “Financial Dollarization”. *Journal of International Economics*, 59(2), 323–347.
- Levy Yeyati, E. (2006). “Financial Dollarization: Evaluating the Consequences”. *Economic Policy*, 21(45), 61–118.

## Monitor de Dolarización Financiera

Proyecto aparte, en `financiera/` (tablero) y `monitor/financiera.py`
(datos, `python -m monitor.financiera`). No mide estrés cambiario sino la
dolarización como la define la literatura (Ize y Levy Yeyati, 2003): qué parte
de los depósitos, el crédito y la liquidez está en moneda extranjera.

| País | Depósitos | Crédito | Liquidez | Frecuencia | Fuente |
|---|---|---|---|---|---|
| Argentina | sí | sí | sí (con circulante); M3 desde 1940 | diaria | BCRA |
| Perú | sí | sí | sí (coeficiente del BCRP) | mensual | BCRP |
| Uruguay | sí | sí | – | mensual | BCU (SSF) |
| Bolivia | sí | sí | sí (M'3) | diaria las últimas semanas, mensual hacia atrás | BCB, información estadística semanal |
| Costa Rica | pasivos en ME de los bancos (aproximación) | sí | – | mensual, con rezago | FMI, indicadores de solidez financiera |
| Colombia | pasivos en ME de los bancos | sí | – | mensual, con rezago | FMI |
| Brasil, Chile | – | sí | – | trimestral / mensual, con rezago | FMI |

En Argentina se suman las compras netas de dólares de personas (FAE): por
mes, en 12 meses, acumuladas, y qué parte de lo comprado en 12 meses quedó en
depósitos (el resto va al colchón, al exterior o a otros activos).

Cada cambio se separa en **efecto valuación** (sólo el tipo de cambio) y
**efecto portafolio** (con el tipo de cambio del mes anterior); suman el
cambio total. Para los seis países se agregan los depósitos de residentes no
bancarios en bancos del exterior (BIS, estadísticas bancarias territoriales,
trimestral). Datos en `data/financiera/`.

### Traspaso del tipo de cambio a precios (unidad de cuenta)

`monitor/traspaso.py`. Proxy de cuánto se "piensa en dólares": qué parte de
una depreciación pasa al IPC. Por país y por mes, regresión móvil de 36 meses
(mínimo 30 observaciones) de la inflación mensual desestacionalizada sobre la
depreciación del tipo de cambio promedio del mes con rezagos 0–6, la inflación
rezagada y la inflación de materias primas en dólares (FMI, vía FRED). El
indicador es Σβ (traspaso acumulado a 7 meses), con banda del 95% por
Newey-West; se guarda también el de largo plazo Σβ/(1−ρ) y, como chequeo, el
cociente de proyecciones locales a 6 meses.

- Sin dato cuando el tipo de cambio casi no se mueve en la ventana (menos de
  8 meses con |depreciación| ≥ 0,5% o desvío < 0,5 pp): Bolivia hasta 2026.
- Argentina: variante principal con el dólar paralelo (blue 2011–2012, CCL
  desde 2013) y variante con el oficial. Inflación de la API del BCRA
  (variable 27, INDEC; subestimada 2007–2015).
- Los demás países: IPC (WS_LONG_CPI) y tipo de cambio promedio (WS_XRU) del
  BIS.
- Los cambios de régimen (`QUIEBRES` en `financiera.py`) se sombrean en el
  gráfico durante los 36 meses siguientes.

En el JSON de cada país, `traspaso.variantes[].data` = `[fecha, Σβ, límite
inferior, superior]` en %; `indicadores.traspaso` es la serie principal.

### Índice de las tres funciones del dinero

`monitor/funciones.py`. Cuánto cumple el dólar cada función del dinero, de 0
a 1 en la escala natural de cada pata, para los ocho países:

- **Medio de pago**: dólares en los depósitos a la vista del sector privado.
  Argentina: BCRA, variables 1528/1530/1532 (pesos) y 1565/1567/1569 (dólares),
  diarias desde 1999, con la variante que suma el circulante
  (`vista_circulante`). Uruguay: anexo por modalidad de `Depositos.xlsx` (BCU).
  Bolivia: depósitos a la vista y caja de ahorro del BCB semanal. Brasil y
  Colombia: 0 (depósitos en dólares de residentes prohibidos o muy
  restringidos). Perú, Chile y Costa Rica: sin serie abierta, falta la pata.
- **Unidad de cuenta**: traspaso acumulado a 7 meses, acotado a [0, 1]
  (Argentina con el dólar paralelo). Bolivia: sin dato (tipo de cambio fijo).
- **Reserva de valor**: promedio de la dolarización de depósitos y crédito; si
  no hay series locales, pasivos y crédito en moneda extranjera de los bancos
  (FMI); Chile, sólo crédito. Alternativa: plazos fijos (`plazo_fijo`, AR).

Índice = promedio simple de las patas disponibles (meses con todas). Con una
pata faltante el índice es **parcial** (se marca y no se compara con los
completos); con una sola pata no hay índice. Chequeo: ponderación por el
primer componente principal (`indicators.pca_weights`). Triángulo estilo
Aizenman–Chinn–Ito por país (2007, 2015, 2019, 2023 y últimos 12 meses) y, en
la comparación, uno por país con las tres patas. JSON: bloque `funciones` de
cada país y `resumen.json` → `paises[].funciones`.

## Próximos pasos posibles

- Agregar el breakeven de devaluación implícito entre LECAPs y bonos dollar
  linked a partir de precios de mercado.
- Agregar flujos diarios de FCI de dólares y de money market (CAFCI).
- Agregar las expectativas de tipo de cambio del REM (mensual).
