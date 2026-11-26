"""Tests for the multi-field lead CPT layout."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import xarray as xr

from prometeo.canonical.build import select_target_month
from prometeo.canonical.dataset import CanonicalDataset
from prometeo.cpt.leads import (
    ensemble_lead_files,
    read_lead_cpt,
    validate_lead_cpt,
    write_lead_cpt,
)
from prometeo.shared.errors import CPTError
from prometeo.shared.timeutils import YearMonth, add_months


def _canonical(offset: float = 0.0) -> CanonicalDataset:
    """Build a tiny six-lead canonical dataset targeting November."""
    targets: list[str] = []
    inits: list[np.datetime64] = []
    leads: list[int] = []
    blocks: list[np.ndarray] = []
    for lead in range(1, 7):
        for year in (1981, 1982):
            init = add_months(YearMonth(year, 11), -(lead - 1))
            targets.append(f"{year}-11")
            inits.append(
                np.datetime64(f"{init.year:04d}-{init.month:02d}-01")
            )
            leads.append(lead)
            blocks.append(
                np.full((2, 2), 273.15 + lead + offset, dtype="float64")
            )
    data = xr.Dataset(
        {
            "t2m": (
                ("target_period", "latitude", "longitude"),
                np.stack(blocks),
                {"units": "K"},
            )
        },
        coords={
            "target_period": targets,
            "init_time": (
                "target_period",
                np.array(inits, dtype="datetime64[ns]"),
            ),
            "lead": ("target_period", np.array(leads, dtype="int64")),
            "latitude": [1.5, 0.5],
            "longitude": [0.5, 1.5],
        },
    )
    return CanonicalDataset(data)


class LeadCPTTests(unittest.TestCase):
    """Verify the multi-field writer, parser, validator and ensemble."""

    def test_write_and_read_six_lead_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "x.cpt"
            summary = write_lead_cpt(
                _canonical(),
                out,
                target_month=11,
                leads=range(1, 7),
                variable="t2m",
            )
            self.assertEqual(summary["fields"], 6)
            self.assertEqual(summary["leads"], [1, 2, 3, 4, 5, 6])
            self.assertEqual(summary["blocks"], 12)
            self.assertEqual(summary["periods"]["first"], "1981-11")
            self.assertEqual(summary["periods"]["last"], "1982-11")

            parsed = read_lead_cpt(out)
            self.assertEqual(parsed.leads, [1, 2, 3, 4, 5, 6])
            self.assertEqual([len(field.blocks) for field in parsed.fields], [2] * 6)
            self.assertEqual(
                list(parsed.fields[0].blocks), ["1981-11", "1982-11"]
            )
            self.assertTrue(validate_lead_cpt(out).valid)
            # Leads 1 and 6 target the same November with different starts.
            lead1 = parsed.fields[0].blocks["1981-11"]
            lead6 = parsed.fields[5].blocks["1981-11"]
            self.assertEqual(lead1.start, "1981-11-01T00:00")
            self.assertEqual(lead6.start, "1981-06-01T00:00")
            self.assertEqual(lead1.target, lead6.target)
            # 273.15 K + lead 1 -> 1.0 C.
            self.assertAlmostEqual(lead1.values[0, 0], 1.0, places=4)

    def test_rejects_single_field_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "one.cpt"
            path.write_text(
                "xmlns:cpt=http://iri.columbia.edu/CPT/v10/\n"
                "cpt:nfields=1\n"
                "cpt:field=t2m, cpt:S=1981-11-01T00:00, cpt:T=1981-11, "
                "cpt:nrow=1, cpt:ncol=1, cpt:row=Y, cpt:col=X, "
                "cpt:units=C, cpt:missing=-999\n"
                "  0.50\n"
                "1.50 1.0\n",
                encoding="utf-8",
            )
            with self.assertRaises(CPTError):
                read_lead_cpt(path)

    def test_ensemble_averages_each_lead(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = root / "a.cpt"
            second = root / "b.cpt"
            output = root / "out.cpt"
            write_lead_cpt(
                _canonical(0.0),
                first,
                target_month=11,
                leads=range(1, 7),
                variable="t2m",
            )
            write_lead_cpt(
                _canonical(10.0),
                second,
                target_month=11,
                leads=range(1, 7),
                variable="t2m",
            )
            summary = ensemble_lead_files([first, second], output)
            self.assertEqual(summary["layout"], "leads")
            self.assertEqual(summary["leads"], [1, 2, 3, 4, 5, 6])
            self.assertEqual(summary["blocks"], 12)
            parsed = read_lead_cpt(output)
            self.assertTrue(validate_lead_cpt(output).valid)
            for field in parsed.fields:
                for block in field.blocks.values():
                    self.assertAlmostEqual(
                        block.values[0, 0], float(field.lead) + 5.0, places=4
                    )

    def test_select_target_month_returns_single_field(self) -> None:
        canonical = _canonical()
        selected = select_target_month(canonical, 11)
        targets = np.asarray(
            selected.data["target_period"].values
        ).astype(str)
        self.assertEqual(set(targets), {"1981-11", "1982-11"})
        # The shortest lead is kept for each target year.
        self.assertEqual(
            sorted({int(value) for value in selected.data["lead"].values}),
            [1],
        )


if __name__ == "__main__":
    unittest.main()
