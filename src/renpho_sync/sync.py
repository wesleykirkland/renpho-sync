"""One pass: Renpho's daily values -> Health Assistant readings.

Renpho allows one session per account, and a Bluetooth scale's weigh-ins reach
Renpho's cloud only through the owner's signed-in phone app, so renpho-sync never
logs in as the owner (that signs the phone out). It logs in as a
second "reader" account that the owner added as a friend in the Renpho app, and
reads the owner's data through Renpho's friend endpoints (renpho-api's
get_friend_measurements). Those give one value per day per metric: the day's last
weigh-in, with its time.

Each (metric, local day) is one Health Assistant reading with ``method`` set to
METHOD. A pass lists renpho-sync's own readings in the window, creates the missing
ones and updates any whose value or time changed (a later weigh-in that day).
Health Assistant's REST create ignores ``external_id``, so (code, day, method) is
the identity; clinic vitals with the same code have another method and are never
touched. Nothing is deleted.

The first pass backfills from RENPHO_SYNC_BACKFILL_SINCE; later passes re-read the
last RENPHO_SYNC_LOOKBACK_DAYS. No measurement value is ever logged.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from renpho_sync import catalog, telemetry
from renpho_sync.ha import HealthAssistant, SyncError
from renpho_sync.metrics import Metrics

log = logging.getLogger("renpho_sync")

METHOD = "Renpho smart scale"
STATE_VERSION = 1
RENPHO_URL = "https://cloud.renpho.com"
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)


@dataclass
class Config:
    renpho_email: str
    renpho_password: str
    friend_id: str
    ha_url: str
    ha_host: str
    ha_token: str
    patient_id: str
    tz: ZoneInfo
    state_dir: Path
    interval_seconds: int
    backfill_since: date
    lookback_days: int
    metrics_port: int
    renpho_url: str = RENPHO_URL

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = dict(os.environ if env is None else env)
        return cls(
            renpho_email=e.get("RENPHO_SYNC_RENPHO_EMAIL", "").strip(),
            renpho_password=e.get("RENPHO_SYNC_RENPHO_PASSWORD", ""),
            friend_id=e.get("RENPHO_SYNC_FRIEND_ID", "").strip(),
            ha_url=e.get("HA_URL", "").strip(),
            # Only when HA_URL is the backend container itself: the Host its
            # APP_URL names (see ha.HealthAssistant). Empty: HA_URL's own.
            ha_host=e.get("HA_HOST", "").strip(),
            ha_token=e.get("RENPHO_SYNC_HA_API_TOKEN", "").strip(),
            patient_id=e.get("RENPHO_SYNC_HA_PATIENT_ID", "").strip(),
            # Days are the owner's local days: set TZ to where the scale is.
            tz=ZoneInfo(e.get("TZ") or "UTC"),
            state_dir=Path(e.get("RENPHO_SYNC_STATE_DIR", "/state")),
            interval_seconds=int(e.get("RENPHO_SYNC_INTERVAL_SECONDS", "3600")),
            backfill_since=date.fromisoformat(e.get("RENPHO_SYNC_BACKFILL_SINCE", "2015-01-01")),
            lookback_days=int(e.get("RENPHO_SYNC_LOOKBACK_DAYS", "14")),
            metrics_port=int(e.get("RENPHO_SYNC_METRICS_PORT", "9109")),
            # Renpho's cloud; another URL only for a test double (tests/e2e).
            renpho_url=(e.get("RENPHO_SYNC_RENPHO_URL") or RENPHO_URL).strip().rstrip("/"),
        )

    def problems(self) -> list[str]:
        """What stops a pass from running; empty when it can."""
        missing = [
            name
            for name, value in (
                ("HA_URL", self.ha_url),
                ("RENPHO_SYNC_RENPHO_EMAIL", self.renpho_email),
                ("RENPHO_SYNC_RENPHO_PASSWORD", self.renpho_password),
                ("RENPHO_SYNC_HA_API_TOKEN", self.ha_token),
                ("RENPHO_SYNC_HA_PATIENT_ID", self.patient_id),
            )
            if not value
        ]
        out = [f"{name} is not set" for name in missing]
        if self.patient_id and not _UUID.match(self.patient_id):
            out.append("RENPHO_SYNC_HA_PATIENT_ID is not a UUID")
        if self.interval_seconds < 60:
            out.append("RENPHO_SYNC_INTERVAL_SECONDS must be at least 60")
        if self.lookback_days < 0:
            out.append("RENPHO_SYNC_LOOKBACK_DAYS must not be negative")
        return out


class State:
    """The last day synced and for whom. Losing the file only means one more
    backfill: readings are matched in Health Assistant, not here."""

    def __init__(self, directory: Path) -> None:
        self.path = directory / "state.json"
        try:
            self.data: dict[str, Any] = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.data = {}
        except (OSError, ValueError):
            log.warning("state file unreadable; the next pass backfills (idempotent)")
            self.data = {}
        if self.data.get("version") != STATE_VERSION:
            self.data = {"version": STATE_VERSION}

    def since(self, cfg: Config, friend_id: str, key: str) -> tuple[date, bool]:
        """(first day to read for one metric, whether that is a backfill). A metric
        not yet synced (its definition appeared after the first pass) is backfilled."""
        last = self.data.get("last_day")
        if (
            not last
            or self.data.get("friend_id") != friend_id
            or self.data.get("patient_id") != cfg.patient_id
            or key not in (self.data.get("synced_metrics") or [])
        ):
            return cfg.backfill_since, True
        return date.fromisoformat(last) - timedelta(days=cfg.lookback_days), False

    def record(self, cfg: Config, friend_id: str, last_day: str | None, synced: list[str]) -> None:
        if self.data.get("friend_id") != friend_id or self.data.get("patient_id") != (
            cfg.patient_id
        ):
            self.data.pop("synced_metrics", None)
        self.data.update(friend_id=friend_id, patient_id=cfg.patient_id, at=int(time.time()))
        self.data["synced_metrics"] = sorted(
            set(self.data.get("synced_metrics") or []) | set(synced)
        )
        if last_day and last_day >= str(self.data.get("last_day") or ""):
            self.data["last_day"] = last_day

    def may_create(self, now: float) -> bool:
        """At most one round of catalog creates a day (each failure is a traceback
        in Health Assistant's log while 0.17.1's catalog bug lasts)."""
        return now - float(self.data.get("create_attempt_at") or 0) >= 86400

    def tried_create(self, now: float) -> None:
        self.data["create_attempt_at"] = int(now)

    def forget(self) -> None:
        self.data = {"version": STATE_VERSION}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, sort_keys=True))
        tmp.replace(self.path)


@dataclass(frozen=True)
class Reading:
    key: str
    day: str  # local date, YYYY-MM-DD
    at: datetime  # the weigh-in, tz-aware
    value: float


# --- Renpho ------------------------------------------------------------------------


def renpho_client(cfg: Config) -> Any:
    """The reader account's client. Its session (a 90-day token) is kept in the state
    volume, so it logs in about once a quarter; logging in again when Renpho ends
    the session is safe because nobody uses this account on a phone."""
    from renpho import RenphoClient, client

    # renpho-api has no per-client base URL; RENPHO_SYNC_RENPHO_URL exists for the
    # end-to-end test's stand-in, and is Renpho's own cloud otherwise.
    client.API_BASE_URL = cfg.renpho_url
    return RenphoClient(
        cfg.renpho_email,
        cfg.renpho_password,
        session_file=cfg.state_dir / "renpho-session.json",
        auto_relogin=True,
    )


def resolve_friend(client: Any, configured: str) -> str:
    friends = client.get_friends() or []
    ids = [str(f.get("userId")) for f in friends if f.get("userId") is not None]
    if configured:
        if configured not in ids:
            raise SyncError(
                f"RENPHO_SYNC_FRIEND_ID is not among the reader account's {len(ids)} friend(s)"
            )
        return configured
    if len(ids) == 1:
        return ids[0]
    raise SyncError(
        f"the reader account has {len(ids)} friends; set RENPHO_SYNC_FRIEND_ID "
        "(add the reader as a friend in the owner's Renpho app)"
        if ids
        else "the reader account has no friends: add it as a friend in the owner's "
        "Renpho app and accept the request"
    )


def utc_offset_hours(tz: ZoneInfo, now: datetime | None = None) -> int:
    offset = (now or datetime.now(tz)).astimezone(tz).utcoffset() or timedelta(0)
    return int(offset.total_seconds() // 3600)


def readings(days: list[dict[str, Any]], tz: ZoneInfo) -> list[Reading]:
    """One Reading per (metric, local day) from get_friend_measurements' records.
    The day comes from the weigh-in time in ``tz``, not Renpho's whole-hour
    grouping, so it stays put across DST."""
    out: dict[tuple[str, str], Reading] = {}
    for record in days:
        at = _weigh_in(record, tz)
        if at is None:
            continue
        day = at.date().isoformat()
        for m in catalog.METRICS:
            number = _number(record.get(m.key))
            if number is None:
                continue
            current = out.get((m.key, day))
            if current is None or at >= current.at:
                out[(m.key, day)] = Reading(m.key, day, at, number)
    return sorted(out.values(), key=lambda r: (r.day, r.key))


def _weigh_in(record: dict[str, Any], tz: ZoneInfo) -> datetime | None:
    """A record's weigh-in time (Renpho sends seconds, older records milliseconds)."""
    ts = record.get("timeStamp")
    if ts is None:
        return None
    ts = float(ts)
    return datetime.fromtimestamp(ts / 1000 if ts > 1e12 else ts, tz)


