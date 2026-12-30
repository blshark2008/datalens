import os
import io
import logging
import tempfile
from datetime import date as typedate
from typing import Dict, Any, List

import pandas as pd
import psycopg2
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from flask import Flask, request, jsonify, Request as FlaskRequest
from flask_cors import CORS
from cryptography.fernet import Fernet
import hashlib
SALT = os.getenv("ANONYMIZATION_SALT", "fallback_default_salt")


class DataLoaderRequest(FlaskRequest):
    # Werkzeug по умолчанию ограничивает размер multipart-форм (500 КБ),
    # из-за чего загрузка реестров больше этого размера падала с 413.
    # Снимаем ограничение, чтобы принимать большие Excel-файлы.
    max_form_memory_size = None


app = Flask(__name__)
app.request_class = DataLoaderRequest
app.logger.setLevel(logging.INFO)
CORS(app)



from vmp_surgery_map import ensure_vmp_surgery_map_table, get_surgery_short_name


def anonymize_name(full_name: str):
    """
    Возвращает SHA-256 хеш от ФИО + соль.
    Соль нужна для защиты от словарных атак.
    """
    if not full_name:
        return None
    # Приводим к строке и нормализуем
    full_name_str = str(full_name).strip().lower()
    # Добавляем соль и хешируем
    hash_input = (full_name_str + SALT).encode('utf-8')
    return hashlib.sha256(hash_input).hexdigest()


# ============================================================
# КЛАСС ЗАГРУЗЧИКА РЕЕСТРА
# ============================================================

