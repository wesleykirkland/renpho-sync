"""The eight daily values Renpho's friend endpoints return, and their place in
Health Assistant's biomarker catalog.

Units were checked against a live account (2026-12-20): weight, muscle and bone are
kg (muscle ~ fat-free mass minus bone; renpho-api's own METRICS table says % for
muscle and bone, which is wrong), body fat and water are %, BMR is kcal/day and
visceral fat is Renpho's unitless 1-59 rating.

Weight and BMI reuse the LOINC rows the catalog already has (clinic vitals from
phr-sync land on the same ones, so one trend line holds both; renpho-sync tells its
own rows apart by ``method``). The rest use the ``ha-*`` custom codes and slugs of
Health Assistant's Health Connect type map (docs/HEALTH_CONNECT_TYPE_MAP.md), so a
phone source added later lands on the same definitions. No LOINC code is invented.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from renpho_sync.ha import HealthAssistant
from renpho_sync.metrics import Metrics

log = logging.getLogger("renpho_sync")

# A FHIR code-system URI: defined with http://, never fetched.
LOINC = "http://loinc.org"  # NOSONAR


@dataclass(frozen=True)
class Metric:
    key: str  # Renpho's trend parameter
    code: str
    coding_system: str  # loinc | custom
    slug: str
    name: str
    unit: str
    aliases: tuple[str, ...] = field(default_factory=tuple)


METRICS: tuple[Metric, ...] = (
    Metric("weight", "29463-7", "loinc", "body-weight", "Body Weight", "kg", ("Weight",)),
    Metric("bmi", "39156-5", "loinc", "body-mass-index", "Body Mass Index", "kg/m2", ("BMI",)),
    Metric(
        "bodyfat",
        "ha-body-fat",
        "custom",
        "body-fat",
        "Body Fat Percentage",
        "%",
        ("Body fat", "Body fat %"),
    ),
    Metric(
        "water",
        "ha-body-water",
        "custom",
        "body-water",
        "Body Water Percentage",
        "%",
        ("Body water", "Body water %"),
    ),
    Metric("muscle", "ha-muscle-mass", "custom", "muscle-mass", "Muscle Mass", "kg"),
    Metric("bone", "ha-bone-mass", "custom", "bone-mass", "Bone Mass", "kg"),
    Metric(
        "visfat",
        "ha-visceral-fat",
        "custom",
        "visceral-fat",
        "Visceral Fat Rating",
        "level",
        ("Visceral fat",),
    ),
    Metric(
        "bmr",
        "ha-basal-metabolic-rate",
        "custom",
        "basal-metabolic-rate",
        "Basal Metabolic Rate",
        "kcal/day",
        ("BMR",),
    ),
)

# Where the definitions come from on Health Assistant 0.17.1 (checked live
# 2026-12-20): every hand-made catalog write - unit or biomarker, API or app - rolls
# back (seed_item_provenance row-level security, upstream #370; fixed by #372 in 0.18).
# On 0.18.2 (checked 2026-12-24) a token made by a tenant role (Admin, Manager) makes
# them; one made by the setup system admin answers 500 (its creates are system-scoped,
# which the token's row-level security context refuses). Seed applies are unaffected, and seed pack v2026.12.10.1
# (health-assistant-seeds) carries body-fat, bone-mass and basal-metabolic-rate plus
# the kg and kcal/day units; an admin applies it on the Sources page. Body water,
# muscle mass and visceral fat are in no pack. So renpho-sync never creates units,
# tries a missing definition at most once a day (each failure is a traceback in
# Health Assistant's log), and syncs the metrics that have one: a definition that
# appears later gets its metric's whole history on the next pass (sync.State).


def coding(m: Metric) -> dict[str, Any]:
    """The Observation ``code`` for a metric. Health Assistant's list filter matches
    ``code.coding[0].code``, so the code goes first."""
    entry: dict[str, Any] = {"code": m.code, "display": m.name}
    if m.coding_system == "loinc":
        entry["system"] = LOINC
    return {"text": m.name, "coding": [entry]}


def _find(rows: list[dict[str, Any]], m: Metric) -> dict[str, Any] | None:
    for row in rows:
        if str(row.get("code") or "") == m.code:
            return row
    for row in rows:
        if row.get("slug") == m.slug:
            return row
    return None


def _create(ha: HealthAssistant, m: Metric, units: set[str]) -> None:
    body: dict[str, Any] = {
        "slug": m.slug,
        "name": m.name,
        "code": m.code,
        "coding_system": m.coding_system,
        "aliases": list(m.aliases),
        "value_type": "quantity",  # the enum is lowercase; "QUANTITY" is a 422
        "is_telemetry": False,
        "description": f"Smart scale reading (renpho-sync), in {m.unit}.",
    }
    if m.unit in units:
        body["preferred_unit_symbol"] = m.unit
    status = ha.create_biomarker(body)
    log.info("catalog: tried to add biomarker %s (HTTP %d)", m.slug, status)


def ensure(
    ha: HealthAssistant, metrics: Metrics, *, try_create: bool
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """(definition by Renpho key, keys still without one). With ``try_create``, a
    missing definition is created first; a create Health Assistant rolls back just
    leaves its key in the missing list."""
    rows = ha.biomarkers()
    found = {m.key: row for m in METRICS if (row := _find(rows, m)) is not None}
    absent = [m for m in METRICS if m.key not in found]
    if absent and try_create:
        units = {str(u.get("symbol")) for u in ha.units()}
        for m in absent:
            _create(ha, m, units)
        rows = ha.biomarkers()
        for m in absent:
            if (row := _find(rows, m)) is not None:
                found[m.key] = row
                metrics.inc("renpho_sync_catalog_added_total", kind="biomarker")
    missing = [m.key for m in METRICS if m.key not in found]
    for m in METRICS:
        metrics.set("renpho_sync_metric_unmapped", 1 if m.key in missing else 0, metric=m.key)
    return found, missing
