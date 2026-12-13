"""Allow running the ETL package as a module: python -m etl"""

from .etl import main
import sys

sys.exit(main())