class ReestrEventLoader:
    def __init__(self, db_config: Dict[str, Any]):
        self.db_config = db_config
        self.log: List[str] = []  # собираем сообщения для пользователя

    def _log(self, msg: str):
        """Пишет в stdout (docker logs) и собирает для ответа API."""
        print(msg)
        self.log.append(msg)

    def _fix_subj_live_code(self):
        conn = None
        cursor = None
        try:
            conn = psycopg2.connect(**self.db_config)
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            cursor.execute("""
                UPDATE patient_case
                SET subj_live_code = 'Кемеровская область - Кузбасс'
                WHERE subj_live_code IS NOT NULL
                  AND subj_live_code LIKE '%Кемеровская область - Кузбасс%';
            """)
            updated_count = cursor.rowcount
            conn.commit()
            self._log(f"✅ Обновлено {updated_count} записей: subj_live_code")
        except Exception as e:
            self._log(f"❌ Ошибка при приведении subj_live_code: {e}")
            if conn:
                conn.rollback()
        finally:
            if conn:
                if cursor:
                    cursor.close()
                conn.close()

    def get_department_id(self, cursor, name_of_bed_profile: str, division: str = ''):
        if (
            name_of_bed_profile is None or
            pd.isna(name_of_bed_profile) or
            str(name_of_bed_profile).strip() == '' or
            str(name_of_bed_profile).lower() == 'nan'
        ):
            return None
        division_clean = str(division).strip() if division is not None else ''
        cursor.execute(
            """
            INSERT INTO department (name_of_bed_profile, division)
            VALUES (%s, %s)
            ON CONFLICT (name_of_bed_profile, division) DO NOTHING RETURNING id;
            """,
            (name_of_bed_profile, division_clean)
        )
        result = cursor.fetchone()
        if result:
            return result['id']
        cursor.execute(
            "SELECT id FROM department WHERE name_of_bed_profile = %s AND division = %s;",
            (name_of_bed_profile, division_clean)
        )
        row = cursor.fetchone()
        if row:
            return row['id']
        raise ValueError(f"Department not found: {name_of_bed_profile} / {division_clean}")

    def get_or_create_source(self, cursor, source_name: str):
        if (
            source_name is None or
            pd.isna(source_name) or
            str(source_name).strip() == '' or
            str(source_name).lower() == 'nan'
        ):
            return None
        cursor.execute(
            "INSERT INTO source (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING id",
            (source_name,)
        )
        result = cursor.fetchone()
        if result:
            return result['id']
        cursor.execute("SELECT id FROM source WHERE name = %s", (source_name,))
        return cursor.fetchone()['id']

    def _make_number_year(self, row):
        mrn = row['medical_record_number']
        discharge = row['discharge_date']
        if pd.isna(mrn) or not mrn or str(mrn).strip().lower() in ('', 'nan'):
            return None
        if pd.isna(discharge) or not discharge:
            return None
        return f"{str(mrn).strip()}/{discharge.year}"

    def load_reestr_file(self, file_path: str, sheet_name: str = "Данные"):
        conn = None
        cursor = None
        try:
            conn = psycopg2.connect(**self.db_config)
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            self._log(f"✅ Подключено к БД для загрузки реестра: {file_path}")

            # Гарантируем наличие и первичное заполнение справочника vmp_surgery_map,
            # чтобы get_surgery_short_name() ниже мог читать из него данные.
            ensure_vmp_surgery_map_table(cursor)
            conn.commit()
            self._log("✅ Справочник vmp_surgery_map проверен/создан")

            self._log(f"📋 Чтение файла, лист: «{sheet_name}»")

            df = pd.read_excel(
                file_path,
                sheet_name=sheet_name,
                skiprows=3,
                header=0
            )
            df.dropna(how='all', inplace=True)

            self._log(f"📋 Исходные колонки ({len(df.columns)}):")
            for i, col in enumerate(df.columns):
                self._log(f"   [{i}] {repr(col)}")
            self._log(f"📋 Первые 10 строк (исходные):")
            self._log(df.head(10).to_string(max_cols=10, max_colwidth=30))

            column_mapping = {
                'RN~000': 'rn',
                'TER_STR~000': 'ter_str',
                'SUBJ_STR~000': 'subj_str',
                'ADR_LIVE_CODE~000': 'adr_live_code',
                'SUBJ_LIVE_CODE~000': 'subj_live_code',
                'PAT_ADR_LIVE~000': 'pat_adr_live',
                'VL_DAT1~000': 'vl_dat1',
                'P_FIO~000': 'full_name',
                'P_SEX~000': 'p_sex',
                'P_BD~000': 'p_bd',
                'P_AGE~000': 'p_age',
                'P_SOC~000': 'p_soc',
                'P_PRIVS~000': 'p_privs',
                'P_NUM~000':'medical_record_number',
                'DIAG_OSN~000': 'diag_osn',
                'VR_TYP_OBR~000': 'vr_typ_obr',
                'TYP_HELP_CODE~000': 'typ_help_code',
                'TYP_HELP_TEXT~000': 'typ_help_text',
                'FORM_HOSP~000': 'form_hosp',
                'TYP_STAC_HOSP~000': 'typ_stac_hosp',
                'PROF_HOSP~000': 'prof_hosp',
                'VL_DEPPROF_TEXT~000': 'vl_depprof_text',
                'DEPPROF_CODE~000': 'depprof_code',
                'PROF_BED~000': 'prof_bed',
                'DAT_HIR_LECH~000': 'dat_hir_lech',
                'VR_DAT~000': 'vr_dat',
                'VL_DAT1_FIN~000': 'discharge_date',
                'DIAG_OSN_HOSP~000': 'diag_osn_hosp',
                'RESULT_HOSP~000': 'result_hosp',
                'ISH_HOSP~000': 'ish_hosp',
                'CNT_DAYS_BEFORE_HIR~000': 'cnt_days_before_hir',
                'CNT_DAYS_AFTER_HIR~000': 'cnt_days_after_hir',
                'FINANCE_HOSP~000': 'finance_hosp',
                'OPER_VMP~000': 'oper_vmp',
                'HOSP_LIST_OPERS~000': 'hosp_list_opers',
                'OPERS1~000': 'opers1',
                'NAME_OPERS1~000': 'name_opers1',
                'OPERS_2~000': 'opers_2',
                'NAME_OPERS_2~000': 'name_opers_2',
                'EXST_OSL_AFTER_OPER~000': 'exst_osl_after_oper',
                'VMP_NUM_VIS~000': 'vmp_num_vis',
                'VMP_NUM_GROUP~000': 'vmp_num_group',
                'VMP_TYP_VMP~000': 'vmp_typ_vmp',
                'VMP_TEXT_METH~000': 'vmp_text_meth',
                'MP_NUM_GROUP~000': 'mp_num_group',
                'MP_GROUP_KSG~000': 'mp_group_ksg',
                'MP_TEXT_SERVS~000': 'mp_text_servs',
                'Шифр госпитализации~000': 'shifr_gosp',

                
                
                # Обязательные поля
                '№ ИБ': 'medical_record_number',
                'ФИО': 'full_name',
                'Отделение': 'department_name',
                'Дата выписки': 'discharge_date',
                'КСГ': 'ksg_code',
                'ВМП': 'vmp',
                'Условия оказания помощи': 'terms_of_assistance'
            }

            df.rename(columns={k: v for k, v in column_mapping.items() if k in df.columns}, inplace=True)

            if 'finance_hosp' in df.columns and 'shifr_gosp' in df.columns:
                df['source'] = [
                    f"{finance_hosp} ({shifr_gosp})"
                    for finance_hosp, shifr_gosp in zip(df['finance_hosp'], df['shifr_gosp'])
                ]
            else:
                df['source'] = 'Неизвестно'

            for col in ['discharge_date', 'vl_dat1', 'p_bd', 'dat_hir_lech', 'vr_dat']:
                if col in df.columns:
                    df[col] = pd.to_datetime(df[col], dayfirst=True, errors='coerce').dt.date

            for col in ['rn', 'ter_str', 'adr_live_code', 'typ_help_code', 'depprof_code',
                        'p_age', 'cnt_days_before_hir', 'cnt_days_after_hir', 'vmp_num_group']:
                if col in df.columns:
                    df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0).astype('Int64')

            string_cols = [c for c in column_mapping.values()
                           if c not in ['p_bd', 'discharge_date', 'vl_dat1', 'dat_hir_lech', 'vr_dat']]
            for col in string_cols:
                if col in df.columns:
                    df[col] = df[col].astype(str).where(df[col].notna(), None)

            if 'ter_str' in df.columns:
                df['ter_str'] = pd.to_numeric(df['ter_str'], errors='coerce').astype('Int64')
            if 'adr_live_code' in df.columns:
                df['adr_live_code'] = pd.to_numeric(df['adr_live_code'], errors='coerce').astype('Int64')

            self._log(f"📊 Найдено строк в файле!: {len(df)}")
            
            for i, col in enumerate(df.columns):
                self._log(f"   [{i}] {repr(col)}")
            
            self._log(f"📊 df: {df}")

            inserted_count = 0
            updated_count = 0
            skipped_count = 0
            vmp_warnings = 0

            for idx, row in df.iterrows():
                # self._log(f"📊 Строка: {idx}")
                medical_record_number = row.get('medical_record_number')
                discharge_date = row.get('discharge_date')
                ter_str = row.get('ter_str')
                adr_live_code = row.get('adr_live_code')
                hosp_list_opers = row.get('hosp_list_opers')
                p_bd = row.get('p_bd')

                date_oper = row.get('dat_hir_lech')
                date_start_lech = row.get('vr_dat')
                date_report = date_oper if pd.notna(date_oper) else date_start_lech
                
                # === Гарантированно получаем год ===
                hosp_year = date_report.year if pd.notna(date_report) else None


                # Приводим к date, если строки
                if isinstance(date_report, str):
                    date_report = pd.to_datetime(date_report, errors='coerce').date()
                if isinstance(p_bd, str):
                    p_bd = pd.to_datetime(p_bd, errors='coerce').date()


                # Вычисляем p_age
                if pd.notna(date_report) and pd.notna(p_bd):
                    age_years = date_report.year - p_bd.year
                    if (date_report.month, date_report.day) < (p_bd.month, p_bd.day):
                        age_years -= 1
                    p_age = age_years
                else:
                    p_age = None

                inobl = (
                    0 if ter_str == 32000
                    else (0 if ter_str == 0 and adr_live_code == 42 else 1)
                    if ter_str is not None and not pd.isna(ter_str)
                    else None
                )

                if not medical_record_number or pd.isna(medical_record_number):
                    skipped_count += 1
                    self._log(f"⚠️ Пропущена строка: отсутствует запись номера истории болезни")
                    continue
                if not discharge_date:
                    skipped_count += 1
                    self._log(f"⚠️ Пропущена строка: отсутствует discharge_date для ИБ={medical_record_number}")
                    continue

                discharge_year = discharge_date.year

                cursor.execute("""
                    SELECT id, vr_typ_obr
                    FROM patient_case
                    WHERE medical_record_number = %s
                      AND EXTRACT(YEAR FROM discharge_date) = %s;
                """, (medical_record_number, discharge_year))

                existing = cursor.fetchone()
                self._log(f"запись : {medical_record_number}, год={discharge_year} {existing}")
                # Получаем ID справочников
                try:
                    department_id = self.get_department_id(cursor, row.get('vl_depprof_text', ''))
                    source_id = self.get_or_create_source(cursor, row.get('source', ''))
                    number_year = self._make_number_year(row)
                except Exception as e:
                    self._log(f"⚠️ Ошибка получения ID (строка {idx}): {e}")
                    skipped_count += 1
                    continue

                # === Получаем vmp_num_group и vmp_typ_vmp ===
                vmp_num_group = row.get('vmp_num_group')
                vmp_typ_vmp = row.get('vmp_typ_vmp')
                vmp_text_meth = str(row.get('vmp_text_meth') or '').strip().lower()

                items_list = None
                items_list_VMP = None
                list_vmp = None
                list_vmp_64 = None

                if vmp_num_group is not None and not pd.isna(vmp_num_group) and float(vmp_num_group) != 0:
                # if vmp_num_group=='0' or vmp_num_group is not None and not pd.isna(vmp_num_group) and str(vmp_num_group).strip() not in ('', 'nan', 'None', '<NA>'):
                    # Приводим vmp_num_group к int, если это возможно
                    try:
                        vmp_num_group_int = int(vmp_num_group)
                        vmp_typ_vmp_str = str(vmp_typ_vmp).strip() if vmp_typ_vmp and str(vmp_typ_vmp).lower() not in ('nan', 'none', '') else ''

                        vr_dat = row.get('vr_dat')
                        if pd.isna(vr_dat) or not vr_dat:
                            p_year = typedate.today().year
                        else:
                            try:
                                p_year = pd.to_datetime(vr_dat).year
                            except Exception:
                                p_year = typedate.today().year
                        
                        
                        if vmp_typ_vmp_str:
                            result = None
                            years_to_try = [p_year, p_year + 1]

                            for year in years_to_try:
                                cursor.execute("""
                                    SELECT items_list
                                    FROM directory_vmp
                                    WHERE vmp_num_group = %s
                                    AND vmp_name = %s 
                                    AND year = %s
                                    LIMIT 1;
                                """, (vmp_num_group_int, vmp_typ_vmp_str, year))
                                result = cursor.fetchone()
                                if result and result.get('items_list'):
                                    break  # Нашли — выходим из цикла

                            if result and result.get('items_list'):
                                items_list = result['items_list']
                                finance_hosp = str(row.get('finance_hosp') or '').strip()
                                items_list_VMP = f"{finance_hosp} {items_list}" if finance_hosp else items_list
                            else:
                                
                                # пробуем поискать по методу лечения
                                result = None
                                years_to_try = [p_year, p_year + 1]

                                for year in years_to_try:
                                    cursor.execute("""
                                        SELECT items_list
                                        FROM directory_vmp
                                        WHERE vmp_num_group = %s
                                        AND treatment_method = %s 
                                        AND year = %s
                                        LIMIT 1;
                                    """, (vmp_num_group_int, vmp_text_meth, year))
                                    result = cursor.fetchone()
                                    if result and result.get('items_list'):
                                        break  # Нашли — выходим из цикла

                                if result and result.get('items_list'):
                                    items_list = result['items_list']
                                    finance_hosp = str(row.get('finance_hosp') or '').strip()
                                    items_list_VMP = f"{finance_hosp} {items_list}" if finance_hosp else items_list                                
                                
                                
                                else:
                                
                                
                                    items_list = None
                                    items_list_VMP = None
                                    print(f"⚠️ Не найдено совпадение для vmp_num_group={vmp_num_group_int}, vmp_name={vmp_typ_vmp_str}, year={p_year} и year+1={p_year + 1}")
                                    
                            list_vmp = get_surgery_short_name(cursor, p_year, items_list, vmp_num_group, None)
                            if int(vmp_num_group) == 64:
                                list_vmp_64 = get_surgery_short_name(cursor, p_year, items_list, vmp_num_group, hosp_list_opers)
                               
                                    
                    except (ValueError, TypeError):
                        # vmp_num_group не является числом — пропускаем
                        self._log(f"⚠️ vmp_num_group не может быть приведено к int: {vmp_num_group}")
                        vmp_num_group = None
                # Иначе — оставляем как None
                else:
                    finance_hosp = str(row.get('finance_hosp') or '').strip()
                    items_list_VMP = f"{finance_hosp} СМП"




                data = {
                    'number_year': number_year,
                    'department_id': department_id,
                    'full_name': anonymize_name(row['full_name']),
                    'source_id': source_id,
                    'medical_record_number': medical_record_number,
                    'discharge_date': discharge_date,
                    'rn': row['rn'],
                    'ter_str': row['ter_str'],
                    'subj_str': row['subj_str'],
                    'adr_live_code': row['adr_live_code'],
                    'subj_live_code': row['subj_live_code'],
                    'pat_adr_live': row['pat_adr_live'],
                    'vl_dat1': row['vl_dat1'],
                    'p_sex': row['p_sex'],
                    'p_bd': row['p_bd'],
                    'p_age': p_age,
                    'p_soc': row['p_soc'],
                    'p_privs': row['p_privs'],
                    'diag_osn': row['diag_osn'],
                    'vr_typ_obr': row['vr_typ_obr'],
                    'typ_help_code': row['typ_help_code'],
                    'typ_help_text': row['typ_help_text'],
                    'form_hosp': row['form_hosp'],
                    'typ_stac_hosp': row['typ_stac_hosp'],
                    'prof_hosp': row['prof_hosp'],
                    'vl_depprof_text': row['vl_depprof_text'],
                    'depprof_code': row['depprof_code'],
                    'prof_bed': row['prof_bed'],
                    'dat_hir_lech': row['dat_hir_lech'],
                    'vr_dat': row['vr_dat'],
                    'diag_osn_hosp': row['diag_osn_hosp'],
                    'result_hosp': row['result_hosp'],
                    'ish_hosp': row['ish_hosp'],
                    'cnt_days_before_hir': row['cnt_days_before_hir'],
                    'cnt_days_after_hir': row['cnt_days_after_hir'],
                    'finance_hosp': row['finance_hosp'],
                    'oper_vmp': row['oper_vmp'],
                    'hosp_list_opers': row['hosp_list_opers'],
                    'opers1': row['opers1'],
                    'name_opers1': row['name_opers1'],
                    'opers_2': row['opers_2'],
                    'name_opers_2': row['name_opers_2'],
                    'exst_osl_after_oper': row['exst_osl_after_oper'],
                    'vmp_num_vis': row['vmp_num_vis'],
                    'vmp_num_group': row['vmp_num_group'],
                    'vmp_typ_vmp': row['vmp_typ_vmp'],
                    'vmp_text_meth': row['vmp_text_meth'],
                    'mp_num_group': row['mp_num_group'],
                    'mp_group_ksg': row['mp_group_ksg'],
                    'mp_text_servs': row['mp_text_servs'],
                    'items_list': items_list,
                    'items_list_VMP': items_list_VMP,
                    'inobl': inobl,
                    'list_vmp': list_vmp,
                    'list_vmp_64': list_vmp_64,
                    'date_report': date_report,
                    'hosp_year': hosp_year
                }
                



                # Замена NaN/None на NULL   
                for k, v in data.items():
                    if pd.isna(v) or v == 'nan' or v == '<NA>':
                        data[k] = None

                # === Логика обновления ===
                if existing:
                    if existing['vr_typ_obr'] is not None and existing['vr_typ_obr'] != '' and 1==2:
                        self._log(f"ℹ️ Запись для ИБ={medical_record_number}, год={discharge_year} уже обработана. Пропускаем.")
                        continue
                    else:
                        # Обновляем
                        update_query = """
                            UPDATE patient_case SET
                                rn = %(rn)s, ter_str = %(ter_str)s, subj_str = %(subj_str)s,
                                adr_live_code = %(adr_live_code)s, subj_live_code = %(subj_live_code)s,
                                pat_adr_live = %(pat_adr_live)s, vl_dat1 = %(vl_dat1)s, p_sex = %(p_sex)s,
                                p_bd = %(p_bd)s, p_age = %(p_age)s, p_soc = %(p_soc)s, p_privs = %(p_privs)s,
                                diag_osn = %(diag_osn)s, vr_typ_obr = %(vr_typ_obr)s,
                                typ_help_code = %(typ_help_code)s, typ_help_text = %(typ_help_text)s,
                                form_hosp = %(form_hosp)s, typ_stac_hosp = %(typ_stac_hosp)s,
                                prof_hosp = %(prof_hosp)s, vl_depprof_text = %(vl_depprof_text)s,
                                depprof_code = %(depprof_code)s, prof_bed = %(prof_bed)s,
                                dat_hir_lech = %(dat_hir_lech)s, vr_dat = %(vr_dat)s,
                                diag_osn_hosp = %(diag_osn_hosp)s, result_hosp = %(result_hosp)s,
                                ish_hosp = %(ish_hosp)s, cnt_days_before_hir = %(cnt_days_before_hir)s,
                                cnt_days_after_hir = %(cnt_days_after_hir)s, finance_hosp = %(finance_hosp)s,
                                oper_vmp = %(oper_vmp)s, hosp_list_opers = %(hosp_list_opers)s,
                                opers1 = %(opers1)s, name_opers1 = %(name_opers1)s,
                                opers_2 = %(opers_2)s, name_opers_2 = %(name_opers_2)s,
                                exst_osl_after_oper = %(exst_osl_after_oper)s, vmp_num_vis = %(vmp_num_vis)s,
                                vmp_num_group = %(vmp_num_group)s, vmp_typ_vmp = %(vmp_typ_vmp)s,
                                vmp_text_meth = %(vmp_text_meth)s, mp_num_group = %(mp_num_group)s,
                                mp_group_ksg = %(mp_group_ksg)s, mp_text_servs = %(mp_text_servs)s,
                                updated_at = NOW(), items_list = %(items_list)s, items_list_VMP = %(items_list_VMP)s,
                                inobl = %(inobl)s, list_vmp = %(list_vmp)s, list_vmp_64 = %(list_vmp_64)s,
                                date_report = %(date_report)s, hosp_year = %(hosp_year)s
                            WHERE number_year = %(number_year)s;
                        """
                        cursor.execute(update_query, {
                            **data,
                            'discharge_year': discharge_year
                        })
                        self._log(f"🔄 Обновлено: ИБ={medical_record_number}, год={discharge_year}")
                else:
                    # Вставка новой записи
                    insert_query = """
                        INSERT INTO patient_case (
                            number_year, department_id, source_id,
                            full_name, medical_record_number, discharge_date,
                            rn, ter_str, subj_str, adr_live_code, subj_live_code, pat_adr_live,
                            vl_dat1, p_sex, p_bd, p_age, p_soc, p_privs, diag_osn, vr_typ_obr,
                            typ_help_code, typ_help_text, form_hosp, typ_stac_hosp, prof_hosp,
                            vl_depprof_text, depprof_code, prof_bed, dat_hir_lech, vr_dat,
                            diag_osn_hosp, result_hosp, ish_hosp, cnt_days_before_hir, cnt_days_after_hir,
                            finance_hosp, oper_vmp, hosp_list_opers, opers1, name_opers1,
                            opers_2, name_opers_2, exst_osl_after_oper, vmp_num_vis, vmp_num_group,
                            vmp_typ_vmp, vmp_text_meth, mp_num_group, mp_group_ksg, mp_text_servs, items_list, 
                            items_list_VMP, inobl, list_vmp, list_vmp_64, date_report, hosp_year
                        ) VALUES (
                            %(number_year)s, %(department_id)s, %(source_id)s, 
                            %(full_name)s, %(medical_record_number)s, %(discharge_date)s,
                            %(rn)s, %(ter_str)s, %(subj_str)s, %(adr_live_code)s, %(subj_live_code)s, %(pat_adr_live)s,
                            %(vl_dat1)s, %(p_sex)s, %(p_bd)s, %(p_age)s, %(p_soc)s, %(p_privs)s, %(diag_osn)s, %(vr_typ_obr)s,
                            %(typ_help_code)s, %(typ_help_text)s, %(form_hosp)s, %(typ_stac_hosp)s, %(prof_hosp)s,
                            %(vl_depprof_text)s, %(depprof_code)s, %(prof_bed)s, %(dat_hir_lech)s, %(vr_dat)s,
                            %(diag_osn_hosp)s, %(result_hosp)s, %(ish_hosp)s, %(cnt_days_before_hir)s, %(cnt_days_after_hir)s,
                            %(finance_hosp)s, %(oper_vmp)s, %(hosp_list_opers)s, %(opers1)s, %(name_opers1)s,
                            %(opers_2)s, %(name_opers_2)s, %(exst_osl_after_oper)s, %(vmp_num_vis)s, %(vmp_num_group)s,
                            %(vmp_typ_vmp)s, %(vmp_text_meth)s, %(mp_num_group)s, %(mp_group_ksg)s, %(mp_text_servs)s, %(items_list)s, 
                            %(items_list_VMP)s, %(inobl)s, %(list_vmp)s, %(list_vmp_64)s, %(date_report)s, %(hosp_year)s
                        );
                    """
                    cursor.execute(insert_query, data)
                    self._log(f"➕ Добавлено: ИБ={medical_record_number}, год={discharge_year}")



            conn.commit()
            self._log("✅ Загрузка реестра завершена.")
            self._log(f"📈 Итог: добавлено {inserted_count}, обновлено {updated_count}, пропущено {skipped_count}")
            if vmp_warnings:
                self._log(f"⚠️ Предупреждений ВМП: {vmp_warnings}")

            self._log("🔄 Приведение subj_live_code к каноническому виду...")
            self._fix_subj_live_code()

            return {
                "total": len(df),
                "inserted": inserted_count,
                "updated": updated_count,
                "skipped": skipped_count,
                "log": self.log
            }


        except Exception as e:
            self._log(f"❌ Ошибка при загрузке {file_path}: {e}")
            if conn:
                conn.rollback()
            return {
                "total": 0,
                "inserted": 0,
                "updated": 0,
                "skipped": 0,
                "log": self.log
            }
            
        finally:
            if conn:
                if cursor:
                    cursor.close()
                conn.close()
            return {
                "log": self.log
                }

