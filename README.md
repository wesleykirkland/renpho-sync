# renpho-sync

[![ci](https://github.com/wesleykirkland/renpho-sync/actions/workflows/ci.yml/badge.svg)](https://github.com/wesleykirkland/renpho-sync/actions/workflows/ci.yml)
[![codecov](https://codecov.io/gh/wesleykirkland/renpho-sync/graph/badge.svg)](https://codecov.io/gh/wesleykirkland/renpho-sync)
[![Quality Gate](https://sonarcloud.io/api/project_badges/measure?project=wesleykirkland_renpho-sync&metric=alert_status)](https://sonarcloud.io/summary/new_code?id=wesleykirkland_renpho-sync)

`renpho-sync` carries a [Renpho](https://renpho.com) smart scale's daily body composition into
[Health Assistant](https://github.com/health-assistant-io/health-assistant): one reading per
metric per day, backfilled to the first weigh-in, then checked every hour. It reads through a
second Renpho "reader" account, so the scale owner's phone stays signed in.

```
scale ──Bluetooth──▶ owner's Renpho app ──▶ Renpho cloud ──friend endpoints──▶ renpho-sync ──▶ Health Assistant
                                                                  (reader account)     │
                                                                                  /state (session, last day)
```

It is not affiliated with Renpho or Health Assistant. It is one of the
[community integrations](https://github.com/health-assistant-io/health-assistant/discussions/411)
([discussion](https://github.com/health-assistant-io/health-assistant/discussions/419)). Renpho has no official API; renpho-sync
uses [renpho-api](https://pypi.org/project/renpho-api/) (pinned exactly), which talks only to
`cloud.renpho.com`.

## Why a second Renpho account

- **One session per Renpho account.** Logging in from a script signs the phone app out, and
  signing back in on the phone ends the script's session.
- **The scale is Bluetooth.** Weigh-ins reach Renpho's cloud only through the owner's signed-in
  phone app.

So renpho-sync never logs in as the owner. It logs in as a separate **reader** account that the
owner added as a friend in the Renpho app, and reads the owner's data through Renpho's friend
endpoints. (Health Connect is no alternative: the Renpho app writes only weight and body fat
there.)

## Requirements

- A Renpho account for the reader, with an email and a password (not Google or Apple sign-in:
  those have no password the API can use), added as a friend in the owner's Renpho app.
- Health Assistant, tested against **0.18.2**, with the patient the readings belong to and an API
  token (below).
- Docker, or Python 3.12+ with [uv](https://docs.astral.sh/uv/).

## Quick start

1. **Reader account.** Create it, then in the owner's Renpho app add it as a friend and accept
   the request.
2. **Health Assistant token.** As an **Admin or Manager** account that has the patient (not the
   setup account, which is a system admin: see "Missing definitions"): Settings → Security →
   API tokens, a token with `clinical:read`, `clinical:write`, `catalog:read` and
   `catalog:create`, for that patient. Note the patient's UUID.
3. Copy [`examples/compose.yml`](examples/compose.yml) next to your Health Assistant services,
   and put the credentials in an `.env` beside it.
4. `docker compose up -d renpho-sync`. Until the required settings are present, renpho-sync
   idles and logs what is missing instead of exiting.

## Configuration

Everything comes from the environment.

| Variable | Default | |
|---|---|---|
| `HA_URL` | required | Health Assistant's URL: its public one, or its backend container's (`http://health-assistant-backend:8000`) |
| `HA_HOST` | empty | Only with a backend-container `HA_URL`: the host name in Health Assistant's `APP_URL`. The backend refuses any other Host. Sent with `X-Forwarded-Proto: https`. |
| `RENPHO_SYNC_RENPHO_EMAIL` / `_PASSWORD` | required | The reader account |
| `RENPHO_SYNC_FRIEND_ID` | empty | The owner's Renpho user id; only needed when the reader has more than one friend |
| `RENPHO_SYNC_HA_API_TOKEN` | required | An `ha_pat_…` token (Quick start, step 2) |
| `RENPHO_SYNC_HA_PATIENT_ID` | required | The Health Assistant patient's UUID |
| `TZ` | `UTC` | The owner's time zone: a reading belongs to the local day of its weigh-in |
| `RENPHO_SYNC_INTERVAL_SECONDS` | `3600` | Time between passes, at least 60 |
| `RENPHO_SYNC_BACKFILL_SINCE` | `2015-01-01` | How far back the first pass reads |
| `RENPHO_SYNC_LOOKBACK_DAYS` | `14` | How far back later passes re-read (catches late uploads) |
| `RENPHO_SYNC_STATE_DIR` | `/state` | The reader's Renpho session and the pass state. Keep it on a volume. |
| `RENPHO_SYNC_METRICS_PORT` | `9109` | `/healthz` and a Prometheus-text `/metrics` |
| `RENPHO_SYNC_RENPHO_URL` | `https://cloud.renpho.com` | For the end-to-end test's stand-in only |
| `OTEL_*` | unset | Standard OpenTelemetry variables (below) |

`renpho-sync check` validates the settings and exits (0 when ready, 2 with each problem logged).

## What it does, per pass

The friend endpoints return one value per day: the day's **last** weigh-in, with its time. Each
becomes a Health Assistant reading with method *Renpho smart scale*, at the weigh-in time, on the
local day.

| Renpho | Health Assistant biomarker | Code | Unit |
|---|---|---|---|
| weight | the catalog's body weight | LOINC 29463-7 | kg |
| bmi | the catalog's BMI | LOINC 39156-5 | kg/m2 |
| bodyfat | Body Fat Percentage (`body-fat`) | `ha-body-fat` | % |
| water | Body Water Percentage (`body-water`) | `ha-body-water` | % |
| muscle | Muscle Mass (`muscle-mass`) | `ha-muscle-mass` | kg |
| bone | Bone Mass (`bone-mass`) | `ha-bone-mass` | kg |
| visfat | Visceral Fat Rating (`visceral-fat`) | `ha-visceral-fat` | level |
| bmr | Basal Metabolic Rate (`basal-metabolic-rate`) | `ha-basal-metabolic-rate` | kcal/day |

- **Definitions.** Weight and BMI land on the LOINC rows clinic vitals use (a FHIR import of a
  clinic visit creates them), so one trend line holds both; renpho-sync only ever touches
  readings with its own method. The custom codes and slugs are the ones Health Assistant's
  Health Connect type map and default catalog use: a fresh 0.17.1 and 0.18.2 catalog already
  has `body-fat`, `bone-mass` and `basal-metabolic-rate`.
- **Missing definitions.** renpho-sync adds a missing one (body water, muscle mass, visceral
  fat are in no default catalog) with the token's own role, which must be a tenant role:
  **make the token as an Admin or Manager.** A token made by the setup account, a system
  admin, cannot: its creates are system-scoped, which a token's row-level security context
  refuses (Health Assistant 0.18.2 answers 500), so those metrics wait. 0.17.1 refused every
  hand-made catalog row for everyone (a 500, rolled back: `seed_item_provenance` row-level
  security, upstream issue #370, fixed in 0.18). renpho-sync never adds units, tries a
  missing definition at most once a day (`once --backfill` retries at once), and syncs the
  metrics that have one. A metric without one shows as `renpho_sync_metric_unmapped{metric}` = 1
  and a warning each pass; when its definition appears (made by hand, or by a token that may
  make it), the next pass backfills its whole history.
- **Changes.** A second weigh-in later the same day replaces that day's readings on the next
  pass. Nothing is ever deleted.
- **Identity.** Health Assistant's REST create ignores `external_id`, so a reading's identity is
  (code, local day, method). Days holding two renpho-sync readings of one metric are counted
  (`renpho_sync_duplicate_readings`) and left alone.
- **Not available** through the friend endpoints: subcutaneous fat, protein, body age, lean mass,
  fat-free weight, heart rate, segmental data. (Lean mass and fat-free weight follow from weight
  and body fat.)

## Commands

```bash
renpho-sync                    # the service (same as `renpho-sync serve`)
renpho-sync once [--backfill]  # a pass now; --backfill re-reads everything (idempotent)
renpho-sync check
```

In the container, prefix with `docker exec renpho-sync python -m renpho_sync`. Passes take a lock
in the state directory, so a `once` started during the service's pass waits for it.

## Running from source

```bash
mise bootstrap --only tools,task     # Python + uv from mise.toml, then .venv
HA_URL=https://health.example.com RENPHO_SYNC_STATE_DIR=.renpho-sync-state ... uv run renpho-sync once
```

It writes to the real Health Assistant, and logs in to Renpho as the reader (which ends the
reader's other sessions: stop the service first).

## Telemetry and privacy

- **OpenTelemetry**, configured by the standard variables (`OTEL_SERVICE_NAME`,
  `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_PROTOCOL`, `OTEL_TRACES_EXPORTER`,
  `OTEL_METRICS_EXPORTER`, `OTEL_SDK_DISABLED`); off when no endpoint is set. A trace per pass,
  with a span per step and a client span per Health Assistant call; every `renpho_sync_*` metric;
  log lines end `trace_id=<hex>`.
- **`/metrics`** (Prometheus text) and `/healthz` on `RENPHO_SYNC_METRICS_PORT`.
- Logs, spans and metrics carry **counts, ids and dates only**, never a measurement value.

## Limits

- One Renpho owner to one Health Assistant patient. Another person needs another renpho-sync with
  its own reader (or friend id), patient and state directory.
- Renpho changing its backend breaks renpho-api (it pins the app version whose payload key it
  knows). A `renpho` stage failure that is not a login problem is most likely that: check for a
  newer renpho-api.
- Health Assistant's API changes between versions; renpho-sync is tested against the version
  above.

## Development

[mise](https://mise.jdx.dev) pins the toolchain (Python, uv, arbitre) in `mise.toml`, and
CI runs the same tasks:

```bash
mise bootstrap --only tools,task   # tools, then .venv from uv.lock
mise run check                     # ruff, arbitre, tests at 100% branch coverage
mise run image                     # the image, built with the pinned Python and uv
mise run e2e                       # end to end, against Health Assistant and a Renpho stand-in (Docker)
```

### End-to-end test

`mise run e2e` (`scripts/e2e.sh`) builds the image and runs it against the Health Assistant
version pinned in `tests/e2e/compose.yml`, set up from scratch over its own API: the first-run
setup, its default catalog, a patient with a clinic visit's weight and BMI imported as FHIR, and a
token, made by a Manager account, scoped to that patient. Renpho's cloud cannot be tested against (one session per account,
real people's data), so `tests/e2e/fake_renpho.py` stands in for it, speaking what renpho-api
sends and reads (its encrypted login, friends list and paged friend trend), run from the image
under test. `tests/e2e/test_e2e.py` then runs `renpho-sync once` and checks: the backfill (every
metric, value, unit, time and method; the clinic reading left alone), the definitions it adds for
the three metrics no default catalog has, a pass that changes nothing, a later
weigh-in on a synced day (updated in place), a new day, `--backfill`, and that no log line holds a
measurement value.

Every secret is generated per run, and everything is removed afterwards (`E2E_KEEP=1` leaves the
stack up to look at; `RENPHO_SYNC_IMAGE=` tests an existing image).

Moving to a newer Health Assistant starts here: bump the pin in `tests/e2e/compose.yml` and run
it. CI runs it on pull requests that change the test or the image build (`e2e` workflow), and
every release runs it before publishing. To test another branch, tag or commit, run the `e2e`
workflow by hand and name it in `ref`.

Coverage is held at 100% (lines and branches); `mise run test` fails below it, and Codecov and
SonarCloud report it on every PR. The tests use synthetic data only. Keep it that way: no real
accounts, ids or measurements in fixtures, issues or logs you paste.

### Pull requests and releases

PRs are squash-merged, and the PR title becomes the commit on `main`, so **a PR title must be a
[Conventional Commit](https://www.conventionalcommits.org/)** (checked on every PR):
`feat: ...`, `fix(catalog): ...`, `docs: ...`; `feat!: ...` (or a `BREAKING CHANGE:` footer) for
a breaking change. CI runs on pull requests only: `main` takes changes through them.

A release is run by hand: **Actions → release → Run workflow** on `main`. It computes the
version from the commits since the last tag (`scripts/release.py`; `mise run release:next`
previews it):

| Since the last release | Bump |
|---|---|
| a breaking change | major (minor while the version is 0.x) |
| `feat` | minor |
| `fix`, `perf`, `revert` | patch |
| only `docs`, `test`, `ci`, `build`, `chore`, `refactor`, `style` | no release |

It runs the end-to-end test on the image it is about to publish, and only if that passes
publishes `ghcr.io/wesleykirkland/renpho-sync:X.Y.Z` (and `X.Y`, `latest`) for amd64
and arm64, tags `vX.Y.Z`, and writes the GitHub release with notes grouped from those commits.
A version can be given instead of computed (it must be later than the last tag), and a dry run
builds without publishing. With no tag yet, the first `feat` makes `0.1.0`.

## License

Copyright (C) 2026 Wesley Kirkland

This program is free software: you can redistribute it and/or modify it under the terms of the
GNU General Public License as published by the Free Software Foundation, version 3 only
(`GPL-3.0-only`). It is distributed in the hope that it will be useful, but WITHOUT ANY WARRANTY;
without even the implied warranty of MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See
[LICENSE](LICENSE) for the full text. The two Health Assistant database init files under
`tests/e2e/health-assistant/` are copied unchanged from Health Assistant (Apache-2.0), as their
headers say.
