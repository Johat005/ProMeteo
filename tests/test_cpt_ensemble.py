"""CPT-level ensemble: parsing, averaging and the ``ensemble`` command."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import numpy as np

from prometeo.cli.main import main
from prometeo.cpt.ensemble import ensemble_cpt_files, read_cpt
from prometeo.cpt.validator import NAMESPACE, validate_cpt
from prometeo.shared.errors import CPTError

LATS = (1.5, 0.5)
LONS = (0.5, 1.5)


def write_cpt_file(
    path: Path,
    blocks: list[tuple[str, str | None, list[list[float]]]],
    *,
    field: str = "t2m",
    units: str = "C",
    missing: float = -999,
    lats: tuple[float, ...] = LATS,
    lons: tuple[float, ...] = LONS,
    legacy_list: bool = False,
    nfields: int = 1,
) -> Path:
    """Write a small CPT gridded file for tests."""
    lines = [NAMESPACE, f"cpt:nfields={nfields}"]
    if legacy_list:
        lines.append("cpt:T " + " ".join(target for target, _, _ in blocks))
    for target, start, values in blocks:
        start_text = f", cpt:S={start}" if start is not None else ""
        lines.append(
            f"cpt:field={field}{start_text}, cpt:T={target}, "
            f"cpt:nrow={len(lats)}, cpt:ncol={len(lons)}, "
            f"cpt:row=Y, cpt:col=X, cpt:units={units}, cpt:missing={missing}"
        )
        lines.append("  " + " ".join(f"{value:.2f}" for value in lons))
        for latitude, row in zip(lats, values):
            formatted = [
                "-999" if np.isnan(value) else f"{value:.4f}" for value in row
            ]
            lines.append(f"{latitude:.2f} " + " ".join(formatted))
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class EnsembleFileTests(unittest.TestCase):
    """Verify parsing, compatibility checks and the equal-weight average."""

    def test_equal_weight_average(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt",
                [("2026-01", "2026-01", [[1.0, 2.0], [3.0, 4.0]])],
            )
            second = write_cpt_file(
                root / "b.cpt",
                [("2026-01", "2026-01", [[3.0, 4.0], [5.0, 6.0]])],
            )
            output = root / "out.cpt"
            summary = ensemble_cpt_files([first, second], output)

            self.assertEqual(summary["blocks"], 1)
            values = read_cpt(output).blocks["2026-01"].values
            np.testing.assert_allclose(values, [[2.0, 3.0], [4.0, 5.0]])

    def test_three_file_average(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths = [
                write_cpt_file(
                    root / f"{index}.cpt",
                    [("2026-01", "2026-01", [[value, value], [value, value]])],
                )
                for index, value in enumerate((1.0, 2.0, 6.0))
            ]
            output = root / "out.cpt"
            ensemble_cpt_files(paths, output)
            values = read_cpt(output).blocks["2026-01"].values
            np.testing.assert_allclose(values, [[3.0, 3.0], [3.0, 3.0]])

    def test_intersection_of_periods(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt",
                [
                    ("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]]),
                    ("2026-02", "2026-02", [[2.0, 2.0], [2.0, 2.0]]),
                ],
            )
            second = write_cpt_file(
                root / "b.cpt",
                [
                    ("2026-02", "2026-02", [[4.0, 4.0], [4.0, 4.0]]),
                    ("2026-03", "2026-03", [[6.0, 6.0], [6.0, 6.0]]),
                ],
            )
            output = root / "out.cpt"
            summary = ensemble_cpt_files([first, second], output)
            self.assertEqual(summary["periods"]["count"], 1)
            self.assertEqual(
                list(read_cpt(output).blocks), ["2026-02"]
            )

    def test_empty_intersection_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt", [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])]
            )
            second = write_cpt_file(
                root / "b.cpt", [("2026-03", "2026-03", [[1.0, 1.0], [1.0, 1.0]])]
            )
            with self.assertRaises(CPTError):
                ensemble_cpt_files([first, second], root / "out.cpt")

    def test_grid_mismatch_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt", [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])]
            )
            second = write_cpt_file(
                root / "b.cpt",
                [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])],
                lons=(0.5, 2.5),
            )
            with self.assertRaises(CPTError):
                ensemble_cpt_files([first, second], root / "out.cpt")

    def test_units_mismatch_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt", [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])]
            )
            second = write_cpt_file(
                root / "b.cpt",
                [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])],
                units="mm/month",
            )
            with self.assertRaises(CPTError):
                ensemble_cpt_files([first, second], root / "out.cpt")

    def test_missing_values_are_skipped_per_cell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt",
                [("2026-01", "2026-01", [[2.0, np.nan], [np.nan, np.nan]])],
            )
            second = write_cpt_file(
                root / "b.cpt",
                [("2026-01", "2026-01", [[4.0, 6.0], [np.nan, 8.0]])],
            )
            output = root / "out.cpt"
            ensemble_cpt_files([first, second], output)
            values = read_cpt(output).blocks["2026-01"].values
            self.assertAlmostEqual(values[0, 0], 3.0)
            self.assertAlmostEqual(values[0, 1], 6.0)
            self.assertTrue(np.isnan(values[1, 0]))
            self.assertAlmostEqual(values[1, 1], 8.0)

    def test_legacy_date_list_is_accepted_but_not_written(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt",
                [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])],
                legacy_list=True,
            )
            second = write_cpt_file(
                root / "b.cpt",
                [("2026-01", "2026-01", [[3.0, 3.0], [3.0, 3.0]])],
                legacy_list=True,
            )
            output = root / "out.cpt"
            ensemble_cpt_files([first, second], output)
            lines = output.read_text(encoding="utf-8").splitlines()
            self.assertFalse(any(line.startswith("cpt:T ") for line in lines))
            self.assertTrue(validate_cpt(output).valid)

    def test_start_date_is_normalised_and_not_after_target(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt",
                [
                    ("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]]),
                    ("2026-02", "2026-03", [[1.0, 1.0], [1.0, 1.0]]),
                ],
            )
            second = write_cpt_file(
                root / "b.cpt",
                [
                    ("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]]),
                    ("2026-02", "2026-03", [[1.0, 1.0], [1.0, 1.0]]),
                ],
            )
            output = root / "out.cpt"
            ensemble_cpt_files([first, second], output)
            parsed = read_cpt(output)
            self.assertEqual(parsed.blocks["2026-01"].start, "2026-01-01T00:00")
            self.assertEqual(parsed.blocks["2026-02"].start, "2026-02-01T00:00")

    def test_duplicate_period_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_cpt_file(
                root / "a.cpt",
                [
                    ("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]]),
                    ("2026-01", "2026-01", [[2.0, 2.0], [2.0, 2.0]]),
                ],
            )
            with self.assertRaises(CPTError):
                read_cpt(path)

    def test_single_input_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_cpt_file(
                root / "a.cpt", [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])]
            )
            with self.assertRaises(CPTError):
                ensemble_cpt_files([path], root / "out.cpt")


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


class EnsembleCommandTests(unittest.TestCase):
    """Verify the CLI wiring and JSON summary."""

    def test_ensemble_command_writes_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = write_cpt_file(
                root / "a.cpt", [("2026-01", "2026-01", [[1.0, 2.0], [3.0, 4.0]])]
            )
            second = write_cpt_file(
                root / "b.cpt", [("2026-01", "2026-01", [[3.0, 4.0], [5.0, 6.0]])]
            )
            output = root / "out.cpt"
            code, stdout, stderr = run_cli(
                [
                    "ensemble",
                    "--inputs",
                    f"{first},{second}",
                    "--output",
                    str(output),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["blocks"], 1)
            self.assertEqual(payload["periods"]["count"], 1)
            self.assertTrue(output.is_file())
            self.assertTrue(validate_cpt(output).valid)

    def test_ensemble_requires_two_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = write_cpt_file(
                root / "a.cpt", [("2026-01", "2026-01", [[1.0, 1.0], [1.0, 1.0]])]
            )
            code, _stdout, stderr = run_cli(
                [
                    "ensemble",
                    "--inputs",
                    str(path),
                    "--output",
                    str(root / "out.cpt"),
                ]
            )
            self.assertEqual(code, 1)
            self.assertIn("al menos dos", stderr)


if __name__ == "__main__":
    unittest.main()
