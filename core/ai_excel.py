"""Mapeo automático de columnas de Excel con IA vía OpenRouter.

Cuando una lista de precios subida no trae las columnas que espera
`importer.importar_lista_precios`, se le pide a un modelo de lenguaje
(Barato/gratis en OpenRouter) que identifique qué columna cumple cada rol
y se renombra el DataFrame para continuar la importación normal.

Requiere OPENROUTER_API_KEY en el entorno (.env).
Opcional: OPENROUTER_MODEL (por defecto un modelo gratuito).
"""
import json
import re
import urllib.request

from decouple import config

OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions'
MODELO_DEFAULT = 'openrouter/free'

# Campos que espera el importer y qué significa cada uno para la IA
CAMPOS = {
    'Cod.': 'código/SKU/identificador numérico del producto',
    'Artículo': 'nombre o descripción corta del producto',
    'Disponible': 'stock disponible / cantidad en existencia',
    'PRECIO1': 'precio de venta de la lista 1',
    'Rubro': 'categoría o rubro principal del producto',
    'SubRubro': 'subcategoría o sub-rubro',
    'Desc.Larga': 'descripción larga / detalle del producto',
}

# Los que pueden rellenarse con un default si la IA no encuentra columna
OPCIONALES = {'Rubro': 'GENERAL', 'SubRubro': 'GENERAL'}
ESENCIALES = set(CAMPOS) - set(OPCIONALES) - {'Desc.Larga'}


def _llamar_openrouter(prompt):
    api_key = config('OPENROUTER_API_KEY', default='')
    if not api_key:
        raise ValueError('La lista no tiene el formato esperado y falta '
                         'OPENROUTER_API_KEY para el mapeo automático.')
    body = json.dumps({
        'model': config('OPENROUTER_MODEL', default=MODELO_DEFAULT),
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0,
    }).encode('utf-8')
    req = urllib.request.Request(
        OPENROUTER_URL, data=body,
        headers={'Authorization': f'Bearer {api_key}',
                 'Content-Type': 'application/json',
                 'HTTP-Referer': 'https://www.distribuidoragigante.com',
                 'X-Title': 'DistriGigante - mapeo de lista de precios'})
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read().decode('utf-8'))
    return data['choices'][0]['message']['content']


def mapear_columnas_ia(df):
    """Devuelve {columna_excel: campo_requerido} usando IA.

    Lanza ValueError si la IA no puede identificar las columnas esenciales.
    """
    columnas = [str(c) for c in df.columns]
    muestra = df.head(4).astype(str).to_dict('records')

    prompt = (
        'Tenés que mapear las columnas de una planilla Excel de lista de '
        'precios a los campos que necesita el sistema.\n\n'
        f'Columnas del archivo: {json.dumps(columnas, ensure_ascii=False)}\n\n'
        'Primeras filas de ejemplo:\n'
        f'{json.dumps(muestra, ensure_ascii=False)}\n\n'
        'Campos requeridos y qué representan:\n'
        f'{json.dumps(CAMPOS, ensure_ascii=False, indent=2)}\n\n'
        'Respondé SOLO con un JSON válido, sin texto extra, con este formato:\n'
        '{"Cod.": "<nombre columna o null>", "Artículo": "...", '
        '"Disponible": "...", "PRECIO1": "...", "Rubro": "...", '
        '"SubRubro": "...", "Desc.Larga": "..."}\n'
        'Usá el nombre EXACTO de la columna tal como aparece en el archivo. '
        'Si un campo no tiene columna clara, usá null.'
    )

    try:
        texto = _llamar_openrouter(prompt)
        match = re.search(r'\{[^{}]*\}', texto, re.S)
        mapeo = json.loads(match.group())
    except Exception as e:
        raise ValueError(f'La IA no pudo mapear la lista: {e}')

    renombres = {}
    for campo, col_excel in mapeo.items():
        if campo in CAMPOS and col_excel and str(col_excel) in df.columns:
            renombres[str(col_excel)] = campo

    faltan_esenciales = ESENCIALES - set(renombres.values())
    if faltan_esenciales:
        raise ValueError(
            'La IA no encontró columnas para: '
            f'{sorted(faltan_esenciales)}. Revisá el archivo o ajustalo '
            'a las columnas estándar.')

    return renombres