# ============================================================
# КЛАСС ЗАГРУЗЧИКА ЗАТРАТ
# ============================================================

class CostDataLoader:
    def __init__(self, db_config: Dict[str, Any]):
        self.db_config = db_config
        self.log: List[str] = []  # собираем сообщения для пользователя

    def _log(self, msg: str):
        """Пишет в stdout (docker logs) и собирает для ответа API."""
        print(msg)
        self.log.append(msg)



    def get_department_id(self, cursor, name_of_bed_profile: str, division: str = '') -> int:
        """
        Получает id отделения по имени и подразделению. Если нет — создаёт.
        Приводит division к строке для совместимости с текстовым полем в БД.
        """
        if name_of_bed_profile is None:
            return None
        
        division_clean = str(division).strip() if division is not None else ''

        cursor.execute(
            """
            INSERT INTO department (name_of_bed_profile, division)
            VALUES (%s, %s)
            ON CONFLICT (name_of_bed_profile, division) DO NOTHING
            RETURNING id;
            """,
            (name_of_bed_profile, division_clean)
        )
        result = cursor.fetchone()
        if result:
            return result['id']

        cursor.execute(
            """
            SELECT id FROM department
            WHERE name_of_bed_profile = %s AND division = %s;
            """,
            (name_of_bed_profile, division_clean)
        )
        row = cursor.fetchone()
        if row:
            return row['id']
        else:
            raise ValueError(f"Department not found: name='{name_of_bed_profile}', division='{division_clean}'")



    def get_or_create_source(self, cursor, source_name: str) -> int:
        """Получает или создаёт источник."""
        cursor.execute("INSERT INTO source (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING id", (source_name,))
        result = cursor.fetchone()
        if result:
            return result['id']
        cursor.execute("SELECT id FROM source WHERE name = %s", (source_name,))
        return cursor.fetchone()['id']

    def get_or_create_terms_of_assistance(self, cursor, term: str) -> int:
        """Получает или создаёт условие оказания помощи."""
        cursor.execute("INSERT INTO terms_of_assistance (name) VALUES (%s) ON CONFLICT (name) DO NOTHING RETURNING id", (term,))
        result = cursor.fetchone()
        if result:
            return result['id']
        cursor.execute("SELECT id FROM terms_of_assistance WHERE name = %s", (term,))
        return cursor.fetchone()['id']

    
    def _make_number_year(self, row):
        mrn = row['medical_record_number']
        discharge = row['discharge_date']

        if pd.isna(mrn) or not mrn or str(mrn).strip().lower() in ('', 'nan'):
            return None
        if pd.isna(discharge) or not discharge:
            return None
        return f"{str(mrn).strip()}/{discharge.year}"    


    def load_cost_file(self, file_path: str, sheet_name: str = "результат"):
        """Загружает файл со стоимостью лечения, начиная с 10 строки."""
        conn = None
        cursor = None
        try:
            conn = psycopg2.connect(**self.db_config)
            cursor = conn.cursor(cursor_factory=RealDictCursor)
            self._log(f"✅ Подключено к БД для загрузки: {file_path}")

            # === Чтение Excel, начиная с 10 строки ===
            df = pd.read_excel(
                file_path,
                sheet_name=sheet_name,
                skiprows=8,  # Пропускаем 0–8 → 9-я строка (Excel 10) станет заголовком
                header=0     # Первая строка — заголовок
            )
            # self._log (df)

            # Удалить пустые строки
            df.dropna(how='all', inplace=True)

            # Переименование колонок (пример — адаптируйте под реальные названия)
            column_mapping = {
                'Unnamed: 3': 'full_name',
                'Unnamed: 4': 'ksg_code',
                'Unnamed: 5': 'vmp',
                'Unnamed: 6': 'medical_record_number',
                'Unnamed: 7': 'discharge_date',
                'Unnamed: 8': 'total_bed_days',
                'Unnamed: 9': 'aro_bed_days',
                'Unnamed: 10': 'total_cost_event',
                'Unnamed: 21': 'total_cost',
                'отделение': 'meds_ward_cost',
                'реанимация': 'meds_icu_cost',
                'Оперблок': 'meds_surgery_cost',
                'R-операционной': 'meds_postop_room_cost',
                'Прочие': 'meds_other_cost',
                'ОФД/УЗИ': 'para_clinic_usg_cost',
                'рентген': 'para_clinic_xray_cost',
                'КТ, МРТ': 'para_clinic_ct_mri_cost',
                'КДЛ': 'para_clinic_lab_cost',
                'Unnamed: 0': 'department_name',
                'Unnamed: 1': 'source_name',
                'Unnamed: 2': 'terms_of_assistance'
            }
            df = df.rename(columns=column_mapping)
            
            self._log(f"Колонки: {list(df.columns)}")

            
            self._log("Примеры значений в 'discharge_date':")
            self._log(str(df['discharge_date'].head().tolist()))

            # Приведение типов
            df['discharge_date'] = pd.to_datetime(df['discharge_date'],format='%d.%m.%Y %H:%M',  errors='coerce').dt.date
            #df['vmp'] = df['vmp'].astype(str).str.lower().isin(['да', 'true', '1', 'yes'])

            self._log("Примеры значений в 'discharge_date':")
            self._log(str(df['discharge_date'].head().tolist()))

            # Замена NaN на 0 для числовых полей
            numeric_cols = [
                'total_bed_days', 'aro_bed_days', 'total_cost', 'total_cost_event',
                'meds_ward_cost', 'meds_icu_cost', 'meds_surgery_cost',
                'meds_postop_room_cost', 'meds_other_cost',
                'para_clinic_usg_cost', 'para_clinic_xray_cost',
                'para_clinic_ct_mri_cost', 'para_clinic_lab_cost'
            ]
            for col in numeric_cols:
                df[col] = pd.to_numeric(df[col], errors='coerce').fillna(0)
                

            # print (df)

            # === Загрузка в БД ===
            insert_query = """
                INSERT INTO patient_case (
                    number_year, department_id, source_id, terms_of_assistance_id,
                    full_name, ksg_code, vmp, medical_record_number, discharge_date,
                    total_bed_days, aro_bed_days, total_cost, total_cost_event,
                    meds_ward_cost, meds_icu_cost, meds_surgery_cost, meds_postop_room_cost, meds_other_cost,
                    para_clinic_usg_cost, para_clinic_xray_cost, para_clinic_ct_mri_cost, para_clinic_lab_cost
                ) VALUES (
                    %(number_year)s, %(department_id)s, %(source_id)s, %(terms_of_assistance_id)s,
                    %(full_name)s, %(ksg_code)s, %(vmp)s, %(medical_record_number)s, %(discharge_date)s,
                    %(total_bed_days)s, %(aro_bed_days)s, %(total_cost)s,  %(total_cost_event)s,
                    %(meds_ward_cost)s, %(meds_icu_cost)s, %(meds_surgery_cost)s, %(meds_postop_room_cost)s, %(meds_other_cost)s,
                    %(para_clinic_usg_cost)s, %(para_clinic_xray_cost)s, %(para_clinic_ct_mri_cost)s, %(para_clinic_lab_cost)s
                )
                ON CONFLICT (number_year) DO UPDATE SET
                    full_name = EXCLUDED.full_name,
                    discharge_date = EXCLUDED.discharge_date,
                    total_cost = EXCLUDED.total_cost,
                    updated_at = NOW();
            """

            inserted_count = 0
            updated_count = 0
            skipped_count = 0
            vmp_warnings = 0
            
            for idx, row in df.iterrows():
                # Получаем ID справочников
                try:
                    department_id = self.get_department_id(cursor, row['department_name'])
                    source_id = self.get_or_create_source(cursor, row['source_name'])
                    terms_id = self.get_or_create_terms_of_assistance(cursor, row['terms_of_assistance'])
                    number_year = self._make_number_year(row)
                except Exception as e:
                    self._log(f"⚠️ Ошибка получения ID для строки: {e}")
                    vmp_warnings += 1
                    continue

                # === Проверка существования записи по number_year ===
                cursor.execute("""
                    SELECT id, terms_of_assistance_id 
                    FROM patient_case 
                    WHERE number_year = %s;
                """, (number_year,))
                existing = cursor.fetchone()

                data = {
                    'number_year': number_year,
                    'department_id': department_id,
                    'source_id': source_id,
                    'terms_of_assistance_id': terms_id,
                    'full_name': anonymize_name(row['full_name']),
                    'ksg_code': row['ksg_code'],
                    'vmp': row['vmp'],
                    'medical_record_number': row['medical_record_number'],
                    'discharge_date': row['discharge_date'],
                    'total_bed_days': row['total_bed_days'],
                    'aro_bed_days': row['aro_bed_days'],
                    'total_cost': row['total_cost'],
                    'total_cost_event': row['total_cost_event'],
                    'meds_ward_cost': row['meds_ward_cost'],
                    'meds_icu_cost': row['meds_icu_cost'],
                    'meds_surgery_cost': row['meds_surgery_cost'],
                    'meds_postop_room_cost': row['meds_postop_room_cost'],
                    'meds_other_cost': row['meds_other_cost'],
                    'para_clinic_usg_cost': row['para_clinic_usg_cost'],
                    'para_clinic_xray_cost': row['para_clinic_xray_cost'],
                    'para_clinic_ct_mri_cost': row['para_clinic_ct_mri_cost'],
                    'para_clinic_lab_cost': row['para_clinic_lab_cost'],
                }

                if existing:
                    if existing['terms_of_assistance_id'] is not None:
                        self._log(f"ℹ️ Пропущено: данные уже есть для number_year={number_year}")
                        skipped_count += 1
                        continue
                    else:
                        # Обновляем поля, где terms_of_assistance_id был NULL
                        update_query = """
                            UPDATE patient_case SET
                                terms_of_assistance_id = %(terms_of_assistance_id)s,
                                ksg_code = %(ksg_code)s,
                                vmp = %(vmp)s,
                                total_bed_days = %(total_bed_days)s,
                                aro_bed_days = %(aro_bed_days)s,
                                total_cost = %(total_cost)s,
                                total_cost_event = %(total_cost_event)s,
                                meds_ward_cost = %(meds_ward_cost)s,
                                meds_icu_cost = %(meds_icu_cost)s,
                                meds_surgery_cost = %(meds_surgery_cost)s,
                                meds_postop_room_cost = %(meds_postop_room_cost)s,
                                meds_other_cost = %(meds_other_cost)s,
                                para_clinic_usg_cost = %(para_clinic_usg_cost)s,
                                para_clinic_xray_cost = %(para_clinic_xray_cost)s,
                                para_clinic_ct_mri_cost = %(para_clinic_ct_mri_cost)s,
                                para_clinic_lab_cost = %(para_clinic_lab_cost)s,
                                updated_at = NOW()
                            WHERE number_year = %(number_year)s;
                        """
                        cursor.execute(update_query, data)
                        self._log(f"🔄 Обновлено (дозагружены данные): number_year={number_year}")
                        updated_count +=1
                else:
                    # Вставка новой записи
                    insert_query = """
                        INSERT INTO patient_case (
                            number_year, department_id, source_id, terms_of_assistance_id,
                            full_name, ksg_code, vmp, medical_record_number, discharge_date,
                            total_bed_days, aro_bed_days, total_cost, total_cost_event,
                            meds_ward_cost, meds_icu_cost, meds_surgery_cost, meds_postop_room_cost, meds_other_cost,
                            para_clinic_usg_cost, para_clinic_xray_cost, para_clinic_ct_mri_cost, para_clinic_lab_cost
                        ) VALUES (
                            %(number_year)s, %(department_id)s, %(source_id)s, %(terms_of_assistance_id)s,
                            %(full_name)s, %(ksg_code)s, %(vmp)s, %(medical_record_number)s, %(discharge_date)s,
                            %(total_bed_days)s, %(aro_bed_days)s, %(total_cost)s, %(total_cost_event)s,
                            %(meds_ward_cost)s, %(meds_icu_cost)s, %(meds_surgery_cost)s, %(meds_postop_room_cost)s, %(meds_other_cost)s,
                            %(para_clinic_usg_cost)s, %(para_clinic_xray_cost)s, %(para_clinic_ct_mri_cost)s, %(para_clinic_lab_cost)s
                        );
                    """
                    cursor.execute(insert_query, data)
                    self._log(f"➕ Добавлено: number_year={number_year}")
                    inserted_count +=1

            conn.commit()
            self._log(f"✅ Файл со стоимостью успешно загружен: {file_path}")

            return {
                "total": len(df),
                "inserted": inserted_count,
                "updated": updated_count,
                "skipped": skipped_count,
                "log": self.log
            }
            
        except Exception as e:
            print(f"❌ Ошибка при загрузке {file_path}: {e}")
            if conn:
                conn.rollback()
        finally:
            if conn:
                if cursor:
                    cursor.close()
                conn.close()
            



