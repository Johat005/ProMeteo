# ProMeteo — Conversión y ensamble: detalle técnico

**Audiencia:** desarrolladores, revisores técnicos y personas que necesitan
entender o mantener el flujo interno.
**Alcance:** implementación actual del repositorio: cómo se construye un CPT
desde NetCDF C3S (`prometeo convert`) y cómo se promedia un ensamble multi-modelo
a partir de CPT (`prometeo ensemble`).

Este documento describe el **cómo**, no el **qué**. Para el uso de la CLI consulte
[`user-manual.md`](user-manual.md); para las reglas de capas consulte
[`architecture.md`](architecture.md); para el inventario de archivos consulte
[`implementation-shared-download.md`](implementation-shared-download.md).

---

## 1. Resumen

ProMeteo es un monolito modular por capas. La conversión es una tubería de
transformaciones puras entre formatos:

```text
config/models.yaml
        │
        ▼
petición CDS ──► caché NetCDF ──► reader ──► canónico ──► diagnóstico ──► CPT
   (M1)            (M1)           (M2)        (M5)           (M4)          (M6)
                                                     ▲
                                              CLI / convert
                                                   (M7)
```

El **ensamble** es una ruta distinta y mucho más corta: no toca NetCDF ni el
canónico; solo lee archivos CPT ya generados, verifica que sean compatibles y
promedia celda por celda.

```text
CPT A ─┐
CPT B ─┼──► validación de compatibilidad ──► intersección de periodos ──► promedio ──► CPT
CPT C ─┘
```

La regla de oro es que **cada capa solo conoce el contrato de la capa inferior**:

| Capa | Módulo | Entrada | Salida |
| :-- | :-- | :-- | :-- |
| M1 | `download/` | catálogo + parámetros CLI | NetCDF + manifiesto |
| M2 | `reader/` | NetCDF | `RawDataset` (xarray crudo) |
| M3 | `catalog/` | YAML | `ModelSpec` / `VariableSpec` |
| M4 | `diagnostics/` | `RawDataset` o canónico | `DiagnosticReport` |
| M5 | `canonical/` | `RawDataset` + catálogo | `CanonicalDataset` |
| M6 | `cpt/` | `CanonicalDataset` | texto CPT+ v10 |
| M7 | `cli/` | argumentos | orquestación y códigos de salida |

---

## 2. Cómo se obtienen los NetCDF de entrada

### 2.1 Catálogo y petición

`convert` resuelve el modelo contra `config/models.yaml`. Cada entrada declara
centro, sistema, dataset CDS, tipos de producto, variables y sus nombres CDS,
años de hindcast/forecast, miembros, rejilla y convención temporal.

Para cada variable canónica (`t2m`, `tprate`, `u10`, `v10`, `msnsrf`) el catálogo
guarda:

```yaml
t2m:
  cds: 2m_temperature     # nombre enviado a CDS
  netcdf: t2m             # nombre en el NetCDF descargado
  cpt_field: t2m          # nombre en el CPT
  units_in: K
  units_out: C
```

La petición se construye en `src/prometeo/download/request.py` y contiene:

- `target`: `hindcast` o `forecast`;
- años y meses: el hindcast usa el archivo histórico completo (todos los meses,
  salvo modelos con `hindcast_months: current`); el forecast usa únicamente el
  año y mes de referencia;
- variables canónicas y sus nombres CDS;
- plazos (`leadtime_month`), área (N,W,S,E) y tipo de producto
  (`monthly_mean` para hindcast, `ensemble_mean` para forecast).

El payload que se envía a CDS (`to_cds_payload`) usa `data_format: netcdf` y solo
incluye `area` cuando no es la rejilla global.

### 2.2 Caché y manifiestos

`DownloadService` calcula una ruta determinista:

```text
<destino>/<modelo>/
  <target>_<product_type>_<periodo>_<meses>_<leads>_<area>_<variables>.nc
  <...>.nc.json
  <...>.nc.part
```

Ejemplo real:

```text
ecmwf/
  hindcast_monthly_mean_1981-2016_allmonths_leads1-6_global_msnsrf-t2m-tprate-u10-v10.nc
  hindcast_...nc.json
  forecast_ensemble_mean_2026-11_month11_leads1-6_global_msnsrf-t2m-tprate-u10-v10.nc
```

