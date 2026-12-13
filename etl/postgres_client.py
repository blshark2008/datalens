"""
PostgreSQL client for upserting ETL data.
Uses SQLAlchemy + pandas for bulk operations.
"""

import logging
from typing import Optional

import pandas as pd
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from .config import PostgresConfig

logger = logging.getLogger("etl.postgres")


class PostgresClient:
    """PostgreSQL connection and bulk upsert helper."""

    def __init__(self, cfg: PostgresConfig):
        self.cfg = cfg
        self.engine = create_engine(cfg.connection_url, pool_pre_ping=True)

    # ------------------------------------------------------------------
    # Schema helpers
    # ------------------------------------------------------------------

    def create_schema_if_not_exists(self, schema: str = "public"):
        """Ensure the target schema exists."""
        with self.engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA IF NOT EXISTS {schema}"))
        logger.info("Schema '%s' ensured", schema)

    # ------------------------------------------------------------------
    # Upsert via pandas
    # ------------------------------------------------------------------

    def upsert_table(
        self,
        df: pd.DataFrame,
        table_name: str,
        schema: str = "public",
        key_columns: Optional[list[str]] = None,
    ):
        """
        Upsert *df* into *schema"."*table_name*.

        Strategy
        --------
        1. ``pandas.to_sql(..., if_exists='append')`` — inserts all rows.
        2. A MERGE (upsert) statement handles conflicts on *key_columns*.

        Parameters
        ----------
        df : DataFrame
            Data to insert / update.
        table_name : str
            Target table name.
        schema : str
            Target schema (default ``public``).
        key_columns : list[str], optional
            Columns that uniquely identify a row for the upsert.
            If ``None``, falls back to ``if_exists='replace'`` (full overwrite).
        """
        full_table = f"{schema}.{table_name}"

        if key_columns is None:
            # Full overwrite mode
            logger.info(
                "Upserting %d rows into %s (replace mode)",
                len(df),
                full_table,
            )
            df.to_sql(table_name, self.engine, schema=schema, if_exists="replace", index=False)
            return

        logger.info(
            "Upserting %d rows into %s (key=%s)",
            len(df),
            full_table,
            key_columns,
        )

        with self.engine.begin() as conn:
            # Step 1 — create table if it doesn't exist
            self._ensure_table(conn, df, table_name, schema)

            # Step 2 — append new rows (ignore constraint violations)
            try:
                df.to_sql(table_name, self.engine, schema=schema, if_exists="append", index=False)
            except SQLAlchemyError:
                # Rows may already exist; we'll handle conflicts below
                pass

            # Step 3 — MERGE / ON CONFLICT UPDATE
            self._merge(conn, df, table_name, schema, key_columns)

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _ensure_table(self, conn, df: pd.DataFrame, table_name: str, schema: str):
        """Create the table from DataFrame schema if it doesn't exist."""
        sample = df.head(0)
        type_map = {
            "int64": "BIGINT",
            "int32": "INTEGER",
            "float64": "DOUBLE PRECISION",
            "object": "TEXT",
            "bool": "BOOLEAN",
            "datetime64[ns]": "TIMESTAMP",
        }
        cols = ", ".join(
            f'"{c}" {type_map.get(str(sample[c].dtype), "TEXT")}'
            for c in sample.columns
        )
        sql = f"CREATE TABLE IF NOT EXISTS {schema}.{table_name} ({cols})"
        conn.execute(text(sql))

    def _merge(
        self,
        conn,
        df: pd.DataFrame,
        table_name: str,
        schema: str,
        key_columns: list[str],
    ):
        """
        Perform a MERGE using a temporary table.

        1. Write df to a temp table.
        2. MERGE from temp → target ON key_columns.
        3. Drop temp table.
        """
        temp_table = f"_tmp_{table_name}_{id(df)}"
        df.to_sql(temp_table, self.engine, schema=schema, index=False, if_exists="replace")

        key_clause = " AND ".join(
            f't."{k}" = t."{k}"' for k in key_columns
        )
        update_clause = ", ".join(
            f't."{c}" = EXCLUDED."{c}"'
            for c in df.columns
            if c not in key_columns
        )

        sql = text(f"""
            MERGE INTO {schema}."{table_name}" t
            USING {schema}."{temp_table}" tmp
            ON {key_clause}
            WHEN MATCHED THEN
                UPDATE SET {update_clause}
            WHEN NOT MATCHED THEN
                INSERT ({", ".join(f'"{c}"' for c in df.columns)})
                VALUES ({", ".join(f'tmp."{c}"' for c in df.columns)})
        """)
        conn.execute(sql)
        conn.execute(text(f"DROP TABLE IF EXISTS {schema}.{temp_table}"))
        logger.info("MERGE completed for %s.%s", schema, table_name)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    def close(self):
        self.engine.dispose()
        logger.info("PostgreSQL connection closed")