def _number(value: Any) -> float | None:
    """A metric's value, or None for a missing, zero (not measured) or unreadable one."""
    if value in (None, "", 0, "0"):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def fetch(client: Any, friend_id: str, since: date, backfill: bool, tz: ZoneInfo) -> list[Reading]:
    start = datetime.combine(since, datetime.min.time(), tz)
    days = client.get_friend_measurements(
        friend_id,
        since=int(start.timestamp()),
        max_pages=100 if backfill else 5,
        time_zone=utc_offset_hours(tz),
    )
    return readings(list(days or []), tz)


# --- Health Assistant ---------------------------------------------------------------


def _value(row: dict[str, Any]) -> float | None:
    vq = row.get("value_quantity") if isinstance(row.get("value_quantity"), dict) else {}
    for v in (vq.get("value"), row.get("raw_value")):
        try:
            if v is not None:
                return float(v)
        except (TypeError, ValueError):
            continue
    return None


def _when(row: dict[str, Any], tz: ZoneInfo) -> datetime | None:
    raw = row.get("effective_datetime")
    if not raw:
        return None
    try:
        at = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if at.tzinfo is None:
        at = at.replace(tzinfo=ZoneInfo("UTC"))
    return at.astimezone(tz)


def body(cfg: Config, m: catalog.Metric, biomarker: dict[str, Any], r: Reading) -> dict[str, Any]:
    return {
        "patient_id": cfg.patient_id,
        "subject": {"reference": f"Patient/{cfg.patient_id}"},
        "biomarker_id": str(biomarker["id"]),
        "code": catalog.coding(m),
        "status": "final",
        "category": [
            {
                "coding": [
                    {
                        "system": "http://terminology.hl7.org/CodeSystem/observation-category",
                        "code": "vital-signs",
                    }
                ]
            }
        ],
        "value_quantity": {"value": r.value, "unit": m.unit},
        "effective_datetime": r.at.isoformat(),
        "method": METHOD,
    }


