"""renpho-sync: Renpho (friend reader account) -> Health Assistant.

Passes run against a fake Renpho client and an in-memory Health Assistant behind
an httpx MockTransport. No real account is touched.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest

from renpho_sync import catalog, sync
from renpho_sync.ha import HealthAssistant, SyncError
from renpho_sync.metrics import Metrics
from renpho_sync.sync import (
    METHOD,
    Config,
    Reading,
    State,
    locked_pass,
    readings,
    resolve_friend,
)

TZ = ZoneInfo("America/Toronto")
PATIENT = "0b9a6f0e-3c1d-4e8a-9f2b-7d6c5b4a3210"


def _ts(iso: str) -> int:
    return int(datetime.fromisoformat(iso).timestamp())


def _day(iso: str, **values: float) -> dict[str, Any]:
    base = {
        "weight": 80.0,
        "bmi": 24.0,
        "bodyfat": 18.0,
        "water": 58.0,
        "muscle": 62.0,
        "bone": 3.2,
        "visfat": 7.0,
        "bmr": 1750.0,
    }
    base.update(values)
    return {"day": iso[:10], "timeStamp": _ts(iso), **base}


class FakeRenpho:
    def __init__(self, days: list[dict[str, Any]], friends: list[str] | None = None) -> None:
        self.days = days
        self.friends = ["1234567890"] if friends is None else friends
        self.calls: list[dict[str, Any]] = []
        self.token_expires_at = 1_900_000_000

    def get_friends(self) -> list[dict[str, Any]]:
        return [{"userId": f, "accountName": "owner"} for f in self.friends]

    def get_friend_measurements(self, friend_id: str, **kw: Any) -> list[dict[str, Any]]:
        self.calls.append({"friend_id": friend_id, **kw})
        since = kw.get("since") or 0
        return [d for d in self.days if d["timeStamp"] >= since]


class FakeHA:
    """Just enough of Health Assistant 0.17.1: units, biomarkers, observations."""

    def __init__(self, *, fail_create_with_500: bool = False, refuse_creates: bool = False) -> None:
        self.units = [{"id": str(uuid.uuid4()), "symbol": "%", "name": "Percentage"}]
        # The live catalog's rows: weight and BMI exist under their LOINC codes.
        self.biomarkers = [
            {
                "id": str(uuid.uuid4()),
                "slug": "weight-dosing",
                "name": "Weight Dosing",
                "code": "29463-7",
                "coding_system": "LOINC",
            },
            {
                "id": str(uuid.uuid4()),
                "slug": "body-mass-index-measured",
                "name": "Body Mass Index Measured",
                "code": "39156-5",
                "coding_system": "LOINC",
            },
        ]
        self.observations: list[dict[str, Any]] = []
        self.fail_create_with_500 = fail_create_with_500
        self.refuse_creates = refuse_creates
        self.requests: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Host"] == "health.example.org"
        assert request.headers["Authorization"] == "Bearer ha_pat_test"
        path, method = request.url.path.removeprefix("/api/v1"), request.method
        self.requests.append((method, path))
        body = json.loads(request.content) if request.content else None
        if (method, path) == ("GET", "/biomarkers/units"):
            return httpx.Response(200, json=self.units)
        if (method, path) == ("POST", "/biomarkers/units"):
            # 0.17.1: seed_item_provenance RLS rolls every hand-made unit back.
            return httpx.Response(400, json={"detail": "Request could not be completed"})
        if (method, path) == ("GET", "/biomarkers/"):
            return httpx.Response(200, json=self.biomarkers)
        if (method, path) == ("POST", "/biomarkers/"):
            assert body["value_type"] == "quantity"  # the enum is lowercase (422 otherwise)
            unit = body.get("preferred_unit_symbol")
            assert unit is None or unit in {u["symbol"] for u in self.units}
            if self.refuse_creates:
                # 0.17.1 as it is live: seed_item_provenance RLS, rolled back, a 500.
                return httpx.Response(500, json={})
            self.biomarkers.append({"id": str(uuid.uuid4()), **body})
            # Health Assistant issue #370: saved, then a 500.
            return httpx.Response(500 if self.fail_create_with_500 else 201, json={})
        if (method, path) == ("GET", "/observations"):
            q = request.url.params
            rows = [
                o
                for o in self.observations
                if o["subject"]["reference"] == f"Patient/{q['patient_id']}"
                and o["code"]["coding"][0]["code"] == q["code"]
                and o["effective_datetime"][:10] >= q["start_date"][:10]
            ]
            off, lim = int(q["offset"]), int(q["limit"])
            return httpx.Response(200, json={"items": rows[off : off + lim], "total": len(rows)})
        if (method, path) == ("POST", "/observations"):
            row = {"id": str(uuid.uuid4()), **body}
            self.observations.append(row)
            return httpx.Response(200, json=row)
        if method == "PUT" and path.startswith("/observations/"):
            oid = path.rsplit("/", 1)[1]
            row = next(o for o in self.observations if o["id"] == oid)
            row.update(body)
            return httpx.Response(200, json=row)
        return httpx.Response(404, json={"detail": f"no route {method} {path}"})

    def mine(self) -> list[dict[str, Any]]:
        return [o for o in self.observations if o.get("method") == METHOD]


def _cfg(tmp_path: Path, **over: Any) -> Config:
    env = {
        "HA_URL": "http://health-assistant-backend:8000",
        "HA_HOST": "health.example.org",
        "RENPHO_SYNC_RENPHO_EMAIL": "reader@example.org",
        "RENPHO_SYNC_RENPHO_PASSWORD": "pw",
        "RENPHO_SYNC_HA_API_TOKEN": "ha_pat_test",
        "RENPHO_SYNC_HA_PATIENT_ID": PATIENT,
        "RENPHO_SYNC_STATE_DIR": str(tmp_path),
        "TZ": "America/Toronto",
    }
    env.update(over)
    return Config.from_env(env)


def _ha(fake: FakeHA) -> HealthAssistant:
    return HealthAssistant(
        "http://health-assistant-backend:8000",
        host="health.example.org",
        token="ha_pat_test",
        transport=httpx.MockTransport(fake),
    )


def _run(cfg: Config, renpho: FakeRenpho, ha: FakeHA, **kw: Any) -> bool:
    return locked_pass(cfg, Metrics(), client_factory=lambda _c: renpho, ha=_ha(ha), **kw)


# --- configuration -----------------------------------------------------------------


def test_unconfigured_names_every_missing_secret(tmp_path: Path) -> None:
    cfg = Config.from_env({"RENPHO_SYNC_STATE_DIR": str(tmp_path)})
    assert cfg.problems() == [
        "HA_URL is not set",
        "RENPHO_SYNC_RENPHO_EMAIL is not set",
        "RENPHO_SYNC_RENPHO_PASSWORD is not set",
        "RENPHO_SYNC_HA_API_TOKEN is not set",
        "RENPHO_SYNC_HA_PATIENT_ID is not set",
    ]
    assert _cfg(tmp_path).problems() == []


def test_friend_is_the_only_one_or_the_configured_one() -> None:
    assert resolve_friend(FakeRenpho([]), "") == "1234567890"
    assert resolve_friend(FakeRenpho([], ["1", "2"]), "2") == "2"
    two, none, one = FakeRenpho([], ["1", "2"]), FakeRenpho([], []), FakeRenpho([])
    with pytest.raises(SyncError, match="2 friends; set RENPHO_SYNC_FRIEND_ID"):
        resolve_friend(two, "")
    with pytest.raises(SyncError, match="no friends"):
        resolve_friend(none, "")
    with pytest.raises(SyncError, match="not among"):
        resolve_friend(one, "999")


# --- Renpho records -> readings ------------------------------------------------------


def test_readings_use_the_local_day_and_skip_zeros() -> None:
    # 23:30 in Toronto on the 7th is the 8th in UTC: the reading belongs to the 7th.
    rs = readings([_day("2026-12-07T23:30:00-05:00", visfat=0)], TZ)
    assert {r.day for r in rs} == {"2026-12-07"}
    assert "visfat" not in {r.key for r in rs}
    assert len(rs) == 7
    weight = next(r for r in rs if r.key == "weight")
    assert weight.at == datetime.fromisoformat("2026-12-07T23:30:00-05:00")


def test_readings_keep_the_last_weigh_in_of_a_day_and_accept_milliseconds() -> None:
    early = _day("2026-12-07T07:00:00-05:00", weight=81.0)
    late = _day("2026-12-07T21:00:00-05:00", weight=80.2)
    late["timeStamp"] *= 1000  # some endpoints answer in milliseconds
    rs = readings([late, early], TZ)
    assert [r.value for r in rs if r.key == "weight"] == [80.2]


def test_every_metric_has_a_unique_code() -> None:
    assert len({m.code for m in catalog.METRICS}) == len(catalog.METRICS)
    # Weight and BMI land on the LOINC rows clinic vitals use.
    by_key = {m.key: m for m in catalog.METRICS}
    assert (by_key["weight"].code, by_key["bmi"].code) == ("29463-7", "39156-5")
    assert catalog.coding(by_key["weight"])["coding"][0]["system"] == "http://loinc.org"
    assert "system" not in catalog.coding(by_key["bodyfat"])["coding"][0]


# --- catalog -------------------------------------------------------------------------


def test_catalog_adds_missing_biomarkers_once_and_never_a_unit(tmp_path: Path) -> None:
    fake = FakeHA()
    found, missing = catalog.ensure(_ha(fake), Metrics(), try_create=True)
    assert set(found) == {m.key for m in catalog.METRICS}
    assert missing == []
    assert found["weight"]["slug"] == "weight-dosing"  # reused, not duplicated
    assert len(fake.biomarkers) == 2 + 6
    assert ("POST", "/biomarkers/units") not in fake.requests
    # A preferred unit only where the catalog already has the symbol.
    by_slug = {b["slug"]: b for b in fake.biomarkers}
    assert by_slug["body-fat"]["preferred_unit_symbol"] == "%"
    assert "preferred_unit_symbol" not in by_slug["muscle-mass"]
    assert "in kg" in by_slug["muscle-mass"]["description"]
    posts = [r for r in fake.requests if r[0] == "POST"]
    catalog.ensure(_ha(fake), Metrics(), try_create=True)
    assert [r for r in fake.requests if r[0] == "POST"] == posts  # nothing more


def test_catalog_tolerates_the_500_after_save(tmp_path: Path) -> None:
    fake = FakeHA(fail_create_with_500=True)
    found, missing = catalog.ensure(_ha(fake), Metrics(), try_create=True)
    assert set(found) == {m.key for m in catalog.METRICS}
    assert missing == []


def test_the_seed_pack_slugs_and_units_match(tmp_path: Path) -> None:
    """health-assistant-seeds v2026.12.10.1 ships these three definitions; a seed
    apply must land on the rows renpho-sync looks for, with the unit it writes."""
    by_key = {m.key: m for m in catalog.METRICS}
    assert (by_key["bodyfat"].code, by_key["bodyfat"].slug, by_key["bodyfat"].unit) == (
        "ha-body-fat",
        "body-fat",
        "%",
    )
    assert (by_key["bone"].code, by_key["bone"].unit) == ("ha-bone-mass", "kg")
    assert (by_key["bmr"].code, by_key["bmr"].unit) == ("ha-basal-metabolic-rate", "kcal/day")


def test_a_refused_create_leaves_the_metric_unsynced_and_the_pass_clean(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Live 2026-12-20 on 0.17.1: every hand-made biomarker 500s and is rolled back.
    The metrics that have a definition sync; the rest wait, and creates are tried at
    most once a day."""
    cfg = _cfg(tmp_path)
    renpho = FakeRenpho([_day("2018-04-29T08:00:00-04:00"), _day("2026-12-08T07:10:00-05:00")])
    fake = FakeHA(refuse_creates=True)
    metrics = Metrics()
    run = lambda: locked_pass(cfg, metrics, client_factory=lambda _c: renpho, ha=_ha(fake))  # noqa: E731
    assert run()
    assert {o["code"]["coding"][0]["code"] for o in fake.mine()} == {"29463-7", "39156-5"}
    assert len(fake.mine()) == 4  # weight and BMI, both days
    assert metrics.get("renpho_sync_metric_unmapped", metric="bodyfat") == 1
    assert metrics.get("renpho_sync_metric_unmapped", metric="weight") == 0
    assert "not synced until one exists" in caplog.text
    posts = sum(1 for r in fake.requests if r == ("POST", "/biomarkers/"))
    assert posts == 6

    assert run()  # an hour later: no second round of creates
    assert sum(1 for r in fake.requests if r == ("POST", "/biomarkers/")) == posts
    assert renpho.calls[-1]["max_pages"] == 5  # weight and BMI only look back

    # A seed apply adds body fat: the next pass backfills its whole history.
    fake.biomarkers.append(
        {"id": str(uuid.uuid4()), "slug": "body-fat", "code": "ha-body-fat", "name": "Body Fat"}
    )
    assert run()
    assert renpho.calls[-1]["since"] == _ts("2015-01-01T00:00:00-05:00")
    fat = [o for o in fake.mine() if o["code"]["coding"][0]["code"] == "ha-body-fat"]
    assert sorted(o["effective_datetime"][:10] for o in fat) == ["2018-04-29", "2026-12-08"]
    assert len(fake.mine()) == 6  # weight and BMI not duplicated by the wider read
    assert metrics.get("renpho_sync_metric_unmapped", metric="bodyfat") == 0

    # --backfill retries the creates straight away.
    assert locked_pass(cfg, metrics, backfill=True, client_factory=lambda _c: renpho, ha=_ha(fake))
    assert sum(1 for r in fake.requests if r == ("POST", "/biomarkers/")) == posts + 5


