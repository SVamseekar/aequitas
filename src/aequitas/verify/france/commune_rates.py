"""GP APL and SSMSI offence rate for one IRIS, read from the raw published files only."""

from pathlib import Path

import duckdb

from aequitas.verify.france.correlations import (
    ARRONDISSEMENTS,
    LOAD_ERRORS,
    TABLES,
    _apl,
    _crime,
    _movements,
)
from aequitas.verify.second import SecondEvidence

# Field: staged table, STABLE_WINDOWS period and the reason when the source has no figure.
FIELDS = {
    "gp_apl": ("corr_apl", "apl", "DREES does not publish a GP APL value for {code}."),
    "crime_per_1k": (
        "corr_crime", "crime",
        "SSMSI does not publish all three offence counts with one population for {code}.",
    ),
}


class CommuneRates:
    """Load each raw file once and answer by IRIS code."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.db = duckdb.connect()
        self.db.execute(TABLES)
        self.codes: set[str] = set()
        self.error: str | None = None
        self._loaded = False

    def _load(self) -> None:
        raw = self.root / "data/raw/france"
        evidence = SecondEvidence()
        try:
            self.codes = {
                row[0]
                for row in self.db.execute(
                    "SELECT COM FROM read_csv(?, header=true, all_varchar=true) "
                    "WHERE TYPECOM IN ('COM', 'ARM')",
                    [str(raw / "fr1_cog_2025.csv")],
                ).fetchall()
            }
            _movements(self.db, self.root, raw, evidence)
            _apl(self.db, raw / "fr1_apl.xlsx")
            _crime(self.db, raw / "fr1_crime_2025.parquet")
        except LOAD_ERRORS as exc:
            self.error = f"Raw input unavailable: {str(exc).splitlines()[0]}"

    def value(self, iris_code: str, field: str) -> tuple[float | None, str | None]:
        """Published value, or None with the reason the raw files cannot cover the row."""
        if not self._loaded:
            self._load()
            self._loaded = True
        if self.error:
            return None, self.error
        table, period, unpublished = FIELDS[field]
        # The first five characters are the commune, or the arrondissement in Paris, Lyon
        # and Marseille.
        code = iris_code[:5]
        if code not in self.codes:
            return None, f"{code} is not a commune or arrondissement in fr1_cog_2025.csv."
        moved = self.db.execute(
            "SELECT count(*) FROM corr_affected WHERE period = ? AND code IN (?, ?)",
            [period, code, ARRONDISSEMENTS.get(code, code)],
        ).fetchone()[0]
        if moved:
            return None, f"An INSEE commune movement changed {code}, so values do not compare."
        row = self.db.execute(
            f"SELECT {field} FROM {table} WHERE commune = ?", [code]
        ).fetchone()
        if row is None or row[0] is None:
            return None, unpublished.format(code=code)
        return float(row[0]), None
