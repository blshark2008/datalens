"""
ETL pipeline for 1C:ZUP KORP → PostgreSQL (datalens_cardio).

Modules
-------
config      — Configuration (env vars / .env)
odata_client — 1C OData HTTP client with retry & pagination
postgres_client — PostgreSQL client with bulk upsert
entities    — Entity definitions (1C → PG mapping)
etl         — Main CLI entry point
"""

from .etl import main

__all__ = ["main"]
