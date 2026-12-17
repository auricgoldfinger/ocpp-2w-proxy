"""What SQLite stores in an INTEGER column; a larger number would fail inside the query."""

from __future__ import annotations

import re

INTEGER = re.compile(r"-?[0-9]{1,19}")
SQLITE_INTEGER_RANGE = range(-(2**63), 2**63)
