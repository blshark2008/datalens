#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Генератор SQL-файла с контурами регионов России для визуализации "choropleth".

Читает CSV со столбцами:
    name;name_en;fo;code;iso_3166_2;hasc;capital;geometry_wkt

и записывает SQL-файл (CREATE TABLE + INSERT ... ON CONFLICT) с гео-данными,
который наполняет таблицу `ru_regions_geo` в мета-БД DataLens (PostgreSQL).
Серверная часть DataLens (preparer choropleth) читает эти данные из БД.

Запуск:
    python3 scripts/generate-ru-regions-geo.py <путь_к_csv> [<путь_к_sql>]

Пример:
    python3 scripts/generate-ru-regions-geo.py \
        ~/Загрузки/ru-subjects-contour-wkt.csv \
        postgres/post-init/ru-regions-geo.sql
"""

import base64
import csv
import gzip
import json
import os
import sys


# Путь к встроенному (в серверный бандл) сжатому сиду. Держится в синхроне с SQL-файлом.
EMBEDDED_SEED_REL_PATH = os.path.join(
    '..',
    'datalens-ui',
    'src',
    'server',
    'modes',
    'charts',
    'plugins',
    'datalens',
    'preparers',
    'choropleth',
    'ru-regions-geo-seed.ts',
)


def parse_coords(text):
    """'42.86 43.74, 42.87 43.75' -> [[42.86, 43.74], [42.87, 43.75]]"""
    points = []
    for pair in text.split(','):
        pair = pair.strip()
        if not pair:
            continue
        lon, lat = pair.split()
        points.append([float(lon), float(lat)])
    return points


def split_top_level(text):
    """Разбивает строку по запятым верхнего уровня (вне скобок)."""
    parts = []
    depth = 0
    current = ''
    for ch in text:
        if ch == '(':
            depth += 1
            current += ch
        elif ch == ')':
            depth -= 1
            current += ch
        elif ch == ',' and depth == 0:
            parts.append(current)
            current = ''
        else:
            current += ch
    if current.strip():
        parts.append(current)
    return parts


def parse_ring(text):
    text = text.strip()
    assert text[0] == '(' and text[-1] == ')', f'Bad ring: {text[:30]}'
    return parse_coords(text[1:-1])


def parse_polygon(text):
    text = text.strip()
    assert text[0] == '(' and text[-1] == ')', f'Bad polygon: {text[:30]}'
    inner = text[1:-1]
    return [parse_ring(r) for r in split_top_level(inner)]


def parse_multipolygon(text):
    text = text.strip()
    assert text[0] == '(' and text[-1] == ')', f'Bad multipolygon: {text[:30]}'
    inner = text[1:-1]
    return [parse_polygon(p) for p in split_top_level(inner)]


def wkt_to_geometry(wkt):
    wkt = (wkt or '').strip()
    if not wkt:
        return None
    upper = wkt.upper()
    if upper.startswith('MULTIPOLYGON'):
        body = wkt[len('MULTIPOLYGON'):].strip()
        return {'type': 'MultiPolygon', 'coordinates': parse_multipolygon(body)}
    if upper.startswith('POLYGON'):
        body = wkt[len('POLYGON'):].strip()
        return {'type': 'Polygon', 'coordinates': parse_polygon(body)}
    raise ValueError(f'Unsupported geometry: {wkt[:30]}')


def sql_str(value):
    """Экранирует значение для строкового литерала SQL."""
    return "'" + str(value or '').replace("'", "''") + "'"


def build_sql(features):
    lines = []
    lines.append('-- Автогенерируемый файл. Не редактировать вручную.')
    lines.append('-- Данные контуров регионов России для визуализации "choropleth".')
    lines.append('-- Генерируется скриптом scripts/generate-ru-regions-geo.py.')
    lines.append('')
    lines.append('BEGIN;')
    lines.append('')
    lines.append('CREATE TABLE IF NOT EXISTS ru_regions_geo (')
    lines.append('    geo_id text PRIMARY KEY,')
    lines.append("    name text NOT NULL DEFAULT '',")
    lines.append("    name_en text NOT NULL DEFAULT '',")
    lines.append("    iso_3166_2 text NOT NULL DEFAULT '',")
    lines.append("    hasc text NOT NULL DEFAULT '',")
    lines.append("    capital text NOT NULL DEFAULT '',")
    lines.append('    geometry jsonb NOT NULL')
    lines.append(');')
    lines.append('')

    rows = []
    for feature in features:
        props = feature['properties']
        geometry = json.dumps(feature['geometry'], ensure_ascii=False, separators=(',', ':'))
        rows.append(
            '    ({}, {}, {}, {}, {}, {}, $ru${}$ru$::jsonb)'.format(
                sql_str(props.get('geo_id')),
                sql_str(props.get('name')),
                sql_str(props.get('name_en')),
                sql_str(props.get('iso_3166_2')),
                sql_str(props.get('hasc')),
                sql_str(props.get('capital')),
                geometry,
            )
        )

    lines.append(
        'INSERT INTO ru_regions_geo (geo_id, name, name_en, iso_3166_2, hasc, capital, geometry) VALUES'
    )
    lines.append(',\n'.join(rows))
    lines.append('ON CONFLICT (geo_id) DO UPDATE SET')
    lines.append('    name = EXCLUDED.name,')
    lines.append('    name_en = EXCLUDED.name_en,')
    lines.append('    iso_3166_2 = EXCLUDED.iso_3166_2,')
    lines.append('    hasc = EXCLUDED.hasc,')
    lines.append('    capital = EXCLUDED.capital,')
    lines.append('    geometry = EXCLUDED.geometry;')
    lines.append('')
    lines.append('COMMIT;')
    lines.append('')

    return '\n'.join(lines)


def build_ts_seed(sql_text):
    """Сжимает SQL-сид (gzip) и оборачивает его в TS-модуль для серверного бандла."""
    gz = gzip.compress(sql_text.encode('utf-8'), 9)
    b64 = base64.b64encode(gz).decode('ascii')
    return (
        '// Autogenerated file. Do not edit manually.\n'
        '// Generated by scripts/generate-ru-regions-geo.py.\n'
        '// gzip-compressed (base64) seed SQL for the "ru_regions_geo" table.\n'
        'export const RU_REGIONS_GEO_SEED_SQL_GZIP_BASE64 =\n    '
        "'" + b64 + "';\n"
    )


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    csv_path = os.path.expanduser(sys.argv[1])
    out_path = sys.argv[2] if len(sys.argv) > 2 else os.path.join(
        os.path.dirname(__file__),
        '..',
        'postgres',
        'post-init',
        'ru-regions-geo.sql',
    )
    out_path = os.path.abspath(out_path)

    features = []
    # utf-8-sig снимает BOM, иначе первая колонка ("name") читается как "\ufeffname".
    with open(csv_path, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f, delimiter=';')
        for row in reader:
            geometry = wkt_to_geometry(row.get('geometry_wkt'))
            if not geometry:
                continue
            code = (row.get('code') or '').strip()
            features.append({
                'type': 'Feature',
                'properties': {
                    'geo_id': code,
                    'name': (row.get('name') or '').strip(),
                    'name_en': (row.get('name_en') or '').strip(),
                    'iso_3166_2': (row.get('iso_3166_2') or '').strip(),
                    'hasc': (row.get('hasc') or '').strip(),
                    'capital': (row.get('capital') or '').strip(),
                },
                'geometry': geometry,
            })

    sql_text = build_sql(features)

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    with open(out_path, 'w', encoding='utf-8') as f:
        f.write(sql_text)

    seed_path = os.path.abspath(os.path.join(os.path.dirname(__file__), EMBEDDED_SEED_REL_PATH))
    os.makedirs(os.path.dirname(seed_path), exist_ok=True)
    with open(seed_path, 'w', encoding='utf-8') as f:
        f.write(build_ts_seed(sql_text))

    print(f'OK: {len(features)} regions -> {out_path} ({os.path.getsize(out_path)} bytes)')
    print(f'OK: embedded seed -> {seed_path} ({os.path.getsize(seed_path)} bytes)')


if __name__ == '__main__':
    main()
