"""The less travelled paths: bad settings and state, odd records and responses,
Health Assistant's failures, the pass lock and the service loop."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_renpho_sync import PATIENT, TZ, FakeHA, FakeRenpho, _cfg, _day, _ha

from renpho_sync import catalog, sync
from renpho_sync.ha import HealthAssistant, SyncError
from renpho_sync.metrics import Metrics
from renpho_sync.sync import State, locked_pass, pass_lock, readings, run_forever

# ---- settings and state ----------------------------------------------------------


def test_bad_values_are_named(tmp_path: Path) -> None:
    cfg = _cfg(
        tmp_path,
        RENPHO_SYNC_HA_PATIENT_ID="not-a-uuid",
        RENPHO_SYNC_INTERVAL_SECONDS="30",
        RENPHO_SYNC_LOOKBACK_DAYS="-1",
    )
    assert cfg.problems() == [
        "RENPHO_SYNC_HA_PATIENT_ID is not a UUID",
        "RENPHO_SYNC_INTERVAL_SECONDS must be at least 60",
        "RENPHO_SYNC_LOOKBACK_DAYS must not be negative",
    ]


def test_defaults_are_renphos_cloud_and_utc(tmp_path: Path) -> None:
    cfg = sync.Config.from_env({"RENPHO_SYNC_RENPHO_URL": "http://stand-in:8080/ "})
    assert cfg.renpho_url == "http://stand-in:8080"
    cfg = sync.Config.from_env({})
    assert (cfg.renpho_url, str(cfg.tz), cfg.ha_host) == ("https://cloud.renpho.com", "UTC", "")


def test_an_unreadable_state_file_means_a_backfill(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "state.json").write_text("{not json")
    state = State(tmp_path)
    assert state.data == {"version": sync.STATE_VERSION}
    assert "state file unreadable" in caplog.text


def test_recording_no_new_day_keeps_the_last_one(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    state = State(tmp_path)
    state.record(cfg, "1", "2026-12-08", ["weight"])
    state.record(cfg, "1", None, ["bmi"])
    state.record(cfg, "1", "2026-12-01", [])
    assert state.data["last_day"] == "2026-12-08"
    assert state.data["synced_metrics"] == ["bmi", "weight"]


def test_the_renpho_client_uses_the_configured_url_and_the_state_volume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from renpho import client

    monkeypatch.setattr(client, "API_BASE_URL", client.API_BASE_URL)
    cfg = _cfg(tmp_path, RENPHO_SYNC_RENPHO_URL="http://stand-in:8080")
    renpho = sync.renpho_client(cfg)
    assert client.API_BASE_URL == "http://stand-in:8080"
    assert renpho.session_file == tmp_path / "renpho-session.json"
    assert renpho.auto_relogin is True


# ---- records and rows ------------------------------------------------------------


def test_records_without_a_time_or_with_junk_values_are_skipped() -> None:
    rs = readings([{"weight": 80.0}, _day("2026-12-07T08:00:00-05:00", bmi="n/a")], TZ)
    assert {r.key for r in rs} == {m.key for m in catalog.METRICS} - {"bmi"}


@pytest.mark.parametrize(
    ("row", "value"),
    [
        ({"value_quantity": {"value": "x"}, "raw_value": None}, None),
        ({"value_quantity": "not a dict", "raw_value": 3}, 3.0),
        ({"value_quantity": {"value": None}, "raw_value": "2.5"}, 2.5),
    ],
)
def test_a_rows_value(row: dict[str, Any], value: float | None) -> None:
    assert sync._value(row) == value


def test_a_rows_time() -> None:
    assert sync._when({}, TZ) is None
    assert sync._when({"effective_datetime": "yesterday"}, TZ) is None
    naive = sync._when({"effective_datetime": "2026-12-08T12:00:00"}, TZ)
    assert naive == datetime.fromisoformat("2026-12-08T07:00:00-05:00")


def test_a_row_without_a_time_is_not_matched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _cfg(tmp_path)
    fake = FakeHA()
    biomarkers, _ = catalog.ensure(_ha(fake), Metrics(), try_create=True)
    weight = next(m for m in catalog.METRICS if m.key == "weight")
    stray = {
        "id": "stray",
        "method": sync.METHOD,
        "subject": {"reference": f"Patient/{PATIENT}"},
        "code": catalog.coding(weight),
        "effective_datetime": "2026-12-08",
    }
    fake.observations.append(stray)
    original = sync._when
    monkeypatch.setattr(
        sync, "_when", lambda row, tz: None if row["id"] == "stray" else original(row, tz)
    )
    r = sync.Reading("weight", "2026-12-08", datetime(2026, 12, 8, 7, tzinfo=TZ), 80.0)
    counts = sync.write(
        cfg, _ha(fake), biomarkers, [r], {"weight": datetime(2026, 12, 1).date()}, Metrics()
    )
    assert counts["created"] == 1


def test_a_biomarker_found_by_slug_when_its_code_differs() -> None:
    m = next(m for m in catalog.METRICS if m.key == "bodyfat")
    row = {"slug": m.slug, "code": "something-else"}
    assert catalog._find([{"slug": "x", "code": "y"}, row], m) is row


# ---- Health Assistant's answers --------------------------------------------------


def _client(handler: Any, host: str = "health.example.org") -> HealthAssistant:
    return HealthAssistant(
        "http://backend:8000", host=host, token="t", transport=httpx.MockTransport(handler)
    )


def test_errors_carry_status_hint_and_detail() -> None:
    def answer(status: int, **kw: Any) -> HealthAssistant:
        return _client(lambda request: httpx.Response(status, **kw))

    revoked = answer(401, json={"detail": "bad"})
    with pytest.raises(SyncError, match=r"HTTP 401 \(token revoked or expired\): bad"):
        revoked.units()
    text = answer(500, text="plain text")
    with pytest.raises(SyncError, match=r"HTTP 500: plain text"):
        text.units()
    listed = answer(422, json=[{"loc": 1}])
    with pytest.raises(SyncError, match=r'HTTP 422: \[\{"loc": 1\}\]'):
        listed.units()
    html = answer(200, text="<html>")
    with pytest.raises(SyncError, match="not JSON"):
        html.units()
    conflict = answer(409, json={})
    with pytest.raises(SyncError, match="HTTP 409"):
        conflict.create_biomarker({"slug": "s"})


def test_a_connection_failure_is_a_sync_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    client = _client(refuse)
    with pytest.raises(SyncError, match="ConnectError"):
        client.biomarkers()


def test_the_host_header_is_sent_only_when_set() -> None:
    seen: list[httpx.Headers] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json=[])

    _client(record).units()
    _client(record, host="").units()
    assert (seen[0]["host"], seen[0]["x-forwarded-proto"]) == ("health.example.org", "https")
    assert seen[1]["host"] == "backend:8000"
    assert "x-forwarded-proto" not in seen[1]


def test_readings_are_listed_page_by_page() -> None:
    offsets: list[int] = []

    def pages(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        offsets.append(offset)
        n = 500 if offset == 0 else 3
        return httpx.Response(200, json={"items": [{"id": i} for i in range(n)] + ["junk"]})

    ha = _client(pages)
    assert len(ha.observations(PATIENT, "29463-7", "2026-01-01")) == 503
    assert offsets == [0, 500]
    ha.close()


# ---- the pass --------------------------------------------------------------------


def test_a_pass_with_no_weigh_ins_and_no_token_expiry(tmp_path: Path) -> None:
    cfg = _cfg(tmp_path)
    renpho = FakeRenpho([])
    renpho.token_expires_at = None  # type: ignore[assignment]
    metrics = Metrics()
    assert locked_pass(cfg, metrics, client_factory=lambda _c: renpho, ha=_ha(FakeHA()))
    assert metrics.get("renpho_sync_days") == 0
    assert metrics.get("renpho_sync_token_expiry_timestamp_seconds") == 0


def test_a_pass_makes_and_closes_its_own_client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = FakeHA()
    closed: list[bool] = []

    class Own(HealthAssistant):
        def close(self) -> None:
            closed.append(True)
            super().close()

    def make(url: str, *, host: str, token: str) -> HealthAssistant:
        assert (url, host, token) == (
            "http://health-assistant-backend:8000",
            "health.example.org",
            "ha_pat_test",
        )
        return Own(url, host=host, token=token, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(sync, "HealthAssistant", make)
    renpho = FakeRenpho([_day("2026-12-08T07:10:00-05:00")])
    assert locked_pass(_cfg(tmp_path), Metrics(), client_factory=lambda _c: renpho)
    assert closed == [True]


def test_a_second_pass_waits_for_the_first(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger="renpho_sync")
    holding = threading.Event()
    release = threading.Event()

    def hold() -> None:
        with pass_lock(tmp_path):
            holding.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    holding.wait(5)
    threading.Timer(0.2, release.set).start()
    with pass_lock(tmp_path):
        pass
    t.join()
    assert "another pass is running" in caplog.text


class _Stop(Exception):
    pass


def test_the_service_idles_while_unconfigured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        raise _Stop

    monkeypatch.setattr(sync.time, "sleep", sleep)
    metrics = Metrics()
    cfg = sync.Config.from_env({"RENPHO_SYNC_STATE_DIR": str(tmp_path)})
    with pytest.raises(_Stop):
        run_forever(cfg, metrics)
    assert slept == [3600]
    assert metrics.get("renpho_sync_configured") == 0
    assert metrics.get("renpho_sync_runs_total", result="unconfigured") == 1


def test_the_service_runs_a_pass_each_interval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    passes: list[bool] = []
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 2:
            raise _Stop

    monkeypatch.setattr(sync, "locked_pass", lambda cfg, metrics: passes.append(True))
    monkeypatch.setattr(sync.time, "sleep", sleep)
    metrics = Metrics()
    with pytest.raises(_Stop):
        run_forever(_cfg(tmp_path), metrics)
    assert passes == [True, True]
    assert all(0 < s <= 3600 for s in slept)
    assert metrics.get("renpho_sync_configured") == 1


def test_state_survives_as_json(tmp_path: Path) -> None:
    state = State(tmp_path)
    state.tried_create(time.time())
    state.save()
    assert json.loads((tmp_path / "state.json").read_text())["create_attempt_at"] > 0


def test_an_existing_reading_without_a_value_is_rewritten() -> None:
    r = sync.Reading("weight", "2026-12-08", datetime(2026, 12, 8, 7, tzinfo=TZ), 80.0)
    when = {"effective_datetime": r.at.isoformat()}
    assert not sync._same({**when, "value_quantity": {}}, r, TZ)
    assert not sync._same({"value_quantity": {"value": 80.0}}, r, TZ)
    assert sync._same({**when, "value_quantity": {"value": 80.0}}, r, TZ)