# ============================================================
# ТИПЫ ЗАГРУЖАЕМЫХ ФАЙЛОВ
# ============================================================

FILE_TYPES = {
    "daily_sheet": {
        "label": "Лист ежедневного учета",
        "comment": "Загрузка отчетов «ЛИСТ ЕЖЕДНЕВНОГО УЧЕТА ДВИЖЕНИЯ ПАЦИЕНТОВ И КОЕЧНОГО ФОНДА МЕДИЦИНСКОЙ ОРГАНИЗАЦИИ, ОКАЗЫВАЮЩЕЙ МЕДИЦИНСКУЮ ПОМОЩЬ В СТАЦИОНАРНЫХ УСЛОВИЯХ, В УСЛОВИЯХ ДНЕВНОГО СТАЦИОНАРА за период с»"
    },
    "meds_expense": {
        "label": "Расход ЛС, МИ по пролеченным больным",
        "comment": "Загрузка отчета «Расход ЛС, МИ по пролеченным больным»"
    },
    "reestr": {
        "label": "Реестр случаев",
        "comment": "Основной отчет. Реестр случаев"
    }
}


# ============================================================
# Flask API
# ============================================================

DB_CONFIG = {
    "host": os.environ.get("PG_HOST", "postgres"),
    "port": int(os.environ.get("PG_PORT", "5432")),
    "user": os.environ.get("PG_USER", "pg-user"),
    "database": os.environ.get("PG_DB", "pg-us-db"),
    "password": os.environ.get("PG_PASSWORD", ""),
}


