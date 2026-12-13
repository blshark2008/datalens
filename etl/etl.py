#!/usr/bin/env python3
"""
ETL pipeline: 1C:ZUP KORP → PostgreSQL (datalens_cardio).

Usage:
    python etl.py --period-from 2021-01-01 --period-to 2021-12-31
    python etl.py --entity Employees --period-from 2023-01-01
    python etl.py --full-reload
    python etl.py --list-entities

Environment / .env:
    BASE_URL, ODATA_USERNAME, ODATA_PASSWORD,
    PG_HOST, PG_PORT, PG_DATABASE, PG_USER, PG_PASSWORD
"""

import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd

from .config import ETLConfig, load_config
from .odata_client import ODataClient
from .postgres_client import PostgresClient
from .entities import ENTITIES, get_entity, get_all_entity_names

# ------------------------------------------------------------------
# Logging setup
# ------------------------------------------------------------------

def setup_logging(log_file: str, verbose: bool = False):
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    datefmt = "%Y-%m-%d %H:%M:%S"
    handlers: list[logging.Handler] = [
        logging.StreamHandler(sys.stdout),
    ]
    if log_file:
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(level=level, format=fmt, datefmt=datefmt, handlers=handlers)


# ------------------------------------------------------------------
# Core ETL logic
# ------------------------------------------------------------------

def run_entity(
    odata: ODataClient,
    pg: PostgresClient,
    entity_def,
    period_from: str,
    period_to: str,
    mode: str,
):
    """
    Extract one entity from 1C OData and upsert into PostgreSQL.

    Returns a summary dict.
    """
    logger = logging.getLogger("etl.entity")
    logger.info("=== Processing entity: %s (%s) ===", entity_def.odata_name, entity_def.table_name)

    # Validate entity exists in OData service
    try:
        available = odata.list_entities()
    except Exception as exc:
        logger.error("Cannot list OData entities: %s", exc)
        return {"entity": entity_def.odata_name, "status": "error", "error": str(exc)}

    if entity_def.odata_name not in available:
        logger.warning(
            "Entity '%s' not found in OData service. Available: %s",
            entity_def.odata_name,
            ", ".join(available[:20]),
        )
        return {
            "entity": entity_def.odata_name,
            "status": "skipped",
            "reason": "entity not in OData service",
        }

    # Fetch data
    try:
        records = odata.fetch_entity(
            entity_def.odata_name,
            period_from=period_from,
            period_to=period_to,
            select=entity_def.select,
        )
    except Exception as exc:
        logger.error("Failed to fetch %s: %s", entity_def.odata_name, exc)
        return {"entity": entity_def.odata_name, "status": "error", "error": str(exc)}

    if not records:
        logger.info("No records for %s", entity_def.odata_name)
        return {
            "entity": entity_def.odata_name,
            "status": "empty",
            "rows": 0,
        }

    # Normalize to DataFrame
    df = pd.DataFrame(records)

    # Ensure key columns exist
    for col in entity_def.key_columns:
        if col not in df.columns:
            logger.warning(
                "Key column '%s' not found in %s — adding empty column",
                col,
                entity_def.odata_name,
            )
            df[col] = None

    # Upsert into PostgreSQL
    try:
        pg.upsert_table(
            df,
            entity_def.table_name,
            key_columns=entity_def.key_columns,
        )
    except Exception as exc:
        logger.error("Failed to upsert %s: %s", entity_def.table_name, exc)
        return {
            "entity": entity_def.odata_name,
            "status": "error",
            "error": str(exc),
        }

    summary = {
        "entity": entity_def.odata_name,
        "table": entity_def.table_name,
        "status": "ok",
        "rows": len(df),
        "keys": entity_def.key_columns,
    }
    logger.info("✓ %s: %d rows → %s", entity_def.odata_name, len(df), entity_def.table_name)
    return summary


