"""
Entity definitions for 1C:ZUP KORP → PostgreSQL mapping.

Each entity describes:
- OData entity set name (as published by 1C)
- PostgreSQL table name
- Key columns for upsert
- Optional field selection ($select) and period filter
"""

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class EntityDef:
    """Definition of a single 1C entity to be extracted."""
    # 1C OData entity set name (e.g. "Employees")
    odata_name: str
    # Target PostgreSQL table name
    table_name: str
    # Columns that uniquely identify a row (for upsert)
    key_columns: list[str] = field(default_factory=lambda: ["ref_key"])
    # Fields to fetch via $select (None = fetch all)
    select: Optional[list[str]] = None
    # Period filter field name in 1C (usually "Period")
    period_field: str = "Period"
    # Description
    description: str = ""


# ------------------------------------------------------------------
# Entity registry
# ------------------------------------------------------------------

ENTITIES: list[EntityDef] = [
    # --- кадровая история ---
    EntityDef(
        odata_name="RegInfoCaps_CalendarOfPeriodsOfAccounting",
        table_name="hr_history",
        key_columns=["ref_key", "period"],
        description="Кадровая история сотрудников (приём/перевод/увольнение)",
    ),
    # --- сотрудники (срез последних) ---
    EntityDef(
        odata_name="Employees",
        table_name="employees",
        key_columns=["ref_key"],
        description="Текущие кадровые данные сотрудников",
    ),
    # --- физические лица ---
    EntityDef(
        odata_name="PhysicalPersons",
        table_name="persons",
        key_columns=["ref_key"],
        description="Физические лица (пол, дата рождения, архив)",
    ),
    # --- штатное расписание ---
    EntityDef(
        odata_name="StaffingSchedule",
        table_name="staffing",
        key_columns=["ref_key", "period"],
        description="Штатное расписание (подразделение, должность, ставки)",
    ),
    # --- отработанное время ---
    EntityDef(
        odata_name="TimeWorked",
        table_name="time_worked",
        key_columns=["ref_key", "period"],
        description="Отработанное время по сотрудникам",
    ),
    # --- увольнения ---
    EntityDef(
        odata_name="Dismissals",
        table_name="dismissals",
        key_columns=["ref_key"],
        description="Документы увольнения (дата, основание, причина)",
    ),
    # --- вакансии ---
    EntityDef(
        odata_name="Vacancies",
        table_name="vacancies",
        key_columns=["ref_key"],
        description="Справочник вакансий",
    ),
    # --- кандидаты ---
    EntityDef(
        odata_name="Candidates",
        table_name="candidates",
        key_columns=["ref_key"],
        description="Кандидаты на вакансии",
    ),
    # --- подразделения ---
    EntityDef(
        odata_name="Departments",
        table_name="departments",
        key_columns=["ref_key"],
        description="Подразделения и категории должностей",
    ),
]


def get_entity(odata_name: str) -> Optional[EntityDef]:
    """Look up an entity definition by its OData name."""
    for ent in ENTITIES:
        if ent.odata_name.lower() == odata_name.lower():
            return ent
    return None


def get_all_entity_names() -> list[str]:
    """Return all registered OData entity names."""
    return [e.odata_name for e in ENTITIES]