La clave de caché (`cache_key`) es el SHA-256 de una identidad JSON estable:
modelo, centro, sistema, dataset, variables, producto, plazos, área, target,
años y meses. Para el forecast se añade el mes de referencia; para el hindcast
no, porque su archivo histórico es el mismo todos los meses.

Un archivo de caché se reutiliza si (`cache_is_valid`):

1. el `.nc` existe;
2. el `.nc.json` existe y es JSON válido;
3. `cache_key` coincide con la petición actual;
4. el tamaño real coincide con `size` del manifiesto;
5. opcionalmente (modo offline) el SHA-256 coincide con `checksum`.

Durante la descarga se escribe primero un `.part`. Antes de publicarlo se
verifica que no sea vacío, que sea NetCDF (cabecera `CDF` o HDF5) y, si CDS
devolvió un ZIP, se extrae **solo si contiene exactamente un `.nc`**. Después se
hace `os.replace` al nombre final y se escribe el manifiesto con tamaño,
checksum, petición y versión de la herramienta.

### 2.3 Archivos locales

Si `convert` recibe `--hindcast-file` y/o `--forecast-file`, no descarga nada:
usa esas rutas. La regla es simétrica: si se indica un archivo local para una
partición que necesita ambos productos, también hay que indicar el otro. Los
archivos locales pueden ser globales o regionales; el recorte por `--region`
ocurre en el reader.

En la auto-descarga, `convert` pide solo los productos necesarios para la
partición, con las variables y plazos solicitados, y usa el modo empaquetado
(`separate=False`). El parámetro `force` de esa descarga es `False`: `--force`
en `convert` afecta a la compuerta de diagnóstico, no a la caché.

---

## 3. Reader: lectura cruda sin normalizar

`src/prometeo/reader/reader.py` abre los archivos con
`xarray.open_dataset(..., decode_times=True, decode_coords="all")`. La apertura
es perezosa: no se carga el cubo completo.

`discover_layout` busca nombres por alias, tolerando diferencias entre centros:

| Concepto | Alias aceptados |
| :-- | :-- |
| latitud | `latitude`, `lat`, `nav_lat` |
| longitud | `longitude`, `lon`, `nav_lon` |
| inicialización | `forecast_reference_time`, `init_time`, `indexing_time` |
| plazo | `forecastMonth`, `forecast_month`, `leadtime_month`, `lead` |
| miembro | `number`, `member`, `members` |
| tiempo válido | `valid_time` |

El reader puede concatenar varios archivos a lo largo de la dimensión de
inicialización, pero exige que todos tengan el mismo conjunto de miembros y que
no haya tiempos de inicialización duplicados.

Las selecciones son todas opcionales y no reordenan la rejilla:

- variables por nombre exacto del archivo;
- plazos: si el archivo tiene un solo plazo, debe coincidir con el solicitado;
  si tiene varios, deben estar todos los pedidos;
- rango de inicialización inclusivo (`--init-start`, `--init-end`);
- miembros: selección por índice; un `ensemble_mean` con miembro escalar solo es
  válido si el índice pedido coincide;
- área N,W,S,E: máscara por valor sobre latitud y longitud. Si el archivo usa
  longitud 0–360, los límites se convierten a esa convención y se soporta una
  región que cruza el meridiano 0/360.

El reader **no** convierte unidades, no reordena coordenadas y no rellena
faltantes. Todo eso ocurre en el canónico.

---

## 4. Objeto canónico: el contrato interno

`src/prometeo/canonical/build.py` transforma el `RawDataset` en un
`CanonicalDataset` con esta forma:

```text
dimensiones   target_period, latitude, longitude
coordenadas   target_period  "YYYY-MM"               (dimensión)
              init_time      fecha original          (a lo largo de target_period)
              lead           1..6                    (a lo largo de target_period)
              latitude       descendente, norte→sur
              longitude      -180..180 ascendente
variables     t2m [K], tprate [m s-1], u10/v10 [m s-1], msnsrf [W m-2]
faltantes     NaN (el -999 solo existe en CPT)
```

### 4.1 Pasos de normalización

`build_canonical` ejecuta, en orden:

1. **Selección de variables**: las pedidas por CLI o, si no hay, todas las del
   catálogo presentes en el archivo. Faltar una variable es un error accionable.