def run_etl(config: ETLConfig, period_from: str, period_to: str, entities: list[str] = None):
    """
    Run the full ETL pipeline.

    Parameters
    ----------
    config : ETLConfig
    period_from / period_to : str
        Date range for filtering 1C data.
    entities : list[str], optional
        Specific entity names to process. None = all registered.
    """
    logger = logging.getLogger("etl")

    # 1. Check OData availability
    odata = ODataClient(config.odata)
    if not odata.check_availability():
        logger.error("OData service is not available. Aborting.")
        return False

    # 2. Connect to PostgreSQL
    pg = PostgresClient(config.postgres)
    pg.create_schema_if_not_exists()

    # 3. Determine which entities to process
    if entities:
        entity_defs = []
        for name in entities:
            ent = get_entity(name)
            if ent:
                entity_defs.append(ent)
            else:
                logger.warning("Entity '%s' not found in registry, skipping", name)
    else:
        entity_defs = ENTITIES

    # 4. Process each entity
    summaries = []
    start_time = time.time()

    for ent in entity_defs:
        summary = run_entity(
            odata, pg, ent, period_from, period_to, config.mode,
        )
        summaries.append(summary)

    elapsed = time.time() - start_time

    # 5. Print summary
    logger.info("=" * 60)
    logger.info("ETL completed in %.1f seconds", elapsed)
    logger.info("Summary:")
    for s in summaries:
        status_icon = {
            "ok": "✓",
            "empty": "○",
            "skipped": "⊘",
            "error": "✗",
        }.get(s.get("status", "?"), "?")
        rows = s.get("rows", "?")
        logger.info(
            "  %s  %-30s  rows=%-6s  table=%s",
            status_icon,
            s.get("entity", ""),
            rows,
            s.get("table", ""),
        )
        if s.get("error"):
            logger.info("      ERROR: %s", s["error"])

    # 6. Write summary JSON to log file location
    summary_path = Path(config.log_file).parent / "etl_summary.json"
    with open(summary_path, "w", encoding="utf-8") as f:
        json.dump({
            "completed_at": datetime.now().isoformat(),
            "elapsed_seconds": round(elapsed, 2),
            "mode": config.mode,
            "period_from": period_from,
            "period_to": period_to,
            "summaries": summaries,
        }, f, indent=2, ensure_ascii=False)
    logger.info("Summary written to %s", summary_path)

    pg.close()

    # Return True if no errors
    return all(s.get("status") not in ("error",) for s in summaries)


# ------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------

def parse_args(argv=None):
    parser = argparse.ArgumentParser(
        description="ETL: 1C:ZUP KORP → PostgreSQL (datalens_cardio)",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Full run for 2021
  python -m etl --period-from 2021-01-01 --period-to 2021-12-31

  # Single entity
  python -m etl --entity Employees --period-from 2023-01-01

  # List all available entities
  python -m etl --list-entities

  # Full reload (replace mode)
  python -m etl --full-reload --period-from 2021-01-01 --period-to 2021-12-31
        """,
    )
    parser.add_argument(
        "--period-from", default=None,
        help="Start date for period filter (YYYY-MM-DD). Default: from config.",
    )
    parser.add_argument(
        "--period-to", default=None,
        help="End date for period filter (YYYY-MM-DD). Default: from config.",
    )
    parser.add_argument(
        "--entity", nargs="+", default=None,
        help="Specific entity names to process (default: all registered).",
    )
    parser.add_argument(
        "--list-entities", action="store_true",
        help="Print all registered entity names and exit.",
    )
    parser.add_argument(
        "--full-reload", action="store_true",
        help="Force full reload mode (truncate + insert instead of upsert).",
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Enable debug logging.",
    )
    return parser.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    config = load_config()

    setup_logging(config.log_file, args.verbose)
    logger = logging.getLogger("etl")

    # --list-entities
    if args.list_entities:
        print("Registered entities:")
        for ent in ENTITIES:
            print(f"  {ent.odata_name:40s} → {ent.table_name:20s}  ({ent.description})")
        return 0

    # Resolve period
    period_from = args.period_from or config.period_from
    period_to = args.period_to or config.period_to

    # Resolve mode
    if args.full_reload:
        config.mode = "full"

    # Resolve entities
    entities = args.entity

    # Run
    logger.info("Starting ETL: mode=%s period=%s → %s", config.mode, period_from, period_to)
    success = run_etl(config, period_from, period_to, entities)

    return 0 if success else 1


if __name__ == "__main__":
    sys.exit(main())
