"""Equal-weight averaging of CPT files (multi-model ensemble at file level).

This module works only with the CPT gridded ASCII format: it never opens
NetCDF, the canonical layer or the download cache.  Any structurally
compatible CPT v10+ gridded file can be averaged, including files produced by
other tools.

Rules:

* inputs must share field, units, missing sentinel, shape and grid;
* target periods are intersected (only ``cpt:T`` present in every input);
* values are averaged with equal weights and missing sentinels are skipped
  per cell; a cell missing in every input stays missing;
* the output uses the same header conventions as the generated files (full
  ``cpt:S``, no legacy date-list line) and is validated before publication.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from prometeo.cpt.validator import NAMESPACE, TAG_PATTERN, validate_cpt
from prometeo.cpt.writer import _format_coordinate, _format_number
from prometeo.shared.errors import CPTError
from prometeo.shared.io import atomic_output_path

MISSING = -999


@dataclass(frozen=True)
class CPTBlock:
    """One target-period block of a CPT file."""

    target: str                      # cpt:T (YYYY-MM)
    start: str | None                # cpt:S as written (may be month-only)
    latitude: np.ndarray             # 1-D
    longitude: np.ndarray            # 1-D
    values: np.ndarray               # (nrow, ncol), NaN for missing


@dataclass
class CPTFile:
    """Parsed CPT file: grid metadata and blocks keyed by target period."""

    path: Path
    field: str
    units: str
    missing: float
    latitude: np.ndarray
    longitude: np.ndarray
    blocks: dict[str, CPTBlock] = field(default_factory=dict)

    @property
    def nrow(self) -> int:
        return int(self.latitude.size)

    @property
    def ncol(self) -> int:
        return int(self.longitude.size)

    @property
    def periods(self) -> list[str]:
        return sorted(self.blocks)


def _read_text(path: Path) -> list[str]:
    try:
        return Path(path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise CPTError(
            f"No se encontró el archivo CPT: {path}",
            hint="Verifique la ruta de entrada.",
        ) from exc
    except OSError as exc:
        raise CPTError(
            f"No se pudo leer el archivo CPT: {path}",
            hint=str(exc),
        ) from exc


def _tags(line: str) -> dict[str, str]:
    """Parse the ``cpt:tag=value`` pairs of one block header."""
    return {key.strip(): value.strip() for key, value in TAG_PATTERN.findall(line)}


def _as_float(value: str | None, field_name: str, path: Path) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CPTError(
            f"Valor no numérico en cpt:{field_name} de {path}: {value!r}.",
            hint="Revise la cabecera del bloque.",
        ) from exc


def _as_int(value: str | None, field_name: str, path: Path) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CPTError(
            f"Valor no entero en cpt:{field_name} de {path}: {value!r}.",
            hint="Revise la cabecera del bloque.",
        ) from exc


def read_cpt(path: Path) -> CPTFile:
    """Parse one CPT gridded file into blocks keyed by target period."""
    source = Path(path)
    lines = _read_text(source)
    if len(lines) < 3:
        raise CPTError(f"El archivo CPT está incompleto: {source}")

    if lines[0].strip() != NAMESPACE:
        raise CPTError(
            f"El archivo no es un CPT v10: {source}",
            hint=f"Se esperaba: {NAMESPACE}",
        )

    index = 1
    if not lines[index].strip().startswith("cpt:nfields=1"):
        raise CPTError(
            f"Solo se admiten archivos con un campo (cpt:nfields=1): {source}"
        )
    index += 1

    # Optional legacy date-list line (v10). It is ignored for alignment.
    if index < len(lines) and lines[index].strip().startswith("cpt:T "):
        index += 1

    parsed: CPTFile | None = None
    while index < len(lines):
        header = lines[index].strip()
        if not header:
            index += 1
            continue
        if "cpt:T=" not in header:
            raise CPTError(
                f"Se esperaba una cabecera de bloque en {source}, línea {index + 1}.",
                hint="Cada bloque debe empezar por cpt:field=..., cpt:T=...",
            )

        tags = _tags(header)
        required = {"T", "nrow", "ncol", "units", "missing"}
        missing_tags = sorted(required - set(tags))
        if missing_tags:
            raise CPTError(
                f"Faltan etiquetas en {source}, línea {index + 1}: "
                f"{', '.join(missing_tags)}."
            )
        if tags.get("row") != "Y" or tags.get("col") != "X":
            raise CPTError(
                f"Solo se admiten rejillas cpt:row=Y y cpt:col=X ({source})."
            )

        target = tags["T"]
        if not target or "/" in target:
            raise CPTError(
                f"Periodo objetivo no mensual en {source}: {target!r}.",
                hint="El ensamble de archivos admite cpt:T en formato YYYY-MM.",
            )

        nrow = _as_int(tags["nrow"], "nrow", source)
        ncol = _as_int(tags["ncol"], "ncol", source)
        missing = _as_float(tags["missing"], "missing", source)
        units = tags["units"]
        field_name = tags.get("field", "")

        index += 1
        if index >= len(lines):
            raise CPTError(f"Falta la línea de longitudes en {source}.")
        longitude = np.array(
            [float(value) for value in lines[index].split()], dtype="float64"
        )
        if longitude.size != ncol:
            raise CPTError(
                f"La línea de longitudes de {source} tiene {longitude.size} "
                f"valores y se esperaban {ncol}."
            )
        index += 1

        latitude = np.empty(nrow, dtype="float64")
        values = np.empty((nrow, ncol), dtype="float64")
        for row_index in range(nrow):
            if index >= len(lines):
                raise CPTError(f"Faltan filas de datos en {source}.")
            tokens = lines[index].split()
            if len(tokens) != ncol + 1:
                raise CPTError(
                    f"Fila {row_index + 1} de {source}: se esperaban "
                    f"{ncol + 1} valores y se encontraron {len(tokens)}."
                )
            latitude[row_index] = float(tokens[0])
            values[row_index] = [float(token) for token in tokens[1:]]
            index += 1

        values = np.where(values == missing, np.nan, values)

        if parsed is None:
            parsed = CPTFile(
                path=source,
                field=field_name,
                units=units,
                missing=missing,
                latitude=latitude,
                longitude=longitude,
            )
        else:
            if field_name.lower() != parsed.field.lower():
                raise CPTError(
                    f"El campo de {source} ({field_name!r}) no coincide con "
                    f"{parsed.path} ({parsed.field!r})."
                )
            if units.strip().lower() != parsed.units.strip().lower():
                raise CPTError(
                    f"Las unidades de {source} ({units!r}) no coinciden con "
                    f"{parsed.path} ({parsed.units!r})."
                )
            if not np.isclose(missing, parsed.missing):
                raise CPTError(
                    f"El centinela de faltantes de {source} ({missing!r}) no "
                    f"coincide con {parsed.path} ({parsed.missing!r})."
                )
            if nrow != parsed.nrow or ncol != parsed.ncol:
                raise CPTError(
                    f"La forma de {source} ({nrow}x{ncol}) no coincide con "
                    f"{parsed.path} ({parsed.nrow}x{parsed.ncol})."
                )
            if not (
                np.allclose(latitude, parsed.latitude, rtol=0.0, atol=1e-6)
                and np.allclose(longitude, parsed.longitude, rtol=0.0, atol=1e-6)
            ):
                raise CPTError(
                    f"La rejilla de {source} no coincide con {parsed.path}.",
                    hint="Las coordenadas de latitud/longitud deben ser idénticas.",
                )

        if target in parsed.blocks:
            raise CPTError(f"Periodo duplicado en {source}: {target}.")
        parsed.blocks[target] = CPTBlock(
            target=target,
            start=tags.get("S"),
            latitude=latitude,
            longitude=longitude,
            values=values,
        )

    if parsed is None or not parsed.blocks:
        raise CPTError(f"El archivo CPT no contiene bloques: {source}")
    return parsed


def _normalise_start(start: str | None, target: str) -> str:
    """Return a full start date (YYYY-MM-DDT00:00) that is not after target."""
    date = f"{target}-01"
    if start:
        text = str(start).strip()
        if "/" in text:
            text = text.split("/", 1)[0]
        if len(text) >= 10:
            date = text[:10]
        elif len(text) >= 7:
            date = f"{text[:7]}-01"
    # CPT rejects a target period before its initialization.
    if date[:7] > target:
        date = f"{target}-01"
    return f"{date}T00:00"


def _render(
    template: CPTFile,
    blocks: Iterable[tuple[str, str, np.ndarray]],
) -> str:
    """Render the ensemble CPT document."""
    lines = [NAMESPACE, "cpt:nfields=1"]
    longitude_line = "  " + " ".join(
        _format_coordinate(value) for value in template.longitude
    )
    for target, start, values in blocks:
        lines.append(
            f"cpt:field={template.field}, cpt:S={start}, cpt:T={target}, "
            f"cpt:nrow={template.nrow}, cpt:ncol={template.ncol}, "
            f"cpt:row=Y, cpt:col=X, cpt:units={template.units}, "
            f"cpt:missing={MISSING}"
        )
        lines.append(longitude_line)
        for row_index in range(template.nrow):
            row = " ".join(_format_number(value) for value in values[row_index])
            lines.append(
                f"{_format_coordinate(template.latitude[row_index])} {row}"
            )
    return "\n".join(lines) + "\n"


def _check_compatible(first: CPTFile, other: CPTFile) -> None:
    """Refuse files that cannot be averaged cell by cell."""
    if other.field.lower() != first.field.lower():
        raise CPTError(
            f"El campo de {other.path} ({other.field!r}) no coincide con "
            f"{first.path} ({first.field!r})."
        )
    if other.units.strip().lower() != first.units.strip().lower():
        raise CPTError(
            f"Las unidades de {other.path} ({other.units!r}) no coinciden con "
            f"{first.path} ({first.units!r})."
        )
    if not np.isclose(other.missing, first.missing):
        raise CPTError(
            f"El centinela de faltantes de {other.path} ({other.missing!r}) no "
            f"coincide con {first.path} ({first.missing!r})."
        )
    if other.nrow != first.nrow or other.ncol != first.ncol:
        raise CPTError(
            f"La forma de {other.path} ({other.nrow}x{other.ncol}) no coincide "
            f"con {first.path} ({first.nrow}x{first.ncol})."
        )
    if not (
        np.allclose(other.latitude, first.latitude, rtol=0.0, atol=1e-6)
        and np.allclose(other.longitude, first.longitude, rtol=0.0, atol=1e-6)
    ):
        raise CPTError(
            f"La rejilla de {other.path} no coincide con {first.path}.",
            hint="Las coordenadas de latitud/longitud deben ser idénticas.",
        )


def ensemble_cpt_files(inputs: Iterable[Path], output: Path) -> dict[str, object]:
    """Average compatible CPT files and write one ensemble CPT file."""
    paths = [Path(path) for path in inputs]
    if len(paths) < 2:
        raise CPTError(
            "El ensamble requiere al menos dos archivos CPT.",
            hint="Use --inputs a.cpt,b.cpt[,c.cpt ...].",
        )

    files = [read_cpt(path) for path in paths]
    first = files[0]
    for cpt_file in files[1:]:
        _check_compatible(first, cpt_file)

    common = set(first.blocks)
    for cpt_file in files[1:]:
        common &= set(cpt_file.blocks)
    if not common:
        ranges = "; ".join(
            f"{cpt_file.path.name}: {cpt_file.periods[0]}..{cpt_file.periods[-1]}"
            for cpt_file in files
        )
        raise CPTError(
            "Los archivos no tienen periodos objetivo comunes.",
            hint=f"Periodos por archivo: {ranges}.",
        )
    periods = sorted(common)

    output_blocks: list[tuple[str, str, np.ndarray]] = []
    for period in periods:
        stack = np.stack([cpt_file.blocks[period].values for cpt_file in files])
        valid = ~np.isnan(stack)
        counts = valid.sum(axis=0)
        sums = np.nansum(stack, axis=0)
        mean = np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)
        start = _normalise_start(first.blocks[period].start, period)
        output_blocks.append((period, start, mean))

    document = _render(first, output_blocks)
    destination = Path(output)
    with atomic_output_path(destination) as temporary:
        temporary.write_text(document, encoding="utf-8")
        report = validate_cpt(temporary)
        if not report.valid:
            details = "; ".join(
                f"{issue.code}: {issue.message}" for issue in report.issues[:3]
            )
            raise CPTError(
                "El CPT del ensamble no pasó la validación estructural.",
                hint=details,
            )

    coverage = [
        {
            "path": str(cpt_file.path),
            "periods": len(cpt_file.blocks),
            "kept": len(periods),
            "dropped": len(cpt_file.blocks) - len(periods),
        }
        for cpt_file in files
    ]
    return {
        "inputs": [str(path) for path in paths],
        "output": str(destination),
        "variable": first.field,
        "units": first.units,
        "grid": {"nrow": first.nrow, "ncol": first.ncol},
        "periods": {
            "count": len(periods),
            "first": periods[0],
            "last": periods[-1],
        },
        "coverage": coverage,
        "blocks": len(periods),
        "bytes": destination.stat().st_size,
    }


__all__ = ["CPTBlock", "CPTFile", "ensemble_cpt_files", "read_cpt"]