def write(
    cfg: Config,
    ha: HealthAssistant,
    biomarkers: dict[str, dict[str, Any]],
    wanted: list[Reading],
    since: dict[str, date],
    metrics: Metrics,
) -> dict[str, int]:
    """Create or update renpho-sync's readings to match ``wanted``, for each metric
    in ``since`` (those with a definition) from its own first day: what is listed
    from Health Assistant and what is written cover the same days."""
    counts = {"created": 0, "updated": 0, "unchanged": 0}
    by_key: dict[str, list[Reading]] = {}
    for r in wanted:
        if r.key in since and r.day >= since[r.key].isoformat():
            by_key.setdefault(r.key, []).append(r)
    for m in catalog.METRICS:
        if m.key not in since:
            continue
        mine = _mine_by_day(cfg, ha, m, since[m.key], metrics)
        for r in by_key.get(m.key, []):
            action = _apply(cfg, ha, m, biomarkers[m.key], r, mine.get(r.day))
            counts[action] += 1
            if action != "unchanged":
                metrics.inc("renpho_sync_readings_written_total", metric=m.key, action=action)
    return counts


def _mine_by_day(
    cfg: Config, ha: HealthAssistant, m: catalog.Metric, since: date, metrics: Metrics
) -> dict[str, list[dict[str, Any]]]:
    """renpho-sync's own readings of one metric since ``since``, by local day; counts
    (and leaves alone) days that hold more than one."""
    mine: dict[str, list[dict[str, Any]]] = {}
    for row in ha.observations(cfg.patient_id, m.code, since.isoformat()):
        if row.get("method") != METHOD:
            continue
        at = _when(row, cfg.tz)
        if at is not None:
            mine.setdefault(at.date().isoformat(), []).append(row)
    dupes = sum(1 for rows in mine.values() if len(rows) > 1)
    metrics.set("renpho_sync_duplicate_readings", dupes, metric=m.key)
    if dupes:
        log.warning("%s: %d day(s) hold more than one renpho-sync reading", m.key, dupes)
    return mine