def test_a_403_names_the_token_not_the_role() -> None:
    ha = HealthAssistant(
        "http://x",
        host="h",
        token="t",
        transport=httpx.MockTransport(lambda r: httpx.Response(403, json={"detail": "no"})),
    )
    with pytest.raises(SyncError, match="lacks the permission"):
        ha.units()


# --- passes --------------------------------------------------------------------------


def test_first_pass_backfills_then_later_passes_look_back(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    renpho = FakeRenpho([_day("2018-04-29T08:00:00-04:00"), _day("2026-12-08T07:10:00-05:00")])
    fake = FakeHA()
    assert _run(cfg, renpho, fake)
    first = renpho.calls[-1]
    assert first["since"] == _ts("2015-01-01T00:00:00-05:00")
    assert first["max_pages"] == 100
    assert len(fake.mine()) == 16  # 8 metrics x 2 days
    assert json.loads((tmp_path / "state.json").read_text())["last_day"] == "2026-12-08"

    assert _run(cfg, renpho, fake)
    again = renpho.calls[-1]
    assert again["since"] == _ts("2026-11-24T00:00:00-05:00")  # 14 days before the last
    assert again["max_pages"] == 5
    assert len(fake.mine()) == 16  # nothing duplicated


def test_a_later_weigh_in_updates_that_days_reading(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    renpho = FakeRenpho([_day("2026-12-08T07:10:00-05:00", weight=80.0)])
    fake = FakeHA()
    assert _run(cfg, renpho, fake)
    renpho.days = [_day("2026-12-08T20:45:00-05:00", weight=79.6)]
    assert _run(cfg, renpho, fake)
    weights = [o for o in fake.mine() if o["code"]["coding"][0]["code"] == "29463-7"]
    assert len(weights) == 1
    assert weights[0]["value_quantity"] == {"value": 79.6, "unit": "kg"}
    assert weights[0]["effective_datetime"] == "2026-12-08T20:45:00-05:00"
    assert ("PUT", f"/observations/{weights[0]['id']}") in fake.requests


def test_clinic_readings_with_the_same_code_are_never_touched(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    fake = FakeHA()
    clinic = {
        "id": "clinic-1",
        "subject": {"reference": f"Patient/{PATIENT}"},
        "code": {"text": "Weight", "coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
        "value_quantity": {"value": 176.0, "unit": "[lb_av]"},
        "effective_datetime": "2026-12-08T14:00:00+00:00",
        "method": None,
    }
    fake.observations.append(dict(clinic))
    assert _run(cfg, FakeRenpho([_day("2026-12-08T07:10:00-05:00")]), fake)
    assert fake.observations[0] == clinic
    assert len([o for o in fake.observations if o["code"]["coding"][0]["code"] == "29463-7"]) == 2


def test_reading_bodies_carry_biomarker_method_and_local_time(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    fake = FakeHA()
    assert _run(cfg, FakeRenpho([_day("2026-07-01T06:30:00-04:00")]), fake)
    fat = next(o for o in fake.mine() if o["code"]["coding"][0]["code"] == "ha-body-fat")
    bio = next(b for b in fake.biomarkers if b.get("slug") == "body-fat")
    assert fat["biomarker_id"] == bio["id"]
    assert fat["patient_id"] == PATIENT
    assert fat["status"] == "final"
    assert fat["effective_datetime"] == "2026-07-01T06:30:00-04:00"
    assert fat["value_quantity"] == {"value": 18.0, "unit": "%"}


def test_a_failed_pass_keeps_the_state_and_counts_the_stage(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    metrics = Metrics()
    ok = locked_pass(cfg, metrics, client_factory=lambda _c: FakeRenpho([], []), ha=_ha(FakeHA()))
    assert not ok
    assert metrics.get("renpho_sync_failures_total", stage="renpho") == 1
    assert metrics.get("renpho_sync_runs_total", result="error") == 1
    assert not (tmp_path / "state.json").exists()


def test_backfill_flag_and_a_new_patient_start_over(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    state = State(tmp_path)
    state.record(cfg, "1234567890", "2026-12-08", ["weight"])
    assert state.since(cfg, "1234567890", "weight") == (date(2026, 11, 24), False)
    assert state.since(cfg, "1234567890", "bodyfat") == (date(2015, 1, 1), True)
    assert state.since(cfg, "other-friend", "weight") == (date(2015, 1, 1), True)
    other = _cfg(tmp_path, RENPHO_SYNC_HA_PATIENT_ID="another")
    assert state.since(other, "1234567890", "weight") == (date(2015, 1, 1), True)
    state.forget()
    assert state.since(cfg, "1234567890", "weight") == (date(2015, 1, 1), True)


def test_nothing_logs_a_measurement_value(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    cfg = _cfg(tmp_path)
    caplog.set_level("DEBUG")
    assert _run(cfg, FakeRenpho([_day("2026-12-08T07:10:00-05:00", weight=83.17)]), FakeHA())
    assert "83.17" not in caplog.text


def test_write_counts_duplicates_without_touching_them(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    fake = FakeHA()
    biomarkers, _ = catalog.ensure(_ha(fake), Metrics(), try_create=True)
    weight = next(m for m in catalog.METRICS if m.key == "weight")
    r = Reading("weight", "2026-12-08", datetime.fromisoformat("2026-12-08T07:10:00-05:00"), 80.0)
    for _ in range(2):
        fake.observations.append(
            {"id": str(uuid.uuid4()), **sync.body(cfg, weight, biomarkers["weight"], r)}
        )
    metrics = Metrics()
    counts = sync.write(cfg, _ha(fake), biomarkers, [r], {"weight": date(2026, 12, 1)}, metrics)
    assert counts == {"created": 0, "updated": 0, "unchanged": 1}
    assert metrics.get("renpho_sync_duplicate_readings", metric="weight") == 1


def test_utc_offset_follows_dst() -> None:
    assert sync.utc_offset_hours(TZ, datetime(2026, 1, 15, tzinfo=TZ)) == -5
    assert sync.utc_offset_hours(TZ, datetime(2026, 7, 15, tzinfo=TZ)) == -4


# --- image ---------------------------------------------------------------------------


def test_a_dropped_connection_is_retried_once_on_a_fresh_one() -> None:
    """Live 2026-12-20: the request after a catalog create's 500 got ECONNRESET."""
    calls = {"n": 0}

    def flaky(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ReadError("[Errno 104] Connection reset by peer", request=request)
        return httpx.Response(200, json=[])

    ha = HealthAssistant("http://x", host="h", token="t", transport=httpx.MockTransport(flaky))
    assert ha.units() == []
    assert calls["n"] == 2

    def always_reset(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadError("reset", request=request)

    ha = HealthAssistant(
        "http://x", host="h", token="t", transport=httpx.MockTransport(always_reset)
    )
    with pytest.raises(SyncError, match="ReadError"):
        ha.units()
