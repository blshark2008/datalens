"""
OData client for 1C:ZUP KORP.
Handles authentication, pagination, filtering, and retry logic.
"""

import logging
import time
from typing import Any, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from .config import ODataConfig

logger = logging.getLogger("etl.odata")


class ODataClient:
    """HTTP client for 1C OData service with retry and pagination."""

    def __init__(self, cfg: ODataConfig):
        self.cfg = cfg
        self.session = self._build_session()

    def _build_session(self) -> requests.Session:
        """Build a requests session with retry strategy."""
        session = requests.Session()
        session.auth = (self.cfg.username, self.cfg.password)
        session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

        # Retry strategy: 429, 500, 502, 503, 504
        retry = Retry(
            total=self.cfg.retry_max,
            backoff_factor=self.cfg.retry_base_delay,
            status_forceload=[429, 500, 502, 503, 504],
            allowed_methods=["GET"],
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        return session

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    def check_availability(self) -> bool:
        """GET / — verify the OData service is reachable."""
        url = self.cfg.base_url.rstrip("/")
        logger.info("Checking OData availability at %s ...", url)
        try:
            resp = self.session.get(url, timeout=self.cfg.http_timeout)
            if resp.status_code == 200:
                logger.info("OData service is available")
                return True
            elif resp.status_code == 401:
                logger.error("OData returned 401 — check credentials")
            elif resp.status_code == 404:
                logger.error("OData returned 404 — check BASE_URL")
            else:
                logger.warning(
                    "OData root returned %d — body: %s",
                    resp.status_code,
                    resp.text[:500],
                )
        except requests.RequestException as exc:
            logger.error("Cannot reach OData service: %s", exc)
        return False

    # ------------------------------------------------------------------
    # Metadata & entity introspection
    # ------------------------------------------------------------------

    def get_metadata(self) -> dict:
        """Fetch $metadata and return parsed JSON."""
        url = f"{self.cfg.base_url.rstrip('/')}/$metadata"
        logger.info("Fetching OData metadata from %s", url)
        resp = self.session.get(url, timeout=self.cfg.http_timeout)
        resp.raise_for_status()
        return resp.json()

    def list_entities(self) -> list[str]:
        """Return list of entity set names available in the OData service."""
        meta = self.get_metadata()
        # OData V2 metadata is XML; V4 is JSON.
        # For 1C published OData it's usually JSON V4.
        entity_sets = meta.get("entitySets", [])
        return [es["name"] for es in entity_sets]

    # ------------------------------------------------------------------
    # Data fetching with pagination
    # ------------------------------------------------------------------

    def fetch_entity(
        self,
        entity_name: str,
        period_from: Optional[str] = None,
        period_to: Optional[str] = None,
        select: Optional[list[str]] = None,
    ) -> list[dict[str, Any]]:
        """
        Fetch all records for *entity_name* with pagination.

        Parameters
        ----------
        entity_name : str
            Name of the OData entity set, e.g. "Employees".
        period_from / period_to : str, optional
            If given, adds $filter on the Period field
            (format: "YYYY-MM-DD" or "YYYY-MM-DDTHH:MM:SS").
        select : list[str], optional
            Field names to project ($select).
        """
        base = f"{self.cfg.base_url.rstrip('/')}/{entity_name}"
        all_records: list[dict[str, Any]] = []
        skip = 0

        while True:
            params: dict[str, Any] = {
                "$top": self.cfg.page_size,
                "$skip": skip,
            }

            # Field selection
            if select:
                params["$select"] = ",".join(select)

            # Period filter — 1C OData uses datetime literals
            if period_from and period_to:
                filter_expr = (
                    f"Period ge datetime'{period_from}T00:00:00'"
                    f" and Period le datetime'{period_to}T23:59:59'"
                )
                params["$filter"] = filter_expr

            logger.debug(
                "Fetching %s: $top=%d $skip=%d filter=%s",
                entity_name,
                self.cfg.page_size,
                skip,
                params.get("$filter", "(none)"),
            )

            resp = self.session.get(base, params=params, timeout=self.cfg.http_timeout)
            resp.raise_for_status()
            data = resp.json()

            records = data.get("value", [])
            if not records:
                break

            all_records.extend(records)
            skip += len(records)
            logger.info(
                "Fetched %d/%d records for %s",
                len(all_records),
                data.get("@odata.count", "?"),
                entity_name,
            )

            # Stop if we got fewer records than page_size
            if len(records) < self.cfg.page_size:
                break

        logger.info(
            "Total records fetched for %s: %d", entity_name, len(all_records)
        )
        return all_records
