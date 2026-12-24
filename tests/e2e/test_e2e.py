"""renpho-sync against the pinned Health Assistant (compose.yml) and the Renpho
stand-in, with synthetic weigh-ins. Run by `mise run e2e`, and by every release
before anything is published.

In order: the first pass (a backfill), what it wrote and what it could not, then
the passes after it: one that must change nothing, a later weigh-in on a synced
day, a new day, and a --backfill.
"""

from __future__ import annotations

import re
import subprocess
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import CLINIC_WEIGHT, Stack

from renpho_sync import catalog
from renpho_sync.ha import HealthAssistant
from renpho_sync.sync import METHOD

TZ = ZoneInfo("Europe/Amsterdam")  # compose.yml's TZ for renpho-sync
START = datetime(2026, 3, 1, 6, 15, tzinfo=UTC)
DAYS = 30  # more than the stand-in's page of 20: renpho-api has to page back
# The definitions a fresh catalog has: weight and BMI from the clinic import, body
# fat, bone mass and BMR from the default catalog. Water, muscle mass and visceral
# fat have none, and a token's create of them is refused (500: 0.17.1, issue #370;
# 0.18.2, row-level security on biomarker_definitions).
SYNCED = {"weight", "bmi", "bodyfat", "bone", "bmr"}
UNMAPPED = {"water", "muscle", "visfat"}


def _day(i: int, at: datetime | None = None, **values: float) -> dict[str, Any]:
    when = at or START + timedelta(days=i)
    record = {
        "timeStamp": int(when.timestamp()),
        "weight": round(80.0 - i * 0.05, 2),
        "bmi": round(24.5 - i * 0.01, 2),
        "bodyfat": 20.13,
        "water": 55.0,
        "muscle": 60.2,
        "bone": 3.17,
        "visfat": 8,
        "bmr": 1703.7,
    }
    record.update(values)
    return record


WEIGH_INS = [_day(i) for i in range(DAYS)]


def _log(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def _ok(result: subprocess.CompletedProcess[str]) -> str:
    log = _log(result)
    assert result.returncode == 0, log[-4000:]
    assert "pass ok" in log, log[-4000:]
    assert " ERROR " not in log, log[-4000:]
    return log


def _counts(log: str) -> tuple[int, int, int]:
    m = re.search(r"(\d+) created, (\d+) updated, (\d+) unchanged", log)
    assert m, log[-2000:]
    created, updated, unchanged = (int(g) for g in m.groups())
    return created, updated, unchanged


def _mine(ha: HealthAssistant, patient: str, key: str) -> dict[str, dict[str, Any]]:
    """renpho-sync's readings of one metric, by local day."""
    m = next(m for m in catalog.METRICS if m.key == key)
    rows = ha.observations(patient, m.code, "2026-01-01")
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("method") == METHOD:
            at = datetime.fromisoformat(str(row["effective_datetime"]).replace("Z", "+00:00"))
            out[at.astimezone(TZ).date().isoformat()] = row
    return out


@pytest.fixture(scope="module")
def first_pass(stack: Stack) -> str:
    stack.weigh_ins(WEIGH_INS)
    return _ok(stack.sync())


def test_first_pass_backfills_every_metric_with_a_definition(first_pass: str) -> None:
    assert "(backfill)" in first_pass
    assert f"{DAYS} day(s)" in first_pass
    assert _counts(first_pass) == (DAYS * len(SYNCED), 0, 0)
    assert f"{len(SYNCED)} of 8 metrics synced" in first_pass


def test_readings_carry_value_unit_time_and_method(
    first_pass: str, stack: Stack, ha: HealthAssistant
) -> None:
    for key in SYNCED:
        m = next(m for m in catalog.METRICS if m.key == key)
        rows = _mine(ha, stack.patient_id, key)
        assert len(rows) == DAYS, key
        for i, record in enumerate(WEIGH_INS):
            day = datetime.fromtimestamp(record["timeStamp"], TZ).date().isoformat()
            row = rows[day]
            assert row["value_quantity"]["value"] == pytest.approx(record[key]), (key, day)
            assert row["value_quantity"]["unit"] == m.unit
            at = datetime.fromisoformat(str(row["effective_datetime"]).replace("Z", "+00:00"))
            assert int(at.timestamp()) == record["timeStamp"], (key, i)


def test_the_clinic_reading_on_the_same_code_is_left_alone(
    first_pass: str, stack: Stack, ha: HealthAssistant
) -> None:
    rows = ha.observations(stack.patient_id, "29463-7", "2026-01-01")
    clinic = [r for r in rows if r.get("method") != METHOD]
    assert len(clinic) == 1
    assert clinic[0]["value_quantity"]["value"] == pytest.approx(CLINIC_WEIGHT)


def test_metrics_without_a_definition_wait_for_one(
    first_pass: str, stack: Stack, ha: HealthAssistant
) -> None:
    # 0.17.1 and 0.18.2 answer 500 and roll each hand-made definition back. When this fails,
    # Health Assistant can make them: the three metrics should then sync too.
    for key in sorted(UNMAPPED):
        m = next(m for m in catalog.METRICS if m.key == key)
        assert f"tried to add biomarker {m.slug}" in first_pass
        assert not _mine(ha, stack.patient_id, key)
    codes = {str(b.get("code")) for b in ha.biomarkers()}
    assert not codes & {m.code for m in catalog.METRICS if m.key in UNMAPPED}
    assert "no definition for water, muscle, visfat" in first_pass


def test_a_second_pass_changes_nothing_and_does_not_retry_creates(
    first_pass: str, stack: Stack
) -> None:
    log = _ok(stack.sync())
    assert "(backfill)" not in log
    created, updated, unchanged = _counts(log)
    assert (created, updated) == (0, 0)
    assert unchanged > 0
    assert "tried to add biomarker" not in log  # at most one round of creates a day


def test_a_later_weigh_in_updates_that_days_readings(
    first_pass: str, stack: Stack, ha: HealthAssistant
) -> None:
    last = DAYS - 1
    later = START + timedelta(days=last, hours=10)
    stack.weigh_ins([*WEIGH_INS[:-1], _day(last, at=later, weight=78.4)])
    log = _ok(stack.sync())
    assert _counts(log)[:2] == (0, len(SYNCED))  # same day, new time: one update each
    day = later.astimezone(TZ).date().isoformat()
    row = _mine(ha, stack.patient_id, "weight")[day]
    assert row["value_quantity"]["value"] == pytest.approx(78.4)


def test_a_new_day_is_added(first_pass: str, stack: Stack, ha: HealthAssistant) -> None:
    later = START + timedelta(days=DAYS - 1, hours=10)
    days = [*WEIGH_INS[:-1], _day(DAYS - 1, at=later, weight=78.4), _day(DAYS)]
    stack.weigh_ins(days)
    log = _ok(stack.sync())
    assert _counts(log)[0] == len(SYNCED)
    assert len(_mine(ha, stack.patient_id, "bmr")) == DAYS + 1


def test_backfill_rereads_everything_and_retries_the_creates(first_pass: str, stack: Stack) -> None:
    log = _ok(stack.sync("--backfill"))
    assert "(backfill)" in log
    assert _counts(log)[:2] == (0, 0)
    assert "tried to add biomarker body-water" in log


def test_no_log_line_holds_a_measurement_value(first_pass: str, stack: Stack) -> None:
    text = "\n".join(stack.logs)
    # Decimal values only: a bare integer could be part of a timestamp or an id.
    for value in ("79.95", "78.4", "24.21", "20.13", "3.17", "1703.7", str(CLINIC_WEIGHT)):
        assert value not in text, value
