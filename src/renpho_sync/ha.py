"""Health Assistant's REST API, as much of it as renpho-sync uses.

Authenticated with an API token (``ha_pat_...``). Its owner's patient grant and
the token's permissions gate every route: clinical:read / clinical:write for the
readings, catalog:read / catalog:create for the biomarker definitions renpho-sync
adds once. A 403 is almost always the token's permission list, not
the owner's role (health-assistant-backend logs "authz: denied").

The backend only accepts the Host in its APP_URL (TrustedHostMiddleware). Calls made
straight to the backend container (``http://health-assistant-backend:8000``, not the
public URL) pass that host as ``host``: it is sent as the Host header, with
``X-Forwarded-Proto: https`` as a reverse proxy in front of it would. Calls to the
public URL leave ``host`` empty and send neither (yourphr-sync does the same).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import httpx

log = logging.getLogger("renpho_sync")

TIMEOUT = httpx.Timeout(30.0, connect=10.0)
PAGE = 500


class SyncError(RuntimeError):
    """A step failed; the message is safe to log (no measurement values)."""


def _detail(response: httpx.Response) -> str:
    try:
        body: Any = response.json()
    except ValueError:
        return response.text[:300]
    if isinstance(body, dict) and "detail" in body:
        body = body["detail"]
    return (body if isinstance(body, str) else json.dumps(body))[:300]


def _fail(what: str, response: httpx.Response) -> SyncError:
    hint = ""
    if response.status_code == 401:
        hint = " (token revoked or expired)"
    elif response.status_code == 403:
        hint = " (the token lacks the permission, or the patient isn't granted to it)"
    return SyncError(f"{what}: HTTP {response.status_code}{hint}: {_detail(response)}")


class HealthAssistant:
    def __init__(
        self,
        base_url: str,
        *,
        host: str = "",
        token: str,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        if host:
            headers.update({"Host": host, "X-Forwarded-Proto": "https"})
        self._options: dict[str, Any] = {
            "base_url": base_url.rstrip("/") + "/api/v1",
            "timeout": TIMEOUT,
            "transport": transport,
            "headers": headers,
        }
        self.http = httpx.Client(**self._options)

    def _fresh_connections(self) -> None:
        """A new client, so no kept-alive connection from before survives. Health
        Assistant 0.17.1 resets the connection after answering a 500 (live: the
        request after a catalog create's 500 got ECONNRESET), and that only shows
        on the *next* request, as a ReadError or RemoteProtocolError."""
        self.http.close()
        self.http = httpx.Client(**self._options)

    def _request(self, method: str, path: str, what: str, **kwargs: Any) -> httpx.Response:
        try:
            r = self.http.request(method, path, **kwargs)
        except (httpx.RemoteProtocolError, httpx.ReadError) as exc:
            # A stale connection the reset above did not catch: once more on a
            # fresh one (the request never reached the app).
            log.info("%s: connection dropped (%s); retrying once", what, type(exc).__name__)
            self._fresh_connections()
            try:
                r = self.http.request(method, path, **kwargs)
            except httpx.HTTPError as again:
                raise SyncError(f"{what}: {type(again).__name__}: {again}") from again
        except httpx.HTTPError as exc:
            raise SyncError(f"{what}: {type(exc).__name__}: {exc}") from exc
        if r.status_code >= 500:
            self._fresh_connections()
        return r

    def _json(self, method: str, path: str, what: str, **kwargs: Any) -> Any:
        r = self._request(method, path, what, **kwargs)
        if r.status_code >= 400:
            raise _fail(what, r)
        try:
            return r.json()
        except ValueError as exc:
            raise SyncError(f"{what}: response is not JSON") from exc

    # --- catalog -------------------------------------------------------------------

    def units(self) -> list[dict[str, Any]]:
        return list(self._json("GET", "/biomarkers/units", "list units") or [])

    def biomarkers(self) -> list[dict[str, Any]]:
        return list(self._json("GET", "/biomarkers/", "list biomarkers") or [])

    def create_biomarker(self, body: dict[str, Any]) -> int:
        """POST a biomarker definition; the HTTP status. Health Assistant (issue #370)
        can save a hand-made catalog item and still answer 500, so a 5xx is returned
        for the caller to check against the catalog instead of raised."""
        what = f"create biomarker {body.get('slug')}"
        r = self._request("POST", "/biomarkers/", what, json=body)
        if r.status_code >= 400 and r.status_code < 500:
            raise _fail(what, r)
        return r.status_code

    # --- readings ------------------------------------------------------------------

    def observations(self, patient_id: str, code: str, start_date: str) -> list[dict[str, Any]]:
        """Every reading of the patient with this code on or after ``start_date``."""
        out: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self._json(
                "GET",
                "/observations",
                f"list readings {code}",
                params={
                    "patient_id": patient_id,
                    "code": code,
                    "start_date": start_date,
                    "limit": PAGE,
                    "offset": offset,
                },
            )
            items = [i for i in (page or {}).get("items") or [] if isinstance(i, dict)]
            out += items
            if len(items) < PAGE:
                return out
            offset += PAGE

    def create_observation(self, body: dict[str, Any]) -> None:
        self._json("POST", "/observations", f"create reading {_code(body)}", json=body)

    def update_observation(self, observation_id: str, fields: dict[str, Any]) -> None:
        self._json(
            "PUT",
            f"/observations/{observation_id}",
            f"update reading {observation_id}",
            json=fields,
        )

    def close(self) -> None:
        self.http.close()


def _code(body: dict[str, Any]) -> str:
    coding = (body.get("code") or {}).get("coding") or [{}]
    return str(coding[0].get("code") or "?")