@app.route("/api/internal/v1/data-loader/upload", methods=["POST"])
def upload_file():
    if "file" not in request.files:
        return jsonify({"message": "Файл не передан"}), 400

    file = request.files["file"]
    # sheet_name — отдельное поле, НЕ tableName
    sheet_name = request.form.get("sheet_name", "Данные")
    file_type = (request.form.get("file_type", "reestr") or "reestr").strip()
    connection_id = request.form.get("connectionId")

    app.logger.info("upload: file_type=%r filename=%r", file_type, file.filename)

    if not file.filename:
        return jsonify({"message": "Имя файла пустое"}), 400

    suffix = os.path.splitext(file.filename)[1] or ".xlsx"
    with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
        file.save(tmp.name)
        tmp_path = tmp.name

    try:
        # Параметры БД берём из подключения DataLens (или серверного дефолта).
        db_config = resolve_db_config(connection_id)

        if file_type == "reestr":
            loader = ReestrEventLoader(db_config)
            result = loader.load_reestr_file(tmp_path, sheet_name=sheet_name)
        elif file_type == "meds_expense":
            loader = CostDataLoader(db_config)
            result = loader.load_cost_file(tmp_path, sheet_name=sheet_name)
        elif file_type in ANKETA_TABLES:
            loader = AnketaCsvLoader(db_config)
            result = loader.load(ANKETA_TABLES[file_type], tmp_path)
        elif file_type == "ldp_report":
            loader = LdpReportLoader(db_config)
            result = loader.load(tmp_path, request.form.get("year"))
        else:
            return jsonify({"message": f"Неизвестный тип файла: {file_type}"}), 400

        result = result or {}
        return jsonify({
            "message": "Файл обработан",
            "rows": result.get("total", 0),
            "inserted": result.get("inserted", 0),
            "updated": result.get("updated", 0),
            "skipped": result.get("skipped", 0),
            "log": result.get("log", [])
        })
    except PlansConnectionError as exc:
        return jsonify({"message": str(exc), "log": []}), 400
    except Exception as e:
        return jsonify({"message": f"Ошибка: {str(e)}", "log": []}), 500
    finally:
        os.unlink(tmp_path)


# ============================================================
# ПЛАНЫ (planmp, planvmpfb, plane_other)
# ============================================================

# US-база DataLens (pg-us-db) — для чтения параметров подключений.
US_DB_HOST = os.environ.get("US_DB_HOST", "postgres")
US_DB_PORT = os.environ.get("US_DB_PORT", "5432")
US_DB_NAME = os.environ.get("US_DB_NAME", "pg-us-db")
US_DB_USER = os.environ.get("US_DB_USER", "pg-user")
US_DB_PASSWORD = os.environ.get("US_DB_PASSWORD", "postgres")
CONTROL_API_CRYPTO_KEY = os.environ.get("CONTROL_API_CRYPTO_KEY", "")

_plans_conn_cache: Dict[str, Any] = {}


def get_us_db_connection():
    """Подключение к US-базе DataLens (для чтения параметров подключений)."""
    return psycopg2.connect(
        host=US_DB_HOST,
        port=US_DB_PORT,
        dbname=US_DB_NAME,
        user=US_DB_USER,
        password=US_DB_PASSWORD,
    )


class PlansConnectionError(Exception):
    """Ошибка получения параметров подключения к БД планов."""


def _env_db_params():
    """Параметры подключения к БД из переменных окружения (фолбэк)."""
    return {
        "host": os.environ.get("PLANS_DB_HOST") or os.environ.get("PG_HOST") or "postgres",
        "port": os.environ.get("PLANS_DB_PORT") or os.environ.get("PG_PORT") or "5432",
        "database": os.environ.get("PLANS_DB_NAME") or os.environ.get("PG_DB") or "database_cardio",
        "user": os.environ.get("PLANS_DB_USER") or os.environ.get("PG_USER") or "pg-user",
        "password": os.environ.get("PLANS_DB_PASSWORD") or os.environ.get("PG_PASSWORD") or "",
    }


