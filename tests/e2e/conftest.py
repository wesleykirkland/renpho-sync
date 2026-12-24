"""The end-to-end stack, set up the way a person would set up their own.

scripts/e2e.sh starts tests/e2e/compose.yml and points E2E_ENV_FILE at its
generated secrets. These fixtures then, over Health Assistant's own API:

- the first-run setup (a system admin and a tenant) and the default catalog;
- the patient the readings belong to, with a clinic visit's weight and BMI
  imported as FHIR (how those definitions reach a real catalog: the default one
  has neither);
- renpho-sync's API token, made by a Manager account (a tenant role): catalog:read /
  catalog:create / clinical:read / clinical:write, for that patient only. A token
  made by the setup account (a system admin) cannot add catalog rows: its creates
  are system-scoped and Health Assistant 0.18.2 answers 500 (row-level security);

and run renpho-sync (`docker compose run --rm renpho-sync once`) as many times as a
test asks, with the friend's weigh-ins the test writes to data/days.json (read by
fake_renpho.py, the stand-in for Renpho's cloud).
"""

from __future__ import annotations

import json
import os
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from renpho_sync.ha import HealthAssistant

HERE = Path(__file__).resolve().parent
DAYS = HERE / "data" / "days.json"
HA_URL = f"http://127.0.0.1:{os.environ.get('E2E_HA_PORT', '18100')}"
HA_HOST = "health.e2e.test"
ADMIN = ("admin@example.com", "e2e-admin-password")
SYNC = ("renpho@example.com", "e2e-renpho-password")

# The clinic visit: one weight and one BMI, as a provider's FHIR export has them.
CLINIC_WEIGHT = 81.25
CLINIC_DAY = "2026-03-02T09:00:00Z"


def _env_file() -> Path:
    path = os.environ.get("E2E_ENV_FILE")
    if not path:
        pytest.skip("the end-to-end stack is not up: run `mise run e2e`")
    return Path(path)


def _secrets(env_file: Path) -> dict[str, str]:
    pairs = (line.split("=", 1) for line in env_file.read_text().splitlines() if "=" in line)
    return {k: v for k, v in pairs}


def _ok(r: httpx.Response, what: str) -> httpx.Response:
    assert r.status_code < 400, f"{what}: HTTP {r.status_code} {r.text[:500]}"
    return r