def _same(row: dict[str, Any], r: Reading, tz: ZoneInfo) -> bool:
    value, at = _value(row), _when(row, tz)
    if value is None or at is None:
        return False
    return abs(value - r.value) < 1e-6 and abs((at - r.at).total_seconds()) < 1


def _apply(
    cfg: Config,
    ha: HealthAssistant,
    m: catalog.Metric,
    biomarker: dict[str, Any],
    r: Reading,
    existing: list[dict[str, Any]] | None,
) -> str:
    """Create, update or leave one day's reading; returns which."""
    if not existing:
        ha.create_observation(body(cfg, m, biomarker, r))
        return "created"
    row = existing[0]
    if _same(row, r, cfg.tz):
        return "unchanged"
    ha.update_observation(
        str(row["id"]),
        {
            "value_quantity": {"value": r.value, "unit": m.unit},
            "effective_datetime": r.at.isoformat(),
        },
    )
    return "updated"


# --- the pass ----------------------------------------------------------------------


@contextmanager
def pass_lock(directory: Path) -> Iterator[None]:
    """One pass at a time across processes (the service and `once` share /state):
    two overlapping passes would both create the same new day's readings."""
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "pass.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("another pass is running; waiting for it to finish")
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def locked_pass(
    cfg: Config,
    metrics: Metrics,
    *,
    backfill: bool = False,
    client_factory: Callable[[Config], Any] = renpho_client,
    ha: HealthAssistant | None = None,
) -> bool:
    with pass_lock(cfg.state_dir):
        state = State(cfg.state_dir)
        if backfill:
            state.forget()
        return one_pass(cfg, metrics, state, client_factory=client_factory, ha=ha)


