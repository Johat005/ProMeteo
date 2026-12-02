"""End-to-end convert command tests using local synthetic files."""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import numpy as np

from prometeo.cli.main import main
from prometeo.cpt.ensemble import read_cpt
from prometeo.cpt.leads import read_lead_cpt, validate_lead_cpt
from prometeo.cpt.validator import validate_cpt
from prometeo.download.service import DownloadResult
from prometeo.shared.timeutils import YearMonth
from tests.netcdf_fixtures import write_forecast, write_hindcast


def run_cli(argv: list[str]) -> tuple[int, str, str]:
    """Run the CLI with captured stdout/stderr."""
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        code = main(argv)
    return code, stdout.getvalue(), stderr.getvalue()


def _write_pair(root: Path, *, forecast_units: str = "K") -> tuple[Path, Path]:
    """Write a small hindcast/forecast pair with matching leads."""
    hindcast = write_hindcast(
        root / "hindcast.nc",
        inits=("1981-11-01", "1981-12-01"),
        leads=(1, 2),
        members=(0, 1),
    )
    forecast = write_forecast(
        root / "forecast.nc", init="2026-11-01", leads=(1, 2), units=forecast_units
    )
    return hindcast, forecast


def _write_leads_pair(root: Path) -> tuple[Path, Path]:
    """Write a hindcast with June-November inits and a six-lead forecast."""
    inits = tuple(
        f"{year}-{month:02d}-01"
        for year in (1981, 1982)
        for month in range(6, 12)
    )
    hindcast = write_hindcast(
        root / "hindcast.nc",
        inits=inits,
        leads=(1, 2, 3, 4, 5, 6),
        members=(0, 1),
    )
    forecast = write_forecast(
        root / "forecast.nc",
        init="2026-11-01",
        leads=(1, 2, 3, 4, 5, 6),
    )
    return hindcast, forecast


def _first_data_latitude(path: Path) -> str:
    """Return the first data row's latitude token from a CPT file."""
    lines = path.read_text(encoding="utf-8").splitlines()
    for index, line in enumerate(lines):
        if line.startswith("cpt:field="):
            return lines[index + 2].split()[0]
    raise AssertionError(f"No CPT block found in {path}")


