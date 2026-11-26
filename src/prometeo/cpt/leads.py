"""CPT files with multiple lead fields for one target month.

The standard GCM layout used by CPT represents each lead as a separate field:

* every field has the same ``cpt:T`` target month;
* the fields differ by ``cpt:S`` (initialization) and ``cpt:L`` (lead);
* the file declares ``cpt:nfields=N`` and stacks the time series of each field.

This module is deliberately separate from :mod:`prometeo.cpt.ensemble`, which
handles one-field files.  It provides a parser, a validator, a writer and an
equal-weight ensemble for the multi-field layout.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from prometeo.canonical.dataset import CanonicalDataset
from prometeo.cpt.mapping import replace_missing, resolve_field, to_cpt_values
from prometeo.cpt.validator import _START_PATTERN, NAMESPACE, TAG_PATTERN, _valid_period
from prometeo.shared.errors import CPTError
from prometeo.shared.io import atomic_output_path

MISSING = -999
_LEAD_PATTERN = re.compile(r"cpt:L=([0-9]+)\s*months?", re.IGNORECASE)
_REQUIRED_FIRST_TAGS = {"T", "nrow", "ncol", "units", "missing"}


@dataclass(frozen=True)
class LeadBlock:
    """One target-period block inside one lead field."""

    target: str
    start: str
    lead: int
    values: np.ndarray  # (nrow, ncol); -999 means missing


@dataclass
class LeadField:
    """One lead field: all target periods for a single lead."""

    lead: int
    blocks: dict[str, LeadBlock] = field(default_factory=dict)

    @property
    def targets(self) -> list[str]:
        return sorted(self.blocks)


@dataclass
class LeadFile:
    """Parsed multi-field CPT file."""

    path: Path
    field_name: str
    units: str
    missing: float
    latitude: np.ndarray
    longitude: np.ndarray
    fields: list[LeadField]

    @property
    def nrow(self) -> int:
        return int(self.latitude.size)

    @property
    def ncol(self) -> int:
        return int(self.longitude.size)

    @property
    def leads(self) -> list[int]:
        return sorted(field.lead for field in self.fields)


@dataclass
class LeadValidation:
    """Result of checking a multi-field CPT document."""

    valid: bool
    issues: list[str] = field(default_factory=list)


def _format_start(value: object) -> str:
    """Format ``cpt:S`` as a full ISO date (YYYY-MM-DDT00:00)."""
    year = getattr(value, "year", None)
    month = getattr(value, "month", None)
    day = getattr(value, "day", None)
    if year is not None and month is not None:
        return f"{int(year):04d}-{int(month):02d}-{int(day or 1):02d}T00:00"
    text = str(value)
    if len(text) >= 10:
        date_part = text[:10]
    elif len(text) >= 7:
        date_part = f"{text[:7]}-01"
    else:
        raise CPTError(
            f"No se pudo formatear cpt:S: {value!r}.",
            hint="Use YYYY-MM-DD o YYYY-MM.",
        )
    return f"{date_part}T00:00"


def _format_number(value: float) -> str:
    """Format one CPT value, writing missing values as -999."""
    number = float(value)
    if math.isnan(number):
        return str(MISSING)
    if number == MISSING:
        return str(MISSING)
    if not math.isfinite(number):
        raise CPTError(
            f"Valor no finito en la salida CPT: {number!r}.",
            hint="Reemplace infinitos por NaN o por un valor válido.",
        )
    return f"{number:.4f}"


def _format_coordinate(value: float) -> str:
    return f"{float(value):.2f}"


def _tags(line: str) -> dict[str, str]:
    return {key.strip(): value.strip() for key, value in TAG_PATTERN.findall(line)}


def _lead_from_tags(tags: dict[str, str], fallback: int) -> int:
    value = tags.get("L")
    if value:
        match = _LEAD_PATTERN.search(f"cpt:L={value}")
        if match:
            return int(match.group(1))
        try:
            return int(float(value.split()[0]))
        except (ValueError, IndexError):
            pass
    return fallback


def _as_float(value: str | None, name: str, path: Path) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CPTError(
            f"Valor no numérico en cpt:{name} de {path}: {value!r}."
        ) from exc


def _as_int(value: str | None, name: str, path: Path) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise CPTError(
            f"Valor no entero en cpt:{name} de {path}: {value!r}."
        ) from exc


def read_lead_cpt(path: Path) -> LeadFile:
    """Parse a multi-field (lead-field) CPT file."""
    source = Path(path)
    try:
        lines = source.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise CPTError(f"No se encontró el archivo CPT: {source}") from exc
    except OSError as exc:
        raise CPTError(f"No se pudo leer el archivo CPT: {source}") from exc

    if len(lines) < 3 or lines[0].strip() != NAMESPACE:
        raise CPTError(f"El archivo no es un CPT v10: {source}")
    match = re.fullmatch(r"cpt:nfields=(\d+)", lines[1].strip())
    if match is None:
        raise CPTError(f"Falta cpt:nfields en {source}.")
    nfields = int(match.group(1))
    if nfields < 2:
        raise CPTError(
            f"El archivo no es multi-campo (cpt:nfields={nfields}): {source}",
            hint="Use prometeo.cpt.ensemble.read_cpt para un solo campo.",
        )

    latitude: np.ndarray | None = None
    longitude: np.ndarray | None = None
    fields: list[LeadField] = []
    current: LeadField | None = None
    first_tags: dict[str, str] | None = None
    nrow = ncol = 0
    units = ""
    missing = float(MISSING)
    field_name = ""

    index = 2
    while index < len(lines):
        header = lines[index].strip()
        if not header:
            index += 1
            continue
        if "cpt:T=" not in header:
            raise CPTError(
                f"Se esperaba una cabecera de bloque en {source}, línea {index + 1}."
            )
        tags = _tags(header)
        is_new_field = "field" in tags
        if is_new_field:
            missing_tags = sorted(_REQUIRED_FIRST_TAGS - set(tags))
            if missing_tags:
                raise CPTError(
                    f"Faltan etiquetas en el primer bloque del campo "
                    f"(línea {index + 1}): {', '.join(missing_tags)}."
                )
            if tags.get("row") != "Y" or tags.get("col") != "X":
                raise CPTError(
                    f"Solo se admiten rejillas cpt:row=Y y cpt:col=X ({source})."
                )
            new_nrow = _as_int(tags["nrow"], "nrow", source)
            new_ncol = _as_int(tags["ncol"], "ncol", source)
            new_units = tags["units"]
            new_missing = _as_float(tags["missing"], "missing", source)
            new_field_name = tags.get("field", "")
            if fields:
                if new_units.strip().lower() != units.strip().lower():
                    raise CPTError(f"Las unidades cambian entre campos de {source}.")
                if not np.isclose(new_missing, missing):
                    raise CPTError(
                        f"El centinela de faltantes cambia entre campos de {source}."
                    )
                if new_field_name.lower() != field_name.lower():
                    raise CPTError(f"El nombre del campo cambia entre campos de {source}.")
                if new_nrow != nrow or new_ncol != ncol:
                    raise CPTError(f"La forma de la rejilla cambia entre campos de {source}.")
            nrow, ncol = new_nrow, new_ncol
            units, missing, field_name = new_units, new_missing, new_field_name
            first_tags = tags
            current = LeadField(lead=_lead_from_tags(tags, len(fields) + 1))
            fields.append(current)
        elif first_tags is None or current is None:
            raise CPTError(
                f"El primer bloque de {source} debe incluir cpt:field y las "
                "etiquetas completas."
            )

        target = tags.get("T")
        start = tags.get("S")
        if not target:
            raise CPTError(f"Falta cpt:T en {source}, línea {index + 1}.")
        if not _valid_period(target):
            raise CPTError(f"Periodo CPT inválido en {source}: {target!r}.")
        if start is None or not _START_PATTERN.match(start):
            raise CPTError(
                f"cpt:S inválido en {source}: {start!r}.",
                hint="Use una fecha completa YYYY-MM-DDT00:00.",
            )

        index += 1
        if index >= len(lines):
            raise CPTError(f"Falta la línea de longitudes en {source}.")
        longitude_block = np.array(
            [float(value) for value in lines[index].split()], dtype="float64"
        )
        if longitude_block.size != ncol:
            raise CPTError(
                f"La línea de longitudes de {source} tiene "
                f"{longitude_block.size} valores y se esperaban {ncol}."
            )
        if longitude is None:
            longitude = longitude_block
        elif not np.allclose(longitude, longitude_block, rtol=0.0, atol=1e-6):
            raise CPTError(f"Las longitudes cambian entre bloques de {source}.")
        index += 1

        lat_block = np.empty(nrow, dtype="float64")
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
            lat_block[row_index] = float(tokens[0])
            values[row_index] = [float(token) for token in tokens[1:]]
            index += 1
        if latitude is None:
            latitude = lat_block
        elif not np.allclose(latitude, lat_block, rtol=0.0, atol=1e-6):
            raise CPTError(f"Las latitudes cambian entre bloques de {source}.")

        values = np.where(values == missing, np.nan, values)
        if target in current.blocks:
            raise CPTError(
                f"Periodo duplicado en el campo lead {current.lead}: {target}."
            )
        current.blocks[target] = LeadBlock(
            target=target,
            start=start,
            lead=current.lead,
            values=values,
        )

    if latitude is None or longitude is None or not fields:
        raise CPTError(f"El archivo CPT no contiene campos: {source}")
    if len(fields) != nfields:
        raise CPTError(
            f"cpt:nfields={nfields} pero se encontraron {len(fields)} campos "
            f"en {source}."
        )
    return LeadFile(
        path=source,
        field_name=field_name,
        units=units,
        missing=missing,
        latitude=latitude,
        longitude=longitude,
        fields=fields,
    )


def validate_lead_cpt(path: Path) -> LeadValidation:
    """Validate the structure of a multi-field CPT file."""
    issues: list[str] = []
    try:
        parsed = read_lead_cpt(path)
    except CPTError as exc:
        return LeadValidation(False, [str(exc)])

    if not parsed.fields:
        issues.append("El archivo no contiene campos.")
    ref_targets: list[str] | None = None
    for lead_field in parsed.fields:
        if not lead_field.blocks:
            issues.append(f"El campo lead {lead_field.lead} no tiene bloques.")
            continue
        targets = lead_field.targets
        if ref_targets is None:
            ref_targets = targets
        elif targets != ref_targets:
            issues.append(
                f"El campo lead {lead_field.lead} no tiene los mismos periodos "
                "que el primero."
            )
    leads = parsed.leads
    if len(set(leads)) != len(leads):
        issues.append("Hay campos con el mismo lead.")
    if parsed.units.strip() == "":
        issues.append("cpt:units está vacío.")
    return LeadValidation(not issues, issues)


def render_lead_document(
    field_name: str,
    units: str,
    latitude: np.ndarray,
    longitude: np.ndarray,
    fields: Iterable[LeadField],
) -> str:
    """Render a multi-field lead CPT document."""
    fields = list(fields)
    if not fields:
        raise CPTError("El CPT de leads no contiene campos.")
    lines = [NAMESPACE, f"cpt:nfields={len(fields)}"]
    longitude_line = "  " + " ".join(
        _format_coordinate(value) for value in longitude
    )
    nrow = int(latitude.size)
    ncol = int(longitude.size)
    for lead_field in fields:
        targets = lead_field.targets
        if not targets:
            raise CPTError(f"El campo lead {lead_field.lead} no tiene bloques.")
        for index, target in enumerate(targets):
            block = lead_field.blocks[target]
            if index == 0:
                lines.append(
                    f"cpt:field={field_name}, cpt:S={block.start}, cpt:T={target}, "
                    f"cpt:L={block.lead} months, cpt:nrow={nrow}, cpt:ncol={ncol}, "
                    f"cpt:row=Y, cpt:col=X, cpt:units={units}, "
                    f"cpt:missing={MISSING}"
                )
            else:
                lines.append(
                    f"cpt:S={block.start}, cpt:T={target}, "
                    f"cpt:L={block.lead} months"
                )
            lines.append(longitude_line)
            for row_index in range(nrow):
                lines.append(
                    f"{_format_coordinate(latitude[row_index])} "
                    + " ".join(
                        _format_number(value) for value in block.values[row_index]
                    )
                )
    return "\n".join(lines) + "\n"


def _resolve_variable(canonical: CanonicalDataset, variable: str | None) -> str:
    if variable is None:
        names = canonical.variables
        if len(names) != 1:
            raise CPTError(
                "El archivo CPT debe contener un solo campo.",
                hint=(
                    "Indique una variable. Disponibles: "
                    f"{', '.join(sorted(names))}."
                ),
            )
        variable = names[0]
    canonical.variable(variable)  # Raises a clear CanonicalError if missing.
    return variable


def _common_targets(per_lead: dict[int, dict[str, LeadBlock]]) -> list[str]:
    sets = [set(blocks) for blocks in per_lead.values()]
    if not sets:
        return []
    return sorted(set.intersection(*sets))


def lead_target_periods(
    canonical: CanonicalDataset,
    variable: str | None,
    *,
    target_month: int,
    leads: Iterable[int],
) -> list[str]:
    """Return the common target periods without materializing grid values."""
    if not 1 <= int(target_month) <= 12:
        raise CPTError(
            f"Mes objetivo inválido: {target_month!r}.",
            hint="Use un mes entre 1 y 12.",
        )
    name = _resolve_variable(canonical, variable)
    data = canonical.variable(name)
    targets = np.asarray(data["target_period"].values).astype(str)
    lead_values = np.asarray(data["lead"].values).astype(int)
    month = f"{int(target_month):02d}"
    month_mask = np.array([period[5:7] == month for period in targets])
    per_lead: dict[int, set[str]] = {}
    for lead in sorted({int(value) for value in leads}):
        indices = np.where(month_mask & (lead_values == lead))[0]
        if indices.size == 0:
            raise CPTError(
                f"No hay datos para el mes {month} con lead {lead}.",
                hint="Revise --leads y el hindcast.",
            )
        per_lead[lead] = {str(targets[index]) for index in indices}
    sets = list(per_lead.values())
    common = sorted(set.intersection(*sets)) if sets else []
    if not common:
        raise CPTError(
            "Los leads no comparten ningún periodo objetivo.",
            hint="Compruebe que el hindcast contiene todos los leads solicitados.",
        )
    return common


def build_lead_fields(
    canonical: CanonicalDataset,
    variable: str | None,
    *,
    target_month: int,
    leads: Iterable[int],
) -> tuple[str, str, np.ndarray, np.ndarray, list[LeadField], list[str]]:
    """Select one target month and build one field per lead."""
    if not 1 <= int(target_month) <= 12:
        raise CPTError(
            f"Mes objetivo inválido: {target_month!r}.",
            hint="Use un mes entre 1 y 12.",
        )
    name = _resolve_variable(canonical, variable)
    cpt_field = resolve_field(name)
    data = canonical.variable(name)
    targets = np.asarray(data["target_period"].values).astype(str)
    lead_values = np.asarray(data["lead"].values).astype(int)
    init_values = np.asarray(data["init_time"].values)
    month = f"{int(target_month):02d}"
    month_mask = np.array([period[5:7] == month for period in targets])

    per_lead: dict[int, dict[str, LeadBlock]] = {}
    for lead in sorted({int(value) for value in leads}):
        indices = np.where(month_mask & (lead_values == lead))[0]
        if indices.size == 0:
            raise CPTError(
                f"No hay datos para el mes {month} con lead {lead}.",
                hint="Revise --leads y el hindcast.",
            )
        order = np.argsort([targets[index] for index in indices])
        indices = indices[order]
        blocks: dict[str, LeadBlock] = {}
        for index in indices:
            period = str(targets[index])
            if period in blocks:
                raise CPTError(
                    f"Periodo duplicado para el lead {lead}: {period}."
                )
            values = data.isel(target_period=int(index)).values
            cpt_values, _, _ = to_cpt_values(name, values, period)
            blocks[period] = LeadBlock(
                target=period,
                start=_format_start(init_values[index]),
                lead=lead,
                values=replace_missing(cpt_values),
            )
        per_lead[lead] = blocks

    common = _common_targets(per_lead)
    if not common:
        raise CPTError(
            "Los leads no comparten ningún periodo objetivo.",
            hint="Compruebe que el hindcast contiene todos los leads solicitados.",
        )
    fields = [
        LeadField(
            lead=lead,
            blocks={period: per_lead[lead][period] for period in common},
        )
        for lead in sorted(per_lead)
    ]
    latitude = np.asarray(data["latitude"].values, dtype=float)
    longitude = np.asarray(data["longitude"].values, dtype=float)
    return cpt_field.cpt_name, cpt_field.units, latitude, longitude, fields, common


def write_lead_cpt(
    canonical: CanonicalDataset,
    target: Path,
    *,
    target_month: int,
    leads: Iterable[int],
    variable: str | None = None,
) -> dict[str, object]:
    """Write and validate a multi-field lead CPT file."""
    field_name, units, latitude, longitude, fields, common = build_lead_fields(
        canonical,
        variable,
        target_month=target_month,
        leads=leads,
    )
    document = render_lead_document(
        field_name, units, latitude, longitude, fields
    )
    destination = Path(target)
    with atomic_output_path(destination) as temporary:
        temporary.write_text(document, encoding="utf-8")
        report = validate_lead_cpt(temporary)
        if not report.valid:
            raise CPTError(
                "El CPT de leads no pasó la validación estructural.",
                hint="; ".join(report.issues[:3]),
            )
    return {
        "path": str(destination),
        "fields": len(fields),
        "leads": sorted(field.lead for field in fields),
        "blocks": sum(len(field.blocks) for field in fields),
        "periods": {
            "count": len(common),
            "first": common[0],
            "last": common[-1],
        },
        "bytes": destination.stat().st_size,
    }


def _check_compatible(first: LeadFile, other: LeadFile) -> None:
    if other.field_name.lower() != first.field_name.lower():
        raise CPTError(
            f"El campo de {other.path} no coincide con {first.path}."
        )
    if other.units.strip().lower() != first.units.strip().lower():
        raise CPTError(
            f"Las unidades de {other.path} no coinciden con {first.path}."
        )
    if not np.isclose(other.missing, first.missing):
        raise CPTError(
            f"El centinela de faltantes de {other.path} no coincide con "
            f"{first.path}."
        )
    if other.nrow != first.nrow or other.ncol != first.ncol:
        raise CPTError(
            f"La forma de {other.path} no coincide con {first.path}."
        )
    if not (
        np.allclose(other.latitude, first.latitude, rtol=0.0, atol=1e-6)
        and np.allclose(other.longitude, first.longitude, rtol=0.0, atol=1e-6)
    ):
        raise CPTError(
            f"La rejilla de {other.path} no coincide con {first.path}."
        )


def ensemble_lead_files(inputs: Iterable[Path], output: Path) -> dict[str, object]:
    """Average compatible multi-field lead CPT files, field by field."""
    paths = [Path(path) for path in inputs]
    if len(paths) < 2:
        raise CPTError(
            "El ensamble requiere al menos dos archivos CPT.",
            hint="Use --inputs a.cpt,b.cpt[,c.cpt ...].",
        )
    files = [read_lead_cpt(path) for path in paths]
    first = files[0]
    for other in files[1:]:
        _check_compatible(first, other)

    first_by_lead = {field.lead: field for field in first.fields}
    for other in files[1:]:
        other_by_lead = {field.lead: field for field in other.fields}
        if set(other_by_lead) != set(first_by_lead):
            raise CPTError(
                f"Los leads de {other.path} no coinciden con {first.path}."
            )

    output_fields: list[LeadField] = []
    target_summary: dict[str, object] | None = None
    for lead in sorted(first_by_lead):
        per_file = [
            {field.lead: field for field in file.fields}[lead] for file in files
        ]
        common = set(per_file[0].blocks)
        for lead_field in per_file[1:]:
            common &= set(lead_field.blocks)
        if not common:
            raise CPTError(
                f"Los archivos no tienen periodos comunes para el lead {lead}."
            )
        targets = sorted(common)
        blocks: dict[str, LeadBlock] = {}
        for target in targets:
            stack = np.stack(
                [lead_field.blocks[target].values for lead_field in per_file]
            )
            valid = ~np.isnan(stack)
            counts = valid.sum(axis=0)
            mean = np.where(
                counts > 0,
                np.nansum(stack, axis=0) / np.maximum(counts, 1),
                np.nan,
            )
            blocks[target] = LeadBlock(
                target=target,
                start=per_file[0].blocks[target].start,
                lead=lead,
                values=mean,
            )
        output_fields.append(LeadField(lead=lead, blocks=blocks))
        if target_summary is None:
            target_summary = {
                "count": len(targets),
                "first": targets[0],
                "last": targets[-1],
            }

    document = render_lead_document(
        first.field_name,
        first.units,
        first.latitude,
        first.longitude,
        output_fields,
    )
    destination = Path(output)
    with atomic_output_path(destination) as temporary:
        temporary.write_text(document, encoding="utf-8")
        report = validate_lead_cpt(temporary)
        if not report.valid:
            raise CPTError(
                "El CPT del ensamble no pasó la validación estructural.",
                hint="; ".join(report.issues[:3]),
            )

    coverage = []
    for file in files:
        coverage.append(
            {
                "path": str(file.path),
                "fields": len(file.fields),
                "leads": file.leads,
                "periods": {
                    field.lead: len(field.blocks) for field in file.fields
                },
            }
        )
    return {
        "layout": "leads",
        "inputs": [str(path) for path in paths],
        "output": str(destination),
        "variable": first.field_name,
        "units": first.units,
        "grid": {"nrow": first.nrow, "ncol": first.ncol},
        "leads": sorted(field.lead for field in output_fields),
        "periods": target_summary
        or {"count": 0, "first": None, "last": None},
        "coverage": coverage,
        "blocks": sum(len(field.blocks) for field in output_fields),
        "bytes": destination.stat().st_size,
    }


def is_lead_cpt(path: Path) -> bool:
    """Return whether a CPT file declares more than one field."""
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    if len(lines) < 2:
        return False
    match = re.fullmatch(r"cpt:nfields=(\d+)", lines[1].strip())
    return match is not None and int(match.group(1)) > 1


__all__ = [
    "LeadBlock",
    "LeadField",
    "LeadFile",
    "LeadValidation",
    "build_lead_fields",
    "ensemble_lead_files",
    "is_lead_cpt",
    "lead_target_periods",
    "read_lead_cpt",
    "render_lead_document",
    "validate_lead_cpt",
    "write_lead_cpt",
]