2. **Renombrado de variables**: nombre NetCDF → nombre canónico.
3. **Renombrado de dimensiones**: los alias del layout → `init_time`, `lead`,
   `latitude`, `longitude`.
4. **Filtro de inicialización del hindcast** (solo hindcast):
   `current` conserva el mes de referencia; un número 1–12 conserva ese mes;
   `all` no filtra. En el layout `leads` se fuerza `all` para poder construir
   un campo por plazo.
5. **Media del ensamble** (ver 4.2).
6. **Conversión de unidades** (ver 4.3).
7. **Normalización de rejilla** (ver 4.4).
8. **Eliminación de coordenadas extra**: solo quedan `init_time`, `lead`,
   `latitude`, `longitude`.
9. **Apilado** de `init_time × lead` en `target_period`.
10. **Cálculo de `target_period`** con la convención del catálogo:
    `target = init + (forecastMonth - 1)`. `forecastMonth=1` es el mes de
    inicialización; el resultado se serializa como `YYYY-MM`.
11. **Procedencia**: se guardan `model`, `centre`, `system`, `product_type`,
    `time_convention`, `reference_month`, `hindcast_init_month`, `init_months`,
    `source_files`, `variables`, `ensemble_members`, `longitude_convention`,
    `schema_version` y `tool_version`.

### 4.2 Media del ensamble en bloques

El hindcast de ECMWF tiene 25 miembros; UKMO y ECCC usan miembros retrasados.
Un cubo global `miembros × inicializaciones × plazos × lat × lon` no cabe en
memoria como `float64`.

`_chunked_member_mean` reduce la dimensión de miembros por bloques:

- elige como dimensión de bloque la de mayor tamaño (normalmente `init_time`);
- estima el costo por elemento y apunta a bloques de ~256 MiB;
- promedia cada bloque con `skipna=True` y acumula en `float64`;
- concatena los bloques al final.

Si el archivo es un `ensemble_mean` con miembro escalar (por ejemplo el forecast
de ECMWF), no se promedia: se elimina la coordenada escalar y se convierte a
`float64`.

En el caso `--lagged`, después se aplica `average_by_target_period`: agrupa por
`target_period` y promedia todas las fuentes que alcanzan el mismo mes (hasta
seis: el propio mes con plazo 1 y los plazos 2–6 de los cinco meses anteriores).
El resultado es una serie mensual regular. Si el primer año está incompleto
(por ejemplo UKMO empieza en abril), se descarta ese año parcial para que CPT+
reconozca la secuencia mensual.

El forecast de `--lagged` se rellena con `pad_forecast_to_monthly`: se crea una
serie desde enero del año de referencia hasta el último mes alcanzado por los
plazos; los meses anteriores al mes de referencia se rellenan con `-999` y
`lead=0`, y los meses reales conservan su `cpt:S` original.

### 4.3 Unidades

La capa canónica usa unidades físicas; la conversión a unidades CPT ocurre
después, en `cpt/mapping.py`.

| Variable | Unidad de entrada aceptada | Unidad canónica | Unidad CPT |
| :-- | :-- | :-- | :-- |
| `t2m` | K, °C | K | °C |
| `tprate` | m s-1, mm s-1, mm day-1 | m s-1 | mm/month |
| `u10`, `v10` | m s-1, km h-1, knots | m s-1 | m s-1 |
| `msnsrf` | W m-2, kW m-2 | W m-2 | W m-2 |

La precipitación CPT se calcula con los días reales del mes objetivo:

```text
mm/month = (m/s) × días_del_mes × 86400 s/día × 1000 mm/m
```

### 4.4 Rejilla

- Longitud: los valores > 180 se desplazan a `valor − 360`; los < −180 a
  `valor + 360`; se ordena ascendente y se reordena el dato con el mismo índice.
- Latitud: si no es estrictamente descendente, se ordena de norte a sur.
- El orden importa porque CPT+ compara las coordenadas de X y Z; una rejilla
  distinta entre ambos es un error bloqueante.

---

## 5. `convert`: orquestación

`cmd_convert` en `src/prometeo/cli/main.py` implementa el flujo completo.

### 5.1 Validaciones iniciales

- `--model` y `--variables` son obligatorios.
- El modelo debe existir en el catálogo.
- El mes de referencia es `--reference-month` o el mes actual en la zona horaria
  configurada (`America/Bogota` por defecto).
- El área es `global` por defecto, `colombia` o N,W,S,E.
- Los plazos se normalizan a una tupla ordenada y sin duplicados; el parser
  acepta 1–6 y la auto-descarga verifica además que el modelo los soporte.
- `--layout leads` (por defecto) rechaza `--lagged` y `--partition single`.
- `--layout monthly` admite `--lagged` y `--partition single`.

### 5.2 Productos necesarios según la partición

| `--partition` | Productos que lee/escribe |
| :-- | :-- |
| `both` (defecto) | hindcast (X) + forecast (Z) |
| `x` | solo hindcast |
| `z` | solo forecast |
| `single` | hindcast + forecast combinados (solo `monthly`) |

Si faltan archivos locales, se descargan solo los productos necesarios.

### 5.3 Construcción del canónico

Para cada producto necesario:

1. se crea un `ReadRequest` con archivo, variables, plazos del producto y área;
2. se lee con el reader;
3. se construye el canónico con `build_canonical`;
4. en el layout `leads`, el hindcast se construye con `hindcast_init_month="all"`.

Después se aplican, si corresponde, las transformaciones de `monthly`:

```text
--layout monthly              → X = hindcast con el mes de inicialización elegido
--layout monthly --lagged     → X = average_by_target_period(hindcast)
                                Z = pad_forecast_to_monthly(forecast)
```

### 5.4 Layout `leads` (por defecto)

Es el layout pensado para calibración por plazos en CPT+.

**X (hindcast):**

- se conserva el mes de referencia como **mes objetivo**;
- se construye un campo por cada plazo solicitado (`cpt:nfields=N`);
- cada campo contiene un bloque por año del hindcast (mismo mes calendario);
- cada bloque lleva su `cpt:S` (inicialización real), `cpt:T` (mes objetivo) y
  `cpt:L` (plazo).

Ejemplo con ECMWF, 1981–2016, plazos 1–6 y mes objetivo noviembre:

```text
6 campos × 36 años = 216 bloques
cpt:T = 1981-11, 1982-11, ..., 2016-11 (36 valores, repetidos en cada campo)
cpt:S = 1981-11-01, 1981-10-01, ... (depende del plazo)
```

**Z (forecast):**

- se selecciona el mes de referencia del forecast con `select_target_month`;
- si varias filas alcanzan ese mes, se conserva el plazo más corto;
- el resultado es **un solo campo y un solo bloque** con `cpt:S` del mes de
  referencia y `cpt:T` del mes objetivo.

Una consecuencia importante: en el layout `leads`, el Z se construye para el mes
de referencia, que solo alcanza el **plazo 1** en un forecast operativo. Si
`--forecast-leads` excluye el plazo 1 (por ejemplo `--forecast-leads 6`), el
forecast no contiene ese mes y `convert` termina con
`El producto no contiene el mes objetivo …`. Para usar otros plazos en Z hay que
usar `--layout monthly` (o `--partition x` si solo se necesita X).

### 5.5 Layout `monthly`

- X es un canónico de un campo; con `--lagged`, una serie mensual promediada
  (12 bloques por año completo).
- Z es el forecast completo; con `--lagged`, una serie mensual con relleno
  `-999` desde enero del año de referencia.
- `--partition single` combina X y Z en un solo archivo; solo está permitido en
  este layout y requiere que los periodos objetivo no se solapen.

### 5.6 Diagnóstico y compuerta

Antes de escribir se ejecutan:

- chequeos de archivo (`validate_file`) para cada producto;
- chequeos canónicos (`validate_canonical`), **excepto** para el hindcast en
  layout `leads`, porque deliberadamente repite `cpt:T` entre campos y el
  validador multi-campo del CPT es el que revisa el resultado;
- `LEADS-MISMATCH` (warning) si los plazos de X y Z difieren;
- `GRID-XZ-MISMATCH` (error) si las coordenadas de latitud/longitud de X y Z no
  son idénticas;
- `VARIABLES-MISMATCH` (warning) si los conjuntos de variables difieren.

La compuerta es `DiagnosticEngine.can_convert(report)`:

```text
sin errores                  → escribe
con errores y sin --force    → imprime el reporte y termina con código 2
con errores y con --force    → escribe, marca "forzado" y termina con código 0
```

`--force` no cambia el resultado reportado por `validate`; solo permite que
`convert` continúe.

### 5.7 Escritura y nombres

La salida por defecto es `output/<modelo>/`; `--output-dir` la cambia. Cada
archivo se escribe de forma atómica y se valida estructuralmente antes de
publicarse.

Los nombres codifican modelo, variable, partición, periodo, plazos, área y
rejilla:

| Layout / partición | Patrón |
| :-- | :-- |
| `leads`, X | `<modelo>_<var>_x_<años>_m<MM>_leads<plazos>_<área>_<nlat>x<nlon>.cpt` |
| `leads`, Z | `<modelo>_<var>_z_<YYYY-MM>_m<MM>_single_<área>_<nlat>x<nlon>.cpt` |
| `monthly`, X | `<modelo>_<var>_x_<años>_<plazos\|monthly>_<área>_<nlat>x<nlon>.cpt` |
| `monthly`, Z | `<modelo>_<var>_z_<YYYY-MM>_<plazos\|monthly>_<área>_<nlat>x<nlon>.cpt` |
| `monthly`, single | `<modelo>_<var>_xz_<años>_<YYYY-MM>_<plazos>_<área>_<nlat>x<nlon>.cpt` |

Ejemplos:

```text
ecmwf_t2m_x_1981-2016_m11_leads1-6_global_180x360.cpt
ecmwf_t2m_z_2026-11_m11_single_global_180x360.cpt
ecmwf_t2m_x_1981-2016_monthly_colombia_18x13.cpt
```

Conteos para ECMWF por defecto (1981–2016, 6 plazos):

| Salida | Bloques | Detalle |
| :-- | :-- | :-- |
| `_x` en `leads` | 216 | 36 años × 6 campos |
| `_z` en `leads` | 1 | mes de referencia, plazo 1 |
| `_x` en `monthly` | 36 | un bloque por año, mes de inicialización actual |
| `_xz` en `monthly` (sin `--lagged`) | 42 | 36 X + 6 Z |
| `_x` en `monthly --lagged` | 12 por año completo | serie mensual promediada |
| `_z` en `monthly --lagged` | 16 con referencia noviembre | 6 pronóstico + 10 relleno `-999` |

Los conteos de `_x` dependen de los años del modelo en el catálogo (por ejemplo,
UKMO 1993–2016 y ECCC 1993–2023).

### 5.8 Salida JSON

Con `--json`, `convert` devuelve modelo, mes de referencia, layout, mes objetivo,
partición, plazos, variables, diagnóstico completo, archivos escritos (ruta,
partición, bloques, campos, tamaño) y duración. La barra de progreso y los logs
van a stderr; el JSON va a stdout.

---

## 6. Serialización CPT+ v10

`src/prometeo/cpt/writer.py` escribe archivos de un campo (layout `monthly` y Z)
y `src/prometeo/cpt/leads.py` escribe archivos multi-campo (X de `leads`).

### 6.1 Estructura

Cabecera:

```text
xmlns:cpt=http://iri.columbia.edu/CPT/v10/
cpt:nfields=1            # o N en el layout leads
```

Cada bloque (ejemplo de un campo; en multi-campo se añade `cpt:L`):

```text
cpt:field=t2m, cpt:S=1981-11-01T00:00, cpt:T=1981-11,
cpt:nrow=18, cpt:ncol=13, cpt:row=Y, cpt:col=X, cpt:units=C, cpt:missing=-999
  -78.50 -77.50 ... -66.50
12.50 27.1289 27.1851 ... 27.0975
...
```

- `cpt:S` es una fecha completa `YYYY-MM-DDT00:00`; CPT+ etiqueta estaciones a
  partir de ella y un valor solo `YYYY-MM` provoca un fallo en `TIME!SSN2CHAR`.
- `cpt:T` es el mes objetivo `YYYY-MM`.
- `cpt:L` solo aparece en archivos multi-campo.
- La línea de longitudes se repite en cada bloque; cada fila de datos es
  `latitud + ncol valores`.
- Coordenadas con 2 decimales; valores con 4 decimales; faltantes exactamente
  `-999`.
- **No** se escribe la línea heredada `cpt:T <lista de fechas>`. El escritor
  oficial de CPT 19 tampoco la escribe; con plazos que cruzan el año, esa lista
  desordena los contadores de estaciones/rezagos de CPT+.

### 6.2 Unidades y faltantes

`cpt/mapping.py` es la única tabla de conversión canónico → CPT:

| Canónico | CPT | Transformación |
| :-- | :-- | :-- |
| `t2m` [K] | `t2m` [C] | `valor − 273.15` |
| `tprate` [m s-1] | `prate` [mm/month] | `valor × días × 86400 × 1000` |
| `u10`, `v10` [m s-1] | `u10`, `v10` [m s-1] | identidad |
| `msnsrf` [W m-2] | `msnsrf` [W m-2] | identidad |

Los `NaN` se convierten a `-999`. Los infinitos no se silencian: el validador
estructural los rechaza.

### 6.3 Escritura atómica y validación

Ambos escritores siguen el mismo patrón:

1. escriben en un archivo temporal hermano (`atomic_output_path`);
2. validan el temporal con `validate_cpt` o `validate_lead_cpt`;
3. solo si es válido, lo publican con un reemplazo atómico.

La validación comprueba, entre otras cosas: namespace exacto, `nfields`,
etiquetas requeridas, `cpt:T` único, `cpt:missing=-999`, unidades no vacías,
dimensiones positivas, ancho de la línea de longitudes, ancho de cada fila,
valores numéricos/finitos y truncamiento. En el layout `leads` se validan
además los campos, sus plazos y que todos compartan los mismos periodos
objetivo.

---

## 7. `ensemble`: promedio multi-modelo a nivel de archivo

`src/prometeo/cli/main.py::cmd_ensemble` y `src/prometeo/cpt/` implementan el
ensamble. No descarga, no lee NetCDF y no usa el canónico: solo necesita CPT
v10+ de rejilla.

### 7.1 Detección de layout

`is_lead_cpt(path)` lee la segunda línea y devuelve `True` si
`cpt:nfields=N` con `N > 1`. El comando:

1. separa `--inputs` por comas y exige al menos dos archivos;
2. detecta el layout de cada archivo;
3. rechaza mezclar archivos de un campo con archivos multi-campo;
4. elige `ensemble_lead_files` o `ensemble_cpt_files`.

### 7.2 Archivos de un campo (Z y `monthly`)

`read_cpt` parsea el archivo en bloques indexados por `cpt:T`:

- exige namespace, `cpt:nfields=1`, `cpt:row=Y`, `cpt:col=X` y `cpt:T` mensual;
- lee `nrow`, `ncol`, unidades, centinela y la rejilla;
- convierte el centinela a `NaN`;
- rechaza periodos duplicados dentro del archivo.

Después de validar compatibilidad, `ensemble_cpt_files`:

1. calcula la **intersección** de periodos (`set` de `cpt:T` de todos los
   archivos), ordenada;
2. para cada periodo apila las matrices;
3. promedia celda por celda con pesos iguales ignorando `NaN`:

   ```text
   media[c] = Σ x_i[c] / n[c]        para las celdas con n[c] > 0
   media[c] = NaN                     si todas las entradas son NaN
   ```

4. normaliza `cpt:S` a fecha completa y evita que quede después de `cpt:T`;
5. renderiza el CPT con el campo, unidades y rejilla del primer archivo;
6. valida el temporal y lo publica atómicamente.

### 7.3 Archivos multi-campo (X de `leads`)

`read_lead_cpt` parsea `cpt:nfields=N` y agrupa los bloques por plazo
(`cpt:L`). `ensemble_lead_files` exige que todos los archivos tengan
**exactamente el mismo conjunto de plazos** y, para cada plazo:

1. intersecta los periodos objetivo de todos los archivos;
2. promedia cada celda con pesos iguales, ignorando `NaN`;
3. conserva el `cpt:S` del primer archivo para cada bloque;
4. escribe un nuevo archivo con los mismos campos y plazos.

El resultado puede tener menos periodos que cualquiera de las entradas: se
conserva solo la intersección. El resumen JSON informa, por archivo, cuántos
periodos aportó y cuántos se conservaron.

### 7.4 Reglas de compatibilidad

Dos archivos solo se promedian si coinciden en:

| Propiedad | Tolerancia |
| :-- | :-- |
| campo (`cpt:field`) | igualdad sin distinguir mayúsculas |
| unidades (`cpt:units`) | igualdad sin distinguir mayúsculas/espacios |
| centinela (`cpt:missing`) | `np.isclose` |
| `nrow` × `ncol` | exacto |
| latitud y longitud | `np.allclose(..., atol=1e-6, rtol=0)` |

No hay regridding ni conversión de unidades. Si dos modelos usan rejillas
distintas, hay que remuestrear antes de ensamblar. Tampoco se admite `cpt:T`
estacional (`YYYY/YYYY`) en el ensamble de un campo: el formato soportado es
mensual `YYYY-MM`.

### 7.5 Salida

Sin `--output`, el comando construye:

```text
output/ensemble/ensemble_<modelo1>+<modelo2>+..._<resto-del-nombre>.cpt
```

`<modelo>` es el primer token del nombre de cada entrada (`ecmwf`, `ukmo`,
`eccc`, ...), sin repetir. Si el nombre sigue el patrón generado por ProMeteo,
la parte de años/fecha se reemplaza por el rango realmente conservado tras la
intersección. Con `--output` se usa exactamente esa ruta.

El resumen humano/JSON incluye entradas, salida, variable, unidades, rejilla,
plazos (si es multi-campo), cantidad de periodos, cobertura por archivo y bytes.

---

## 8. Errores y códigos de salida

| Código | Significado |
| :--: | :-- |
| `0` | Éxito (incluye conversión forzada con `--force`) |
| `1` | Error operativo, de configuración, descarga o lectura |
| `2` | Error de validación/diagnóstico |

`DiagnosticError` es la única excepción que se traduce a `2`
(`shared/errors.py::exit_code_for`). En `validate`, un archivo que no se puede
abrir se convierte en un hallazgo `FILE-READ` y también termina con `2`.

Hallazgos representativos:

| Grupo | Ejemplos |
| :-- | :-- |
| Archivo | `FILE-LAYOUT`, `FILE-VARS`, `FILE-UNITS`, `FILE-LEAD`, `FILE-INIT-DUP`, `FILE-MEMBER-COUNT`, `FILE-VALID-TIME` |
| Rejilla | `GRID-DIM`, `GRID-LAT`, `GRID-LON`, `GRID-LAT-ORDER`, `GRID-SIZE`, `GRID-SUBSET`, `GRID-CONVENTION` |
| Datos | `DATA-NAN`, `DATA-CONST`, `DATA-SAMPLE` |
| Canónico | `CANON-CONTRACT`, `CANON-OK` |
| Conversión | `LEADS-MISMATCH`, `GRID-XZ-MISMATCH`, `VARIABLES-MISMATCH`, `CONVERT-VARS` |

La calidad de datos se evalúa completa si la variable tiene ≤ 2 000 000 valores;
si es mayor, se muestrean hasta 12 cortes de inicialización/plazo y hasta 4
miembros. Los chequeos que fallan de forma inesperada se convierten en
`INTERNAL` (ERROR), nunca en un traceback.

---

## 9. Rendimiento y memoria

- La lectura es perezosa (`xarray`); el canónico materializa solo lo necesario.
- La media de miembros se reduce por bloques de ~256 MiB, acumulando en
  `float64`; el hindcast global de `t2m` se convirtió con ~1.3 GB de pico.
- El escritor CPT carga **un bloque `target_period` a la vez**, no el cubo
  completo.
- El diagnóstico de calidad muestrea archivos grandes.
- No se usa dask ni paralelismo intra-proceso.
- El caché evita rehashear en cada uso: el checksum es opcional y solo se
  verifica en modo offline.

---

## 10. Limitaciones y decisiones relevantes

- **Un NetCDF por petición.** CDS puede devolver un ZIP; se acepta solo si
  contiene un único `.nc`. Un ZIP multiarchivo se rechaza para no publicar un
  archivo inválido.
- **La caché es por combinación exacta** de modelo, variables, plazos, área,
  años/meses y producto. `convert` no reutiliza automáticamente un archivo
  global para una región distinta: hay que pasarle `--hindcast-file` y
  `--forecast-file`.
- **`convert --force` no fuerza redescarga.** La auto-descarga usa
  `force=False`; `--force` solo abre la compuerta de diagnóstico.
- **`--partition single` solo existe en `monthly`.** En `leads` el X multi-campo
  y el Z de un campo no se combinan.
- **El Z de `leads` depende del plazo 1** porque representa el mes de
  referencia. Para otros plazos en Z, usar `monthly`.
- **Sin regridding.** El ensamble exige rejillas idénticas; el conversor exige
  que X y Z compartan la misma rejilla.
- **Sin datos observados (Y).** ProMeteo genera X y Z; el predictando para CPT+
  lo prepara el usuario.
- **Sin bloqueo de caché entre procesos.** No ejecute dos descargas simultáneas
  sobre el mismo directorio.

---

## 11. Mapa de código

| Responsabilidad | Archivo / función |
| :-- | :-- |
| Parseo y orquestación de `convert` | `src/prometeo/cli/main.py::cmd_convert` |
| Construcción de la petición CDS | `src/prometeo/download/request.py::build_request` |
| Clave, rutas y validez de caché | `src/prometeo/download/cache.py` |
| Descarga, ZIP, publicación atómica | `src/prometeo/download/service.py` |
| Descubrimiento de layout y selección | `src/prometeo/reader/reader.py` |
| Normalización canónica | `src/prometeo/canonical/build.py::build_canonical` |
| Promedio retrasado | `src/prometeo/canonical/build.py::average_by_target_period` |
| Relleno mensual del forecast | `src/prometeo/canonical/build.py::pad_forecast_to_monthly` |
| Contrato canónico | `src/prometeo/canonical/dataset.py` |
| Chequeos y compuerta | `src/prometeo/diagnostics/` |
| Mapeo de unidades CPT | `src/prometeo/cpt/mapping.py` |
| Escritura CPT de un campo | `src/prometeo/cpt/writer.py` |
| Escritura CPT multi-campo | `src/prometeo/cpt/leads.py` |
| Ensamble de un campo | `src/prometeo/cpt/ensemble.py` |
| Ensamble multi-campo | `src/prometeo/cpt/leads.py::ensemble_lead_files` |
| Pruebas de conversión | `tests/test_convert.py` |
| Pruebas de ensamble | `tests/test_cpt_ensemble.py`, `tests/test_cpt_leads.py` |

---

## 12. Ejemplos completos

Conversión regional con auto-descarga:

```bash
python3 prometeo convert \
  --model ecmwf \
  --variables t2m \
  --region colombia \
  --leads 1-6 \
  --reference-month 2026-11 \
  --partition both
```

Conversión con archivos locales y salida explícita:

```bash
python3 prometeo convert \
  --model ecmwf \
  --hindcast-file ./data/ecmwf/hindcast_..._global_t2m.nc \
  --forecast-file ./data/ecmwf/forecast_..._global_t2m.nc \
  --variables t2m \
  --region colombia \
  --output-dir ./cpt
```

Serie mensual retrasada:

```bash
python3 prometeo convert \
  --model ecmwf \
  --variables t2m \
  --layout monthly \
  --lagged \
  --region colombia \
  --partition both \
  --output-dir ./cpt-monthly
```

Ensamble de tres modelos (X por plazos):

```bash
python3 prometeo ensemble \
  --inputs output/ecmwf/ecmwf_t2m_x_1981-2016_m11_leads1-6_colombia_18x13.cpt,output/ukmo/ukmo_t2m_x_1993-2016_m11_leads1-6_colombia_18x13.cpt,output/eccc/eccc_t2m_x_1993-2023_m11_leads1-6_colombia_18x13.cpt \
  --output output/ensemble/ensemble_t2m_x.cpt
```

Ensamble de los Z correspondientes:

```bash
python3 prometeo ensemble \
  --inputs output/ecmwf/ecmwf_t2m_z_2026-11_m11_single_colombia_18x13.cpt,output/ukmo/ukmo_t2m_z_2026-11_m11_single_colombia_18x13.cpt,output/eccc/eccc_t2m_z_2026-11_m11_single_colombia_18x13.cpt \
  --output output/ensemble/ensemble_t2m_z.cpt
```

---

## 13. Verificación rápida

```bash
python3 -m compileall -q src tests
python3 -m unittest discover -s tests -t . -v
```

En Windows, con el intérprete del entorno virtual:

```powershell
.\.venv\Scripts\python.exe -m compileall -q src tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v
```