def _decrypt_password(value):
    """Расшифровывает пароль подключения ключом control-api."""
    if not value or not CONTROL_API_CRYPTO_KEY:
        return ""
    key = CONTROL_API_CRYPTO_KEY.encode() if isinstance(CONTROL_API_CRYPTO_KEY, str) else CONTROL_API_CRYPTO_KEY
    try:
        return Fernet(key).decrypt(value.encode()).decode()
    except Exception:  # noqa: BLE001
        app.logger.exception("Не удалось расшифровать пароль подключения")
        return ""


def _resolve_connection_params(connection_id):
    """Читает параметры подключения из US-базы (аналогично hand-data-api)."""
    us_conn = get_us_db_connection()
    try:
        with us_conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                """
                SELECT r.data->>'host'      as host,
                       r.data->>'port'      as port,
                       r.data->>'db_name'   as database,
                       r.data->>'username'  as username,
                       e.unversioned_data->'password'->>'cypher_text' as enc_password,
                       r.data->>'db_password' as data_db_password,
                       r.data->>'password'    as data_password
                FROM entries e
                JOIN revisions r ON r.rev_id = COALESCE(e.saved_id, e.published_id)
                WHERE e.entry_id = %s::bigint
                  AND e.is_deleted = false
                """,
                (connection_id,),
            )
            row = cur.fetchone()
            if not row:
                raise PlansConnectionError(f"Подключение {connection_id} не найдено")
    finally:
        us_conn.close()

    # Пароль: сначала зашифрованный из unversioned_data, затем возможные
    # альтернативные ключи из метаданных ревизии (db_password/password).
    password = _decrypt_password(row.get("enc_password"))
    if not password:
        for alt in (row.get("data_db_password"), row.get("data_password")):
            if alt:
                password = _decrypt_password(alt) or alt
                if password:
                    break

    return {
        "host": row["host"] or "localhost",
        "port": row["port"] or "5432",
        "database": row["database"] or "",
        "user": row["username"] or "",
        "password": password,
    }


def resolve_db_config(connection_id=None):
    """Параметры подключения к БД (host/port/database/user/password).

    Берутся из подключения DataLens (US-база) по connection_id или из
    DEFAULT_CONNECTION_ID; если пароль получить не удалось — фолбэк на
    переменные окружения PLANS_DB_*/PG_*.
    """
    if not connection_id:
        # Единый серверный дефолт подключения (для всех пользователей).
        connection_id = os.environ.get("DEFAULT_CONNECTION_ID") or None

    if not connection_id:
        params = _env_db_params()
        app.logger.info(
            "db conn: env fallback, keys=%s, password set: %s",
            list(params.keys()),
            bool(params.get("password")),
        )
        return params

    if connection_id in _plans_conn_cache:
        params = dict(_plans_conn_cache[connection_id])
    else:
        params = _resolve_connection_params(connection_id)
        _plans_conn_cache[connection_id] = dict(params)

    app.logger.info(
        "db conn: id=%s keys=%s, password set: %s",
        connection_id,
        list(params.keys()),
        bool(params.get("password")),
    )

    if not params.get("password"):
        env_params = _env_db_params()
        if env_params.get("password"):
            app.logger.warning(
                "db conn: id=%s пароль из метаданных пуст, использую PLANS_DB_PASSWORD",
                connection_id,
            )
            params["password"] = env_params["password"]

    if not params.get("password"):
        raise PlansConnectionError(
            "Не удалось получить пароль подключения к базе "
            "(ни из метаданных DataLens, ни из PLANS_DB_PASSWORD)"
        )

    return params


def get_plans_connection(connection_id=None):
    """Соединение с БД, в которой лежат таблицы планов."""
    return psycopg2.connect(**resolve_db_config(connection_id))


@app.errorhandler(PlansConnectionError)
def handle_plans_connection_error(exc):
    # Ошибки подключения отдаём как 400 с понятным сообщением, а не 500.
    return jsonify({"message": str(exc)}), 400


PLAN_TABLES = {
    "planmp": {
        "table": "planmp",
        "key_fields": ["items_list_vmp"],
        "fields": ["items_list_vmp", "p_count"],
        "int_fields": ["p_count"],
    },
    "planvmpfb": {
        "table": "planvmpfb",
        "key_fields": ["group_vmp", "type_vmp", "list_vmp"],
        "fields": ["group_vmp", "type_vmp", "list_vmp", "p_count"],
        "int_fields": ["group_vmp", "p_count"],
    },
    "plane_other": {
        "table": "plane_other",
        "key_fields": ["name", "type_plane"],
        "fields": ["name", "type_plane", "p_count"],
        "int_fields": ["p_count"],
    },
}


def _plan_norm(value):
    if value is None:
        return None
    if isinstance(value, str):
        value = value.strip()
        return value if value != "" else None
    return value


def _plan_key_tuple(row, key_fields):
    return tuple(_plan_norm(row.get(k)) for k in key_fields)


def _plan_normalize(cfg, row):
    """Приводит поля строки к нужным типам. Возвращает (values, error)."""
    values = {}
    for f in cfg["fields"]:
        v = row.get(f)
        if isinstance(v, str):
            v = v.strip()
        if f in cfg["int_fields"]:
            if v in (None, ""):
                v = None
            else:
                try:
                    v = int(v)
                except (TypeError, ValueError):
                    return None, f"поле «{f}» должно быть числом"
        elif v == "":
            v = None
        values[f] = v

    for k in cfg["key_fields"]:
        if values.get(k) is None:
            return None, f"не заполнено обязательное поле «{k}»"
    if values.get("p_count") is None:
        return None, "не заполнено количество (p_count)"
    return values, None


def _plan_fetch(cursor, cfg, year):
    """Возвращает (prev_year, rows, prev_rows, next_year_has_data)."""
    key_fields = cfg["key_fields"]
    prev_year = year - 1

    cursor.execute(
        sql.SQL("SELECT {} FROM {} WHERE year = %s ORDER BY id").format(
            sql.SQL(", ").join(
                sql.Identifier(c) for c in ["id"] + cfg["fields"] + ["year"]
            ),
            sql.Identifier(cfg["table"]),
        ),
        (year,),
    )
    rows = [dict(r) for r in cursor.fetchall()]

    cursor.execute(
        sql.SQL("SELECT {}, p_count FROM {} WHERE year = %s").format(
            sql.SQL(", ").join(sql.Identifier(c) for c in key_fields),
            sql.Identifier(cfg["table"]),
        ),
        (prev_year,),
    )
    prev_rows = [dict(r) for r in cursor.fetchall()]
    prev_map = {_plan_key_tuple(r, key_fields): r["p_count"] for r in prev_rows}

    for r in rows:
        r["prev_count"] = prev_map.get(_plan_key_tuple(r, key_fields))

    cursor.execute(
        sql.SQL("SELECT COUNT(*) AS cnt FROM {} WHERE year = %s").format(
            sql.Identifier(cfg["table"])
        ),
        (year + 1,),
    )
    next_year_has_data = cursor.fetchone()["cnt"] > 0

    return prev_year, rows, prev_rows, next_year_has_data


def _plan_find_id(cursor, cfg, values, year):
    where = sql.SQL(" AND ").join(
        sql.SQL("{} IS NOT DISTINCT FROM %s").format(sql.Identifier(k))
        for k in cfg["key_fields"]
    )
    cursor.execute(
        sql.SQL("SELECT id FROM {} WHERE {} AND year = %s").format(
            sql.Identifier(cfg["table"]), where
        ),
        [values[k] for k in cfg["key_fields"]] + [year],
    )
    found = cursor.fetchone()
    return found["id"] if found else None


def _plan_update(cursor, cfg, row_id, values):
    set_sql = sql.SQL(", ").join(
        sql.SQL("{} = %s").format(sql.Identifier(f)) for f in cfg["fields"]
    )
    cursor.execute(
        sql.SQL("UPDATE {} SET {}, updated_at = now() WHERE id = %s").format(
            sql.Identifier(cfg["table"]), set_sql
        ),
        [values[f] for f in cfg["fields"]] + [row_id],
    )


def _sync_plan_sequences(cursor):
    """Выравнивает последовательности id с фактическими максимальными id.

    Данные в таблицы планов могли вставляться с явно заданными id, из-за чего
    последовательность «отстаёт» и вставка новых строк падает с duplicate key.
    """
    for cfg in PLAN_TABLES.values():
        cursor.execute(
            sql.SQL(
                "SELECT setval(pg_get_serial_sequence(%s, 'id'), "
                "GREATEST((SELECT COALESCE(MAX(id), 0) FROM {}), 1))"
            ).format(sql.Identifier(cfg["table"])),
            (cfg["table"],),
        )


def _plan_insert(cursor, cfg, values, year):
    cols = cfg["fields"] + ["year"]
    cursor.execute(
        sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
            sql.Identifier(cfg["table"]),
            sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            sql.SQL(", ").join(sql.Placeholder() for _ in cols),
        ),
        [values[f] for f in cfg["fields"]] + [year],
    )


