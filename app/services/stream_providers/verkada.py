"""
Verkada (https://apidocs.verkada.com, "Streaming"). Measured 2026-12-23:
an API key gives a token (a JWT, 30 minutes) for all cameras it may stream;
the playlist address is built from it, and a cut-off token ends a playing
stream too. Every camera of a region is served from one path and named only by
``camera_id`` in the query, and the token stands in the init segment's address
as well: Core before 1.3.3 plays neither correctly. There is no session to
renew or give back. An unknown camera and a wrong organization both answer
404; a refused key and a key of another region both answer 409.
"""
import time
from typing import Optional
from urllib.parse import urlencode

import httpx

from app.services.stream_providers.base import (AUTH, INVALID, LIMIT, NOT_FOUND, UNAVAILABLE, Address,
                                                ProviderError, ProviderField, StreamProvider, jwt_exp)

TOKEN_PATH = "/v2/cameras/footage/token"
STREAM_PATH = "/v2/cameras/footage/stream/stream.m3u8"
TOKEN_LIFE_SEC = 1800  # when the token does not say
# The key is sent to one of these hosts and nowhere else.
REGIONS = (
    ("api.verkada.com", "United States"),
    ("api.oh.verkada.com", "United States East (Ohio)"),
    ("api.eu.verkada.com", "Europe"),
    ("api.au.verkada.com", "Australia"),
    ("api.verkadagov.com", "US Government"),
)
QUALITIES = (("low_res", "Low"), ("high_res", "High"))


class VerkadaProvider(StreamProvider):
    type_id = "verkada"
    label = "Verkada"
    min_core = (1, 3, 3)
    fields = (
        ProviderField("api_key", "API key", "secret",
                      help="A Verkada API key with the live streaming permission. Sent to Verkada only; never shown "
                           "again."),
        ProviderField("org_id", "Organization ID", "text", help="Verkada Command, Admin, API & Integrations."),
        ProviderField("region", "Region", "choice", default="api.verkada.com", options=REGIONS,
                      help="Where the organization's data is stored."),
        ProviderField("resolution", "Picture quality", "choice", default="low_res", options=QUALITIES,
                      help="For every camera of this account. High needs more bandwidth and decoding on the station."),
    )

    def _base(self, settings: dict) -> str:
        host = settings.get("region")
        if host not in dict(REGIONS):
            raise ProviderError(INVALID, "The Verkada region is not set; choose it again")
        return f"https://{host}"

    def _token(self, settings: dict, http: httpx.Client) -> dict:
        try:
            response = http.get(self._base(settings) + TOKEN_PATH, headers={"x-api-key": settings.get("api_key") or ""})
        except httpx.HTTPError:
            raise ProviderError(UNAVAILABLE, "Verkada did not answer") from None
        if response.status_code in (401, 403, 409):
            raise ProviderError(AUTH, "Verkada refused the API key, or the key belongs to another region")
        if response.status_code == 429:
            raise ProviderError(LIMIT, "Verkada refused the request: too many requests from this organization")
        if response.status_code != 200:
            raise ProviderError(UNAVAILABLE, f"Verkada answered HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError:
            data = None
        if not isinstance(data, dict) or not isinstance(data.get("jwt"), str) or not data["jwt"]:
            raise ProviderError(UNAVAILABLE, "Verkada sent an answer that cannot be read")
        return data

    def check(self, settings: dict, http: httpx.Client) -> str:
        if "live" not in (self._token(settings, http).get("permission") or ()):
            raise ProviderError(AUTH, "This Verkada API key may not stream live video; give it that permission")
        return "Verkada accepted the API key. The organization ID is checked only when a camera is used."

    def mint(self, settings: dict, camera_id: str, previous: Optional[Address], http: httpx.Client,
             last_info: Optional[dict] = None) -> Address:
        token = self._token(settings, http)["jwt"]
        url = self._base(settings) + STREAM_PATH + "?" + urlencode({
            "org_id": settings.get("org_id") or "", "camera_id": camera_id, "jwt": token, "start_time": 0,
            "end_time": 0, "resolution": settings.get("resolution") or "low_res", "type": "stream"})
        try:
            status = http.get(url).status_code
        except httpx.HTTPError:
            status = None
        if status == 403:
            raise ProviderError(AUTH, "Verkada does not allow this API key to stream this camera")
        if status == 404:
            raise ProviderError(NOT_FOUND, "Verkada does not know this camera ID in this organization; check the "
                                           "camera ID and the provider's organization ID")
        if status == 429:
            raise ProviderError(LIMIT, "Verkada refused the stream: too many requests from this organization")
        # Any other failure is the video service's or the camera's: the address is good, and the
        # engine's probe reports that it does not play.
        return Address(url=url, expires_at=jwt_exp(token) or time.time() + TOKEN_LIFE_SEC)