class ConvertCommandTests(unittest.TestCase):
    """Verify local-file conversion, partitions and the diagnostic gate."""

    def test_convert_writes_x_and_z_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root)
            out = root / "out"

            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--forecast-leads",
                    "1-2",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["partition"], "both")
            self.assertEqual([o["partition"] for o in payload["outputs"]], ["x", "z"])
            self.assertEqual([o["blocks"] for o in payload["outputs"]], [2, 2])
            for output in payload["outputs"]:
                path = Path(output["path"])
                self.assertTrue(path.is_file())
                self.assertTrue(validate_cpt(path).valid)

    def test_latitude_order_matches_between_x_and_z(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Deliberately opposite latitude orders in the two source files.
            hindcast = write_hindcast(
                root / "hindcast.nc",
                inits=("1981-11-01",),
                leads=(1,),
                latitudes=(3.5, 2.5, 1.5),
            )
            forecast = write_forecast(
                root / "forecast.nc",
                init="2026-11-01",
                leads=(1,),
                latitudes=(1.5, 2.5, 3.5),
            )
            out = root / "out"
            code, _stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1",
                    "--forecast-leads",
                    "1",
                    "--reference-month",
                    "2026-11",
                    "--output-dir",
                    str(out),
                ]
            )
            self.assertEqual(code, 0, stderr)
            x_path = next(out.glob("*_x_*.cpt"))
            z_path = next(out.glob("*_z_*.cpt"))
            self.assertEqual(_first_data_latitude(x_path), "3.50")
            self.assertEqual(_first_data_latitude(z_path), "3.50")

    def test_grid_mismatch_between_x_and_z_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast = write_hindcast(
                root / "hindcast.nc",
                inits=("1981-11-01",),
                leads=(1,),
                latitudes=(3.5, 2.5, 1.5),
            )
            forecast = write_forecast(
                root / "forecast.nc",
                init="2026-11-01",
                leads=(1,),
                latitudes=(4.5, 3.5, 2.5),
            )
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--leads",
                    "1",
                    "--reference-month",
                    "2026-11",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 2, stderr)
            payload = json.loads(stdout)
            checks = [f["check_id"] for f in payload["findings"]]
            self.assertIn("GRID-XZ-MISMATCH", checks)

    def test_reference_month_override(self) -> None:
        """--reference-month pins the issue month instead of the clock."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root)
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--leads",
                    "1-2",
                    "--reference-month",
                    "2026-11",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["reference_month"], "2026-11")
            self.assertEqual(payload["target_month"], 11)

    def test_convert_x_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, _forecast = _write_pair(root)
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--partition",
                    "x",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual([o["partition"] for o in payload["outputs"]], ["x"])

    def test_convert_z_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _hindcast, forecast = _write_pair(root)
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--forecast-leads",
                    "1-2",
                    "--partition",
                    "z",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual([o["partition"] for o in payload["outputs"]], ["z"])

    def test_convert_single(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root)
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--forecast-leads",
                    "1-2",
                    "--partition",
                    "single",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(len(payload["outputs"]), 1)
            self.assertEqual(payload["outputs"][0]["partition"], "xz")
            self.assertEqual(payload["outputs"][0]["blocks"], 4)

    def test_mismatched_leads_warn_and_proceed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root)
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--forecast-leads",
                    "1",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            checks = [f["check_id"] for f in payload["diagnostics"]["findings"]]
            self.assertIn("LEADS-MISMATCH", checks)
            self.assertEqual(
                [o["blocks"] for o in payload["outputs"]], [2, 1]
            )

    def test_hindcast_init_month_is_configurable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root)
            out = root / "out"
            code, _stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--forecast-leads",
                    "1-2",
                    "--hindcast-init-month",
                    "12",
                    "--partition",
                    "x",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            cpt = next(out.glob("*_x_*.cpt"))
            text = cpt.read_text(encoding="utf-8")
            lines = text.splitlines()
            # No legacy date-list line: blocks start right after cpt:nfields.
            self.assertTrue(lines[2].startswith("cpt:field="))
            self.assertIn("cpt:S=1981-12-01T00:00", text)
            self.assertIn("cpt:T=1981-12", text)
            self.assertIn("cpt:T=1982-01", text)

    def test_lagged_x_is_a_monthly_average(self) -> None:
        """--lagged writes one X block per target month (12 blocks/year)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            values = np.zeros((2, 2, 2, 1, 1), dtype="float32")
            values[:, 0, 0] = 273.15
            values[:, 0, 1] = 275.15
            values[:, 1, 0] = 277.15
            values[:, 1, 1] = 279.15
            hindcast = write_hindcast(
                root / "hindcast.nc",
                inits=("1982-01-01", "1982-02-01"),
                leads=(1, 2),
                members=(0, 1),
                values=values,
                latitudes=(1.0,),
                longitude=(0.0,),
            )
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--variables",
                    "t2m",
                    "--leads",
                    "1-2",
                    "--lagged",
                    "--partition",
                    "x",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertTrue(payload["lagged"])
            self.assertEqual(payload["outputs"][0]["blocks"], 3)

            cpt = next(out.glob("*_x_*_monthly_*.cpt"))
            text = cpt.read_text(encoding="utf-8")
            self.assertIn("cpt:T=1982-01", text)
            self.assertIn("0.0000", text)  # 273.15 K
            self.assertIn("3.0000", text)  # mean(275.15, 277.15) K
            self.assertIn("6.0000", text)  # 279.15 K

    def test_lagged_z_is_padded_monthly_series(self) -> None:
        """--lagged pads Z to a complete first year with S <= T."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast = write_hindcast(
                root / "hindcast.nc",
                inits=("1982-01-01", "1982-02-01"),
                leads=(1, 2),
                members=(0, 1),
            )
            forecast = write_forecast(
                root / "forecast.nc", init="2026-11-01", leads=(1, 2)
            )
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--leads",
                    "1-2",
                    "--lagged",
                    "--partition",
                    "both",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            z_output = next(o for o in payload["outputs"] if o["partition"] == "z")
            self.assertEqual(z_output["blocks"], 12)  # Jan..Dec 2026

            z_path = Path(z_output["path"])
            self.assertIn("_monthly_", z_path.name)
            lines = z_path.read_text(encoding="utf-8").splitlines()
            blocks = {}
            for index, line in enumerate(lines):
                if line.startswith("cpt:field="):
                    target = line.split("cpt:T=")[1].split(",")[0]
                    start = line.split("cpt:S=")[1].split(",")[0]
                    blocks[target] = (start, lines[index + 2])
            self.assertEqual(blocks["2026-01"][0], "2026-01-01T00:00")
            self.assertEqual(blocks["2026-11"][0], "2026-11-01T00:00")
            self.assertEqual(blocks["2026-12"][0], "2026-11-01T00:00")
            self.assertIn("-999", blocks["2026-03"][1])  # padded month

    def test_bad_units_block_without_force(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root, forecast_units="degC")
            out = root / "out"
            code, stdout, _stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--forecast-leads",
                    "1-2",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 2)
            payload = json.loads(stdout)
            self.assertEqual(payload["exit_code"], 2)
            self.assertEqual(payload["counts"]["errors"], 1)
            self.assertFalse(list(out.glob("*.cpt")))

    def test_bad_units_forced_writes_and_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_pair(root, forecast_units="degC")
            out = root / "out"
            code, stdout, stderr = run_cli(
                [
                    "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                    "--hindcast-file",
                    str(hindcast),
                    "--forecast-file",
                    str(forecast),
                    "--variables",
                    "t2m",
                    "--hindcast-leads",
                    "1-2",
                    "--forecast-leads",
                    "1-2",
                    "--force",
                    "--output-dir",
                    str(out),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertTrue(payload["forced"])
            self.assertEqual(payload["forced_errors"], 1)
            self.assertTrue(list(out.glob("*.cpt")))

    def test_auto_download_path(self) -> None:
        """convert can use the download service without real network access."""
        written = {"paths": []}

        class FakeDownloadService:
            def __init__(self, repository, destination, client_factory=None):
                self.destination = Path(destination)
                self.destination.mkdir(parents=True, exist_ok=True)

            def download_products(
                self,
                reference_month,
                *,
                model_id,
                variables,
                separate,
                area,
                leads,
                hindcast_leads,
                forecast_leads,
                targets,
                force,
                dry_run,
            ):
                results = []
                if "hindcast" in targets:
                    path = write_hindcast(
                        self.destination / "auto_hindcast.nc",
                        inits=("1981-11-01", "1981-12-01"),
                        leads=tuple(hindcast_leads),
                        members=(0, 1),
                    )
                    written["paths"].append(path)
                    results.append(DownloadResult(path=path, cached=False))
                if "forecast" in targets:
                    path = write_forecast(
                        self.destination / "auto_forecast.nc",
                        init=f"{reference_month}-01",
                        leads=tuple(forecast_leads),
                    )
                    written["paths"].append(path)
                    results.append(DownloadResult(path=path, cached=False))
                return results

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "out"
            with mock.patch("prometeo.cli.main.DownloadService", FakeDownloadService):
                code, stdout, stderr = run_cli(
                    [
                        "convert",
                    "--model",
                    "ecmwf",
                    "--layout",
                    "monthly",
                        "--variables",
                        "t2m",
                        "--hindcast-leads",
                        "1-2",
                        "--forecast-leads",
                        "1-2",
                        "--dest",
                        str(root / "cache"),
                        "--output-dir",
                        str(out),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(len(payload["outputs"]), 2)
            self.assertEqual(len(written["paths"]), 2)


    def test_convert_defaults_to_leads_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_leads_pair(root)
            out = root / "out"
            with mock.patch(
                "prometeo.cli.main.current_reference_month",
                return_value=YearMonth(2026, 11),
            ):
                code, stdout, stderr = run_cli(
                    [
                        "convert",
                        "--model",
                        "ecmwf",
                        "--variables",
                        "t2m",
                        "--hindcast-file",
                        str(hindcast),
                        "--forecast-file",
                        str(forecast),
                        "--output-dir",
                        str(out),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["layout"], "leads")
            self.assertEqual(payload["target_month"], 11)
            self.assertEqual(payload["partition"], "both")
            x_output = next(
                item for item in payload["outputs"] if item["partition"] == "x"
            )
            z_output = next(
                item for item in payload["outputs"] if item["partition"] == "z"
            )
            self.assertEqual(x_output["fields"], 6)
            self.assertEqual(x_output["blocks"], 12)
            self.assertEqual(z_output["blocks"], 1)

            x_path = Path(x_output["path"])
            z_path = Path(z_output["path"])
            self.assertIn("_m11_leads1-6_", x_path.name)
            self.assertIn("_z_2026-11_m11_single_", z_path.name)
            self.assertTrue(validate_lead_cpt(x_path).valid)
            self.assertTrue(validate_cpt(z_path).valid)

            x_cpt = read_lead_cpt(x_path)
            self.assertEqual(x_cpt.leads, [1, 2, 3, 4, 5, 6])
            self.assertEqual(
                [len(field.blocks) for field in x_cpt.fields], [2] * 6
            )
            self.assertEqual(
                list(x_cpt.fields[0].blocks), ["1981-11", "1982-11"]
            )
            z_cpt = read_cpt(z_path)
            self.assertEqual(z_cpt.periods, ["2026-11"])

    def test_convert_default_output_dir_is_output_model(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_leads_pair(root)
            with contextlib.chdir(root), mock.patch(
                "prometeo.cli.main.current_reference_month",
                return_value=YearMonth(2026, 11),
            ):
                code, _stdout, stderr = run_cli(
                    [
                        "convert",
                        "--model",
                        "ecmwf",
                        "--variables",
                        "t2m",
                        "--hindcast-file",
                        str(hindcast),
                        "--forecast-file",
                        str(forecast),
                    ]
                )
            self.assertEqual(code, 0, stderr)
            self.assertTrue((root / "output" / "ecmwf").is_dir())
            self.assertTrue(list((root / "output" / "ecmwf").glob("*_x_*.cpt")))
            self.assertTrue(list((root / "output" / "ecmwf").glob("*_z_*.cpt")))

    def test_ensemble_leads_and_default_output(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            hindcast, forecast = _write_leads_pair(root)
            out = root / "out"
            with mock.patch(
                "prometeo.cli.main.current_reference_month",
                return_value=YearMonth(2026, 11),
            ):
                code, _stdout, stderr = run_cli(
                    [
                        "convert",
                        "--model",
                        "ecmwf",
                        "--variables",
                        "t2m",
                        "--hindcast-file",
                        str(hindcast),
                        "--forecast-file",
                        str(forecast),
                        "--output-dir",
                        str(out),
                        "--json",
                    ]
                )
            self.assertEqual(code, 0, stderr)
            x_path = next(out.glob("*_x_*.cpt"))
            ukmo_path = out / x_path.name.replace("ecmwf_", "ukmo_", 1)
            shutil.copy(x_path, ukmo_path)

            output = out / "ensemble_x.cpt"
            code, stdout, stderr = run_cli(
                [
                    "ensemble",
                    "--inputs",
                    f"{x_path},{ukmo_path}",
                    "--output",
                    str(output),
                    "--json",
                ]
            )
            self.assertEqual(code, 0, stderr)
            payload = json.loads(stdout)
            self.assertEqual(payload["layout"], "leads")
            self.assertEqual(payload["leads"], [1, 2, 3, 4, 5, 6])
            self.assertEqual(payload["blocks"], 12)
            self.assertTrue(validate_lead_cpt(output).valid)

            # Without --output, the ensemble goes to output/ensemble/.
            with contextlib.chdir(root):
                code, _stdout, stderr = run_cli(
                    ["ensemble", "--inputs", f"{x_path},{ukmo_path}"]
                )
            self.assertEqual(code, 0, stderr)
            default_dir = root / "output" / "ensemble"
            self.assertTrue(default_dir.is_dir())
            self.assertTrue(list(default_dir.glob("*.cpt")))

    def test_model_and_variables_are_mandatory(self) -> None:
        with self.assertRaises(SystemExit):
            run_cli(["convert", "--model", "ecmwf"])
        with self.assertRaises(SystemExit):
            run_cli(["convert", "--variables", "t2m"])


if __name__ == "__main__":
    unittest.main()