def one_pass(
    cfg: Config,
    metrics: Metrics,
    state: State,
    *,
    client_factory: Callable[[Config], Any] = renpho_client,
    ha: HealthAssistant | None = None,
) -> bool:
    started = time.time()
    stage = "renpho"
    own_ha = ha is None
    client_ha = ha or HealthAssistant(cfg.ha_url, host=cfg.ha_host, token=cfg.ha_token)
    with telemetry.span("renpho-sync pass") as root:
        try:
            client = client_factory(cfg)
            friend_id = resolve_friend(client, cfg.friend_id)
            stage = "catalog"
            with telemetry.span("catalog") as s:
                now = time.time()
                try_create = state.may_create(now)
                biomarkers, missing = catalog.ensure(client_ha, metrics, try_create=try_create)
                if try_create and missing:
                    state.tried_create(now)
                    state.save()
                s.set_attribute("renpho_sync.unmapped", len(missing))
            if missing:
                log.warning(
                    "catalog: no definition for %s; not synced until one exists (Health "
                    "Assistant refuses a token's hand-made catalog rows, see the README)",
                    ", ".join(missing),
                )
            per_metric = {
                m.key: state.since(cfg, friend_id, m.key)
                for m in catalog.METRICS
                if m.key in biomarkers
            }
            since_by = {k: d for k, (d, _) in per_metric.items()}
            since = min(since_by.values(), default=cfg.backfill_since)
            backfill = any(b for _, b in per_metric.values())
            stage = "renpho"
            with telemetry.span("renpho fetch") as s:
                wanted = fetch(client, friend_id, since, backfill, cfg.tz) if since_by else []
                s.set_attribute("renpho_sync.readings", len(wanted))
                s.set_attribute("renpho_sync.backfill", backfill)
                expires = getattr(client, "token_expires_at", None)
                if expires:
                    metrics.set("renpho_sync_token_expiry_timestamp_seconds", float(expires))
            days = sorted({r.day for r in wanted})
            metrics.set("renpho_sync_days", len(days))
            if wanted:
                metrics.set(
                    "renpho_sync_last_weigh_in_timestamp_seconds",
                    max(r.at for r in wanted).timestamp(),
                )
            stage = "write"
            with telemetry.span("write") as s:
                counts = write(cfg, client_ha, biomarkers, wanted, since_by, metrics)
                for k, v in counts.items():
                    s.set_attribute(f"renpho_sync.{k}", v)
            state.record(cfg, friend_id, days[-1] if days else None, list(since_by))
            state.save()
        except Exception as exc:
            metrics.inc("renpho_sync_failures_total", stage=stage)
            metrics.inc("renpho_sync_runs_total", result="error")
            metrics.set("renpho_sync_last_run_timestamp_seconds", time.time())
            metrics.set("renpho_sync_last_run_duration_seconds", time.time() - started)
            telemetry.fail(root, f"{stage} failed")
            # renpho-api's errors carry endpoint, code and message; SyncError's are
            # written to be safe. Neither holds a measurement value. One line on
            # purpose: a traceback per failed hourly pass adds nothing in Loki.
            log.error("pass failed at %s: %s: %s", stage, type(exc).__name__, exc)  # NOSONAR
            return False
        finally:
            if own_ha:
                client_ha.close()
    now = time.time()
    metrics.inc("renpho_sync_runs_total", result="ok")
    metrics.set("renpho_sync_last_run_timestamp_seconds", now)
    metrics.set("renpho_sync_last_success_timestamp_seconds", now)
    metrics.set("renpho_sync_last_run_duration_seconds", now - started)
    log.info(
        "pass ok: %d day(s) since %s%s; %d created, %d updated, %d unchanged; "
        "%d of %d metrics synced",
        len(days),
        since.isoformat(),
        " (backfill)" if backfill else "",
        counts["created"],
        counts["updated"],
        counts["unchanged"],
        len(since_by),
        len(catalog.METRICS),
    )
    return True


def run_forever(cfg: Config, metrics: Metrics) -> None:
    problems = cfg.problems()
    metrics.set("renpho_sync_configured", 0 if problems else 1)
    while problems:
        # Idle instead of exiting: a crash loop would hide the reason, and the stack
        # deploys before the accounts exist.
        log.warning("not configured, idling: %s", "; ".join(problems))
        metrics.inc("renpho_sync_runs_total", result="unconfigured")
        time.sleep(max(60, cfg.interval_seconds))
    while True:
        started = time.time()
        locked_pass(cfg, metrics)
        time.sleep(max(0.0, cfg.interval_seconds - (time.time() - started)))