@app.route("/api/internal/v1/data-loader/plans/<table_name>", methods=["GET"])
def get_plans(table_name):
    cfg = PLAN_TABLES.get(table_name)
    if not cfg:
        return jsonify({"message": f"Неизвестная таблица: {table_name}"}), 404

    year = request.args.get("year", type=int) or typedate.today().year
    connection_id = request.args.get("connectionId")

    conn = get_plans_connection(connection_id)
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            prev_year, rows, prev_rows, next_has_data = _plan_fetch(cur, cfg, year)
        return jsonify({
            "table": table_name,
            "year": year,
            "prev_year": prev_year,
            "rows": rows,
            "prev_rows": prev_rows,
            "next_year_has_data": next_has_data,
        })
    except Exception as exc:  # noqa: BLE001
        app.logger.exception("Ошибка получения плана %s за %s", table_name, year)
        return jsonify({"message": f"Ошибка получения плана: {exc}"}), 500
    finally:
        conn.close()


@app.route("/api/internal/v1/data-loader/plans/<table_name>", methods=["PUT"])
def save_plans(table_name):
    cfg = PLAN_TABLES.get(table_name)
    if not cfg:
        return jsonify({"message": f"Неизвестная таблица: {table_name}"}), 404

    data = request.get_json(silent=True) or {}
    year = int(data.get("year") or typedate.today().year)
    rows = data.get("rows") or []
    connection_id = data.get("connectionId")

    conn = get_plans_connection(connection_id)
    errors = []
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _sync_plan_sequences(cur)
            for idx, row in enumerate(rows):
                values, error = _plan_normalize(cfg, row)
                if error:
                    errors.append(f"Строка {idx + 1}: {error}")
                    continue

                row_id = row.get("id")
                if row_id:
                    _plan_update(cur, cfg, row_id, values)
                else:
                    existing = _plan_find_id(cur, cfg, values, year)
                    if existing:
                        _plan_update(cur, cfg, existing, values)
                    else:
                        _plan_insert(cur, cfg, values, year)

            if errors:
                conn.rollback()
                return jsonify({"message": "Не удалось сохранить план", "errors": errors}), 400

            conn.commit()
            prev_year, result_rows, prev_rows, next_has_data = _plan_fetch(cur, cfg, year)

        return jsonify({
            "message": "План сохранён",
            "table": table_name,
            "year": year,
            "prev_year": prev_year,
            "rows": result_rows,
            "prev_rows": prev_rows,
            "next_year_has_data": next_has_data,
        })
    except Exception as exc:
        conn.rollback()
        return jsonify({"message": f"Ошибка сохранения: {exc}"}), 500
    finally:
        conn.close()


@app.route("/api/internal/v1/data-loader/plans/<table_name>/<int:row_id>", methods=["DELETE"])
def delete_plan(table_name, row_id):
    cfg = PLAN_TABLES.get(table_name)
    if not cfg:
        return jsonify({"message": f"Неизвестная таблица: {table_name}"}), 404

    connection_id = request.args.get("connectionId")

    conn = get_plans_connection(connection_id)
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                sql.SQL("DELETE FROM {} WHERE id = %s").format(sql.Identifier(cfg["table"])),
                (row_id,),
            )
            deleted = cur.rowcount
            conn.commit()
        if not deleted:
            return jsonify({"message": "Запись не найдена"}), 404
        return jsonify({"message": "Запись удалена", "deleted": deleted})
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        app.logger.exception("Ошибка удаления плана %s id=%s", table_name, row_id)
        return jsonify({"message": f"Ошибка удаления: {exc}"}), 500
    finally:
        conn.close()


@app.route("/api/internal/v1/data-loader/plans/<table_name>/copy", methods=["POST"])
def copy_plans(table_name):
    cfg = PLAN_TABLES.get(table_name)
    if not cfg:
        return jsonify({"message": f"Неизвестная таблица: {table_name}"}), 404

    data = request.get_json(silent=True) or {}
    from_year = int(data.get("from_year") or typedate.today().year)
    to_year = from_year + 1
    connection_id = data.get("connectionId")

    conn = get_plans_connection(connection_id)
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            _sync_plan_sequences(cur)
            cur.execute(
                sql.SQL("SELECT COUNT(*) AS cnt FROM {} WHERE year = %s").format(
                    sql.Identifier(cfg["table"])
                ),
                (to_year,),
            )
            if cur.fetchone()["cnt"] > 0:
                return jsonify({
                    "message": f"На {to_year} год уже есть данные. Копирование отключено.",
                }), 409

            cur.execute(
                sql.SQL("SELECT {} FROM {} WHERE year = %s ORDER BY id").format(
                    sql.SQL(", ").join(sql.Identifier(c) for c in cfg["fields"]),
                    sql.Identifier(cfg["table"]),
                ),
                (from_year,),
            )
            source_rows = [dict(r) for r in cur.fetchall()]

            inserted = 0
            for row in source_rows:
                values, error = _plan_normalize(cfg, row)
                if error:
                    continue
                if _plan_find_id(cur, cfg, values, to_year):
                    continue
                _plan_insert(cur, cfg, values, to_year)
                inserted += 1

            conn.commit()
            _, result_rows, prev_rows, next_has_data = _plan_fetch(cur, cfg, to_year)

        return jsonify({
            "message": f"Скопировано {inserted} позиций",
            "table": table_name,
            "from_year": from_year,
            "to_year": to_year,
            "year": to_year,
            "inserted": inserted,
            "rows": result_rows,
            "prev_rows": prev_rows,
            "next_year_has_data": next_has_data,
        })
    except Exception as exc:
        conn.rollback()
        return jsonify({"message": f"Ошибка копирования: {exc}"}), 500
    finally:
        conn.close()


