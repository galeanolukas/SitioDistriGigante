# Informe: precios de la web vs Suplai

**Fecha:** 30/11/2026
**Fuente:** lista de precios Suplai "Precio 1" (lista_id=1)
**Productos en Suplai:** 669 · **con precio distinto en la web:** 67

## Resumen

- **65 productos** tienen precio web **mayor** que Suplai (en promedio **+7,4%**).
- **2 productos** tienen precio web **menor** que Suplai (Bahía: pulpa frutilla y pulpa ananá).
- El resto (602) tiene el mismo precio en ambos lados.

## Por qué pasa

El sistema sincroniza stock con Suplai automáticamente cada 30 minutos,
pero la opción **"sincronizar precios" está desactivada** en el panel
(Panel → Suplai). Los precios de la web solo se actualizaron manualmente
o por la carga de listas vieja, por eso quedaron atrás.

## Decisión a tomar

Si la web debe vender al precio de la lista 1 de Suplai tal cual, hay que
activar la sincronización de precios y estos 67 precios se ajustan solos.
Si la web vende con un margen sobre el costo, hay que revisar qué lista
de Suplai usar (hay 5: Precio 1-4 y Precio sin IVA) o definir el % de margen.

## Comparación contra las 5 listas de Suplai

Se compararon los 247 productos de la web contra cada lista:

| Lista | Iguales a web | Difieren | Observación |
|---|---:|---:|---|
| Precio 1 | 180 | 67 | **Es la lista que usa la web** |
| Precio 2 | 193 | 54 | ≈ igual a Precio 1, pero tiene ~15 valores corruptos (ej. $35 en vez de $950) |
| Precio 3 | 197 | 50 | idem Precio 2 |
| Precio 4 | 197 | 50 | idem Precio 2 |
| Precio sin IVA | 2 | 245 | web ≈ sin IVA + 21% (es la lista sin impuestos) |

**Conclusión:** la web está armada sobre **Precio 1** (los precios coinciden
exactamente en 180 productos y la diferencia en el resto es desactualización,
no margen). Activar el sync de precios con la lista 1 deja la web al día.
Las listas 2/3/4 tienen valores raros en algunos SKUs (precios ínfimos) —
conviene corregirlas en Suplai antes de usarlas.

## Ejemplos de productos que no coinciden (grilla web vs Suplai hoy)

Precio web = grilla Excel cargada el 25/11. "Act. Suplai" = cuándo
Suplai remarcó ese precio por última vez.

| SKU | Producto | Web (Excel 25/11) | Suplai hoy | Dif. | Act. Suplai |
|---|---|---:|---:|---:|---|
| 10147 | MAYONESA NATURA 12X250GR | 21.600 | 16.670 | +4.930 | 10/10/2025 |
| 10167 | CERVEZA SMITH 44 BOT. 24X330 | 39.010 | 35.020 | +3.990 | 02/10/2026 |
| 10202 | CERVEZA SMITH 44 BOT. 6X330 | 9.760 | 8.760 | +1.000 | 19/10/2026 |
| 289 | COLA 2.25L X6 MANAOS | 11.940 | 11.140 | +800 | 25/09/2026 |
| 290 | LIMA 2.25L X6 MANAOS | 11.940 | 11.140 | +800 | **21/10/2026** |
| 315 | SODA SIFON 2L X6 MANAOS | 11.090 | 10.660 | +430 | 07/10/2026 |
| 356 | AGUA EL SANO 1.5L X6 | 5.200 | 4.580 | +620 | 25/09/2026 |
| 433 | MAIZ INFLADO/TUTUCA 5X200G OVNI | 8.390 | 7.770 | +620 | 08/09/2026 |
| 281 | COLA 600ML X12 MANAOS | 10.610 | 10.030 | +580 | 07/10/2026 |
| 10177 | PULPA FRUTILLAS BAHIA 420G | 3.610 | 3.800 | **−190** | 14/09/2026 |
| 10186 | PULPA ANANA BAHIA 420G | 3.700 | 3.900 | **−200** | 14/09/2026 |
| 456 | AJI MOLIDO BASILIA 25G | 450 | 430 | +20 | 01/06/2026 |

**Lectura para Marcos:** la grilla Excel que se cargó el 25/11 tiene
precios de *antes* de las remarcaciones que Suplai hizo entre junio y
octubre. En 65 de 67 casos la web quedó **más cara** que el Suplai actual
(solo las 2 pulpas Bahía quedaron más baratas).

## Verificación: ¿son precios de una lista equivocada? → NO

Se comparó el precio web de los 67 contra las 5 listas de Suplai, la
ficha (`precio1`) y la columna PRECIO1 del Excel original
(`/tmp/lista_precios.xlsx`, el del 19/11):

- **0 de 67** coincide con las listas 2, 3, 4 o 5 → no es lista equivocada.
- El sync/webhook usa **lista 1** (bien configurado) y el Excel importa
  la columna **PRECIO1**.

### Dos causas distintas dentro de los 67

**① 29 productos — inconsistencia DENTRO de Suplai:**
web = Excel PRECIO1 = ficha `precio1`, pero la grilla lista 1 dice otra
cosa. Ejemplos:

| Producto | Ficha/Excel PRECIO1 | Grilla lista 1 |
|---|---:|---:|
| MAYONESA NATURA 12X250GR | 21.600 | 16.670 |
| PALMITOS ENTEROS BAHIA | 5.100 | 4.860 |
| SMITH 44 BOTELLA 24X330 | 39.010 | 35.020 |
| SMITH 44 LATA 6X473 | 8.650 | 7.500 |
| CERVEZA PILSEN SAMBA/CONTI | 6.000 | 5.780 |

En Suplai el mismo artículo tiene **dos precios distintos**: la ficha
(`precio1`, que es lo que exporta el Excel) y la grilla de lista 1.
Las remarcaciones entraron por la grilla sin actualizar la ficha.
**Hay que definir cuál es el precio real y corregirlo en Suplai.**

**② 38 productos — precio web inexistente en toda fuente actual:**
No coincide ni con el Excel del 19/11, ni con la ficha, ni con ninguna
lista. Ej: UVA 2.25 — el Excel del 19/11 ya traía $11.140 (precio actual
de Suplai) pero la web tiene $11.940. Indica que la importación del
25/11 usó **un archivo más viejo** que el del 19/11, o que esos precios
se editaron a mano después.

## Top 10 diferencias (en $)

| Producto | Web | Suplai | Dif. | % |
|---|---:|---:|---:|---:|
| MAYONESA NATURA 12X250GR | 21.600 | 16.670 | 4.930 | +29,6% |
| CERVEZA PURA MALTA SMITH 44 BOTELLA 24X330 | 39.010 | 35.020 | 3.990 | +11,4% |
| CERVEZA PURA MALTA SMITH 44 LATA 6X473 | 8.650 | 7.500 | 1.150 | +15,3% |
| CERVEZA PURA MALTA SMITH 44 BOTELLA 6X330 | 9.760 | 8.760 | 1.000 | +11,4% |
| COLA 2.25L X6 MANAOS | 11.940 | 11.140 | 800 | +7,2% |
| LIMA 2.25L X6 MANAOS | 11.940 | 11.140 | 800 | +7,2% |
| POMELO BLANCO 2.25L X6 MANAOS | 11.940 | 11.140 | 800 | +7,2% |
| MANZANA 2.25L X6 MANAOS | 11.940 | 11.140 | 800 | +7,2% |
| UVA 2.25L X6 MANAOS | 11.940 | 11.140 | 800 | +7,2% |
| POMELO ROSADO 2.25L X6 MANAOS | 11.940 | 11.140 | 800 | +7,2% |

## Detalle completo

Ver archivo adjunto **`informe_precios_suplai.csv`** (abre en Excel):
SKU, producto, precio web, precio Suplai, diferencia en $, % sobre Suplai
y stock en ambos sistemas.