def _ha_http(token: str = "") -> httpx.Client:
    headers = {"Host": HA_HOST, "X-Forwarded-Proto": "https"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return httpx.Client(base_url=f"{HA_URL}/api/v1", headers=headers, timeout=120)


def _observation(n: int, patient: str, code: str, text: str, value: float, unit: str) -> dict:
    rid = f"00000000-0000-4000-8000-{n:012d}"
    return {
        "fullUrl": f"urn:uuid:{rid}",
        "resource": {
            "resourceType": "Observation",
            "id": rid,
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
            "code": {
                "coding": [{"system": "http://loinc.org", "code": code, "display": text}],
                "text": text,
            },
            "subject": {"reference": f"Patient/{patient}"},
            "effectiveDateTime": CLINIC_DAY,
            "valueQuantity": {
                "value": value,
                "unit": unit,
                "system": "http://unitsofmeasure.org",
                "code": unit,
            },
        },
        "request": {"method": "PUT", "url": f"Observation/{rid}"},
    }


def _set_up_health_assistant(setup_token: str) -> tuple[str, str]:
    """The first-run setup, the catalog, the patient with a clinic visit's vitals,
    and renpho-sync's token. Returns the patient id and the token."""
    with _ha_http() as anon:
        r = _ok(
            anon.post(
                "/auth/setup",
                json={
                    "email": ADMIN[0],
                    "password": ADMIN[1],
                    "full_name": "E2E Admin",
                    "tenant_name": "E2E",
                    "setup_token": setup_token,
                },
            ),
            "Health Assistant setup",
        )
    with _ha_http(r.json()["access_token"]) as admin:
        # Clinical writes are refused until a catalog is installed.
        _ok(admin.post("/admin/seed-sources/install-default"), "install the default catalog")
        patient = _ok(
            admin.post(
                "/patients",
                json={"name": {"given": ["Sam"], "family": "Sample"}, "birth_date": "1985-06-01"},
            ),
            "create the patient",
        ).json()["id"]
        bundle = {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": [
                _observation(1, patient, "29463-7", "Body weight", CLINIC_WEIGHT, "kg"),
                _observation(2, patient, "39156-5", "Body mass index", 24.6, "kg/m2"),
            ],
        }
        result = _ok(
            admin.post(
                "/import/fhir",
                files={"file": ("clinic.json", json.dumps(bundle).encode(), "application/json")},
            ),
            "import the clinic visit",
        ).json()
        assert result.get("failed_records") == 0, result
        user = _ok(
            admin.post(
                "/users",
                json={"email": SYNC[0], "password": SYNC[1], "full_name": "Renpho sync"},
            ),
            "create renpho-sync's account",
        ).json()
        # A role change needs the admin's password again.
        _ok(
            admin.post("/auth/step-up", json={"action": "role_change", "password": ADMIN[1]}),
            "step up for the role change",
        )
        _ok(admin.put(f"/users/{user['id']}", params={"role": "MANAGER"}), "make it a Manager")
    with _ha_http() as anon:
        login = _ok(
            anon.post("/auth/login", data={"username": SYNC[0], "password": SYNC[1]}),
            "sign in as renpho-sync's account",
        )
    with _ha_http(login.json()["access_token"]) as manager:
        token = _ok(
            manager.post(
                "/me/api-tokens",
                json={
                    "name": "renpho-sync",
                    "permissions": [
                        "catalog:read",
                        "catalog:create",
                        "clinical:read",
                        "clinical:write",
                    ],
                    "patient_scope": "granted",
                    "patient_ids": [patient],
                },
            ),
            "create renpho-sync's token",
        ).json()["token"]
    return str(patient), str(token)


@dataclass
class Stack:
    env_file: Path
    patient_id: str
    token: str
    logs: list[str] = field(default_factory=list)

    def weigh_ins(self, days: list[dict[str, Any]]) -> None:
        """What the friend's account holds from now on (the stand-in re-reads it)."""
        DAYS.write_text(json.dumps(days))
        DAYS.chmod(0o644)  # the stand-in runs as uid 10001

    def sync(self, *args: str) -> subprocess.CompletedProcess[str]:
        """One `renpho-sync once [args]`, with the token and patient the fixtures made."""
        result = subprocess.run(
            [
                *("docker", "compose", "-f", str(HERE / "compose.yml")),
                *("--env-file", str(self.env_file), "--profile", "sync"),
                *("run", "--rm", "--no-deps"),
                *("-e", f"RENPHO_SYNC_HA_API_TOKEN={self.token}"),
                *("-e", f"RENPHO_SYNC_HA_PATIENT_ID={self.patient_id}"),
                *("renpho-sync", "once", *args),
            ],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        self.logs.append(result.stdout + result.stderr)
        return result

    def health_assistant(self) -> HealthAssistant:
        """renpho-sync's own client, with its token, to read back what arrived."""
        return HealthAssistant(HA_URL, host=HA_HOST, token=self.token)


@pytest.fixture(scope="session")
def stack() -> Stack:
    # Nothing to tear down here: scripts/e2e.sh removes the whole stack afterwards.
    env_file = _env_file()
    patient_id, token = _set_up_health_assistant(_secrets(env_file)["HA_SETUP_TOKEN"])
    return Stack(env_file, patient_id, token)


@pytest.fixture(scope="session")
def ha(stack: Stack) -> Iterator[HealthAssistant]:
    client = stack.health_assistant()
    yield client
    client.close()