@app.route("/api/internal/v1/data-loader/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


# ============================================================
# АНКЕТЫ ПАЦИЕНТОВ (амбулаторная / стационарная)
# ============================================================

# Соответствие типа загружаемого файла (file_type из формы) и таблицы-приёмника.
ANKETA_TABLES = {
    "anketa_ambulatory": "anketa_ambulatory",
    "anketa_stationary": "anketa_stationary",
}

# Транслитерация кириллицы для формирования безопасных имён колонок.
_TRANSLIT = {
    'а': 'a', 'б': 'b', 'в': 'v', 'г': 'g', 'д': 'd', 'е': 'e', 'ё': 'e',
    'ж': 'zh', 'з': 'z', 'и': 'i', 'й': 'y', 'к': 'k', 'л': 'l', 'м': 'm',
    'н': 'n', 'о': 'o', 'п': 'p', 'р': 'r', 'с': 's', 'т': 't', 'у': 'u',
    'ф': 'f', 'х': 'h', 'ц': 'c', 'ч': 'ch', 'ш': 'sh', 'щ': 'sch',
    'ъ': '', 'ы': 'y', 'ь': '', 'э': 'e', 'ю': 'yu', 'я': 'ya',
    'і': 'i', 'ї': 'i', 'є': 'e', 'ґ': 'g',
}


def _transliterate(value: str) -> str:
    return ''.join(_TRANSLIT.get(ch, ch) for ch in str(value).lower())


def _sanitize_column_name(header: str, index: int) -> str:
    """Преобразует заголовок CSV в безопасное имя колонки Postgres.

    Имя приводится к ASCII (транслитерация), недопустимые символы заменяются
    на «_», повторные подчёркивания схлопываются, длина ограничивается 60 символами.
    """
    cleaned = []
    for ch in _transliterate(header):
        if ch.isalnum() and ord(ch) < 128:
            cleaned.append(ch)
        else:
            cleaned.append('_')
    name = ''.join(cleaned)
    while '__' in name:
        name = name.replace('__', '_')
    name = name.strip('_')
    if not name:
        name = f'col_{index}'
    if name[0].isdigit():
        name = f'c_{name}'
    return name[:60]


def _dedupe_column_names(headers: List[str]) -> List[str]:
    """Формирует уникальные имена колонок, сохраняя исходный порядок."""
    result: List[str] = []
    used: Dict[str, int] = {}
    for i, header in enumerate(headers):
        base = _sanitize_column_name(header, i)
        if base not in used:
            used[base] = 1
            result.append(base)
        else:
            used[base] += 1
            candidate = f'{base}_{used[base]}'
            while candidate in used:
                used[base] += 1
                candidate = f'{base}_{used[base]}'
            used[candidate] = 1
            result.append(candidate)
    return result


class AnketaCsvLoader:
    """Загружает CSV-анкеты пациентов в отдельные таблицы.

<<<<<<< HEAD
    Таблицы создаются при первом запуске, повторная загрузка тех же строк
    не выполняется (уникальный ключ по колонке id + ON CONFLICT DO NOTHING).
=======
    Таблица создаётся при первом запуске (CREATE TABLE IF NOT EXISTS), при
    необходимости добавляются недостающие колонки. Повторная загрузка тех же
    строк не выполняется (уникальный ключ по колонке id + ON CONFLICT DO NOTHING).
>>>>>>> custom/main
    """

    def __init__(self, db_config: Dict[str, Any]):
        self.db_config = db_config
        self.log: List[str] = []

    def _log(self, msg: str):
        print(msg)
        self.log.append(msg)

    def load(self, table_name: str, file_path: str) -> Dict[str, Any]:
        result = {"total": 0, "inserted": 0, "skipped": 0, "log": self.log}
        conn = None
        cursor = None
        try:
            if not os.path.exists(file_path):
                self._log(f"❌ Файл не найден: {file_path}")
                return result

            self._log(f"📋 Чтение файла: {file_path}")
            df = pd.read_csv(
                file_path, dtype=str, keep_default_na=False, encoding='utf-8-sig'
            )
            df.dropna(how='all', inplace=True)
            result["total"] = len(df)

            headers = list(df.columns)
            if not headers:
                self._log("❌ В файле нет колонок")
                return result

            column_names = _dedupe_column_names(headers)
            # Первая колонка ("ID") становится ключом id.
            id_index = 0
            column_names[id_index] = 'id'
            data_columns = column_names[1:]

            self._log(
                f"📋 Колонок: {len(headers)}; ключ: id (из «{headers[id_index]}»)"
            )

            conn = psycopg2.connect(**self.db_config)
            cursor = conn.cursor()

            # Создаём таблицу, если её нет.
            columns_sql = sql.SQL(", ").join(
                [sql.SQL("{} TEXT").format(sql.Identifier(c)) for c in data_columns]
            )
            create_sql = sql.SQL("CREATE TABLE IF NOT EXISTS {} (id BIGINT PRIMARY KEY{})").format(
                sql.Identifier(table_name),
                sql.SQL(", ") + columns_sql if data_columns else sql.SQL(""),
            )
            cursor.execute(create_sql)
            # Гарантируем уникальность id (для уже существующих таблиц).
            cursor.execute(
                sql.SQL("CREATE UNIQUE INDEX IF NOT EXISTS {} ON {} (id)").format(
                    sql.Identifier(f"{table_name}_id_key"), sql.Identifier(table_name)
                )
            )
            # Добавляем недостающие колонки (на случай изменения анкеты).
            for c in data_columns:
                cursor.execute(
                    sql.SQL("ALTER TABLE {} ADD COLUMN IF NOT EXISTS {} TEXT").format(
                        sql.Identifier(table_name), sql.Identifier(c)
                    )
                )
            conn.commit()
            self._log(f"✅ Таблица {table_name} готова")

            insert_columns = ['id'] + data_columns
            insert_sql = sql.SQL("INSERT INTO {} ({}) VALUES ({}) ON CONFLICT (id) DO NOTHING").format(
                sql.Identifier(table_name),
                sql.SQL(", ").join([sql.Identifier(c) for c in insert_columns]),
                sql.SQL(", ").join([sql.Placeholder()] * len(insert_columns)),
            )

            inserted = 0
            skipped = 0
            for _, row in df.iterrows():
                raw_id = str(row[headers[id_index]]).strip()
                if not raw_id.isdigit():
                    skipped += 1
                    continue
                values: List[Any] = [int(raw_id)]
                for i in range(1, len(headers)):
                    value = str(row[headers[i]]).strip()
                    values.append(value if value != '' else None)
                cursor.execute(insert_sql, values)
                if cursor.rowcount == 1:
                    inserted += 1
                else:
                    skipped += 1
            conn.commit()

            result["inserted"] = inserted
            result["skipped"] = skipped
            self._log(
                f"✅ {table_name}: добавлено {inserted}, "
                f"пропущено (дубли/без id) {skipped} из {result['total']}"
            )
            return result
        except Exception as e:
            if conn:
                conn.rollback()
            self._log(f"❌ Ошибка загрузки {table_name}: {e}")
            raise
        finally:
            if conn:
                if cursor:
                    cursor.close()
                conn.close()


# ============================================================
# ОТЧЁТ ЛДП (критерии и квартальные показатели)
# ============================================================

LDP_TABLE = "ldp_report"


class LdpReportLoader:
    """Загружает отчёт ЛДП (Excel) в таблицу ldp_report.

    Каждый показатель по кварталу хранится отдельной строкой: поля
    ``quarter`` (номер квартала) и ``value`` (значение показателя).
    Таблица создаётся при первом запуске (CREATE TABLE IF NOT EXISTS).
    Повторная загрузка тех же критериев за тот же год и квартал не дублируется
    (уникальный ключ (year, criterion_number, quarter) + ON CONFLICT DO UPDATE).
    """

    def __init__(self, db_config: Dict[str, Any]):
        self.db_config = db_config
        self.log: List[str] = []

    def _log(self, msg: str):
        print(msg)
        self.log.append(msg)

    @staticmethod
    def _clean(value) -> Any:
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        text = str(value).strip()
        if text == '' or text.lower() == 'nan':
            return None
        return text

    def load(self, file_path: str, year) -> Dict[str, Any]:
        result = {"total": 0, "inserted": 0, "updated": 0, "skipped": 0, "log": self.log}

        year_str = str(year).strip() if year is not None else ''
        if not year_str.isdigit():
            raise ValueError("Не указан год загрузки отчёта ЛДП")
        year_int = int(year_str)

        conn = None
        cursor = None
        try:
            if not os.path.exists(file_path):
                self._log(f"❌ Файл не найден: {file_path}")
                return result

            self._log(f"📋 Чтение файла отчёта ЛДП: {file_path} (год {year_int})")
            xls = pd.ExcelFile(file_path)
            sheet = "Результаты" if "Результаты" in xls.sheet_names else xls.sheet_names[0]
            self._log(f"📋 Лист: «{sheet}»")

            # Первая строка — заголовок, данные со второй строки.
            df = pd.read_excel(file_path, sheet_name=sheet, header=None, dtype=object)
            data = df.iloc[1:]

            conn = psycopg2.connect(**self.db_config)
            cursor = conn.cursor()

            # Проверяем существование таблицы. Если это старая схема с колонками
            # q1..q4 — пересоздаём её под формат «квартал/значение».
            cursor.execute(
                """
                SELECT column_name FROM information_schema.columns
                WHERE table_name = %s AND table_schema = current_schema()
                """,
                (LDP_TABLE,),
            )
            existing_columns = {r[0] for r in cursor.fetchall()}
            if existing_columns and 'quarter' not in existing_columns:
                self._log(
                    f"⚠️ Обнаружена старая схема {LDP_TABLE} (q1..q4) — "
                    f"пересоздаю таблицу под формат «квартал/значение»"
                )
                cursor.execute(
                    sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(LDP_TABLE))
                )

            cursor.execute(
                """
                CREATE TABLE IF NOT EXISTS ldp_report (
                    year INT NOT NULL,
                    criterion_number TEXT NOT NULL,
                    quarter INT NOT NULL,
                    criterion_name TEXT,
                    target TEXT,
                    value TEXT,
                    PRIMARY KEY (year, criterion_number, quarter)
                )
                """
            )
            conn.commit()
            self._log(f"✅ Таблица {LDP_TABLE} проверена/создана")

            # Повторная загрузка обновляет значение показателя за квартал.
            insert_sql = """
                INSERT INTO ldp_report
                    (year, criterion_number, quarter, criterion_name, target, value)
                VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (year, criterion_number, quarter) DO UPDATE SET
                    criterion_name = EXCLUDED.criterion_name,
                    target = EXCLUDED.target,
                    value = EXCLUDED.value
                RETURNING (xmax = 0) AS inserted_flag
            """

            inserted = 0
            updated = 0
            skipped = 0
            total = 0
            for _, row in data.iterrows():
                vals = [self._clean(v) for v in row.tolist()]
                criterion_number = vals[0] if len(vals) > 0 else None
                if not criterion_number:
                    skipped += 1
                    continue
                criterion_name = vals[1] if len(vals) > 1 else None
                target = vals[2] if len(vals) > 2 else None
                # Показатели по кварталам: столбцы начиная с 4-го (индекс 3 → квартал 1).
                for col_idx in range(3, len(vals)):
                    quarter = col_idx - 2
                    value = vals[col_idx]
                    total += 1
                    cursor.execute(
                        insert_sql,
                        (
                            year_int,
                            criterion_number,
                            quarter,
                            criterion_name,
                            target,
                            value,
                        ),
                    )
                    returned = cursor.fetchone()
                    if returned and returned[0]:
                        inserted += 1
                    else:
                        updated += 1
            conn.commit()

            result["total"] = total
            result["inserted"] = inserted
            result["updated"] = updated
            result["skipped"] = skipped
            self._log(
                f"✅ {LDP_TABLE}: добавлено {inserted}, обновлено {updated} записей "
                f"«квартал/значение», пропущено (без номера критерия) {skipped} "
                f"за {year_int} год"
            )
            return result
        except Exception as e:
            if conn:
                conn.rollback()
            self._log(f"❌ Ошибка загрузки отчёта ЛДП: {e}")
            raise
        finally:
            if conn:
                if cursor:
                    cursor.close()
                conn.close()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)