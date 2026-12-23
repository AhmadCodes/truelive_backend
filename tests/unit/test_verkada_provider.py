"""
Verkada as a provider type: its answers mapped to operator text, the address
it builds, and the per-camera Core rule it needs (Core 1.3.3). Verkada is
played by an httpx.MockTransport; nothing here leaves the machine.
"""
import base64
import json
import logging
import time
from urllib.parse import parse_qsl, urlsplit

import httpx
import pytest

from app.models.pc_tracking import PcHealth
from app.services.stream_providers import engine, registry
from app.services.stream_providers.base import AUTH, INVALID, LIMIT, NOT_FOUND, UNAVAILABLE, Address, ProviderError
from app.services.stream_providers.verkada import REGIONS, VerkadaProvider
from tests.deploy_testkit import camera_url
from tests.stream_provider_testkit import Rig, cell_urls, new_key, ref, register_fixed

ORG = "fixture-org"


def _jwt(exp=None):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")
    return ".".join([part({"alg": "none"}), part({"sub": "x"} if exp is None else {"exp": exp}), "sig"])


class FakeVerkada:
    """Answers the token and the playlist request; ``token`` and ``playlist`` are a status or an exception."""

    def __init__(self, jwt=None):
        self.jwt = jwt or _jwt(int(time.time()) + 1800)
        self.permission = ["live", "history"]
        self.token = self.playlist = 200
        self.token_body = None
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        is_token = request.url.path == "/v2/cameras/footage/token"
        assert is_token or request.url.path == "/v2/cameras/footage/stream/stream.m3u8"
        what = self.token if is_token else self.playlist
        if isinstance(what, Exception):
            raise what
        if what != 200:
            return httpx.Response(what, json={"message": f"no {request.url}"})
        if not is_token:
            return httpx.Response(200, text="#EXTM3U\n")
        return httpx.Response(200, text=self.token_body) if self.token_body is not None else httpx.Response(
            200, json={"jwt": self.jwt, "permission": self.permission})

    def http(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture
def key():
    return new_key()


def _settings(key, **more):
    return {"api_key": key, "org_id": ORG, "region": "api.oh.verkada.com", "resolution": "low_res", **more}


def _error(call, *args):
    with pytest.raises(ProviderError) as caught:
        call(*args)
    assert caught.value.__cause__ is None  # an httpx error names the request URL
    return caught.value


@pytest.mark.parametrize("region", [host for host, _label in REGIONS])
@pytest.mark.parametrize("quality", ["low_res", "high_res"])
def test_address(key, region, quality):
    exp = int(time.time()) + 1800
    fake = FakeVerkada(_jwt(exp))
    with fake.http() as http:
        address = VerkadaProvider().mint(_settings(key, region=region, resolution=quality), "cam/1 &x", None, http)
    url = urlsplit(address.url)
    assert (url.scheme, url.netloc, url.path) == ("https", region, "/v2/cameras/footage/stream/stream.m3u8")
    assert parse_qsl(url.query) == [("org_id", ORG), ("camera_id", "cam/1 &x"), ("jwt", fake.jwt), ("start_time", "0"),
                                    ("end_time", "0"), ("resolution", quality), ("type", "stream")]
    assert address.expires_at == exp and address.handle == {} and address.info == {}
    token, playlist = fake.requests
    assert token.headers["x-api-key"] == key and token.url.host == playlist.url.host == region
    assert "x-api-key" not in playlist.headers and key not in address.url


def test_token_without_an_expiry_counts_as_thirty_minutes(key):
    with FakeVerkada(_jwt()).http() as http:
        address = VerkadaProvider().mint(_settings(key), "cam", None, http)
    assert abs(address.expires_at - time.time() - 1800) < 5


@pytest.mark.parametrize("answer,code,text", [
    (401, AUTH, "another region"), (403, AUTH, "another region"), (409, AUTH, "another region"),
    (429, LIMIT, "too many requests"), (500, UNAVAILABLE, "HTTP 500"),
    (httpx.ConnectTimeout("t"), UNAVAILABLE, "did not answer"),
])
def test_token_refused(key, answer, code, text, caplog):
    fake = FakeVerkada()
    fake.token = answer
    with caplog.at_level(logging.DEBUG), fake.http() as http:
        for call in (lambda: VerkadaProvider().mint(_settings(key), "cam", None, http),
                     lambda: VerkadaProvider().check(_settings(key), http)):
            error = _error(call)
            assert error.code == code and text in error.message
            assert not any(secret in error.message + caplog.text for secret in (key, fake.jwt, ORG))


@pytest.mark.parametrize("body", ["<html>", "[]", "{}", '{"jwt": 5}', '{"jwt": ""}'])
def test_unreadable_token_answer(key, body):
    fake = FakeVerkada()
    fake.token_body = body
    with fake.http() as http:
        assert _error(VerkadaProvider().check, _settings(key), http).code == UNAVAILABLE


@pytest.mark.parametrize("status,code,text", [(403, AUTH, "this camera"), (404, NOT_FOUND, "organization ID"),
                                              (429, LIMIT, "too many requests")])
def test_camera_refused(key, status, code, text):
    fake = FakeVerkada()
    fake.playlist = status
    with fake.http() as http:
        error = _error(VerkadaProvider().mint, _settings(key), "cam", None, http)
    assert error.code == code and text in error.message
    assert not any(secret in error.message for secret in (key, fake.jwt, ORG))


@pytest.mark.parametrize("answer", [500, 503, 400, httpx.ReadTimeout("t")])
def test_video_service_down_still_gives_the_address(key, answer):
    fake = FakeVerkada()
    fake.playlist = answer
    with fake.http() as http:
        address = VerkadaProvider().mint(_settings(key), "cam", None, http)
        assert fake.jwt in address.url and not VerkadaProvider().probe(address, http)


def test_check_opens_no_stream(key):
    fake = FakeVerkada()
    with fake.http() as http:
        assert "organization ID is checked only when a camera is used" in VerkadaProvider().check(_settings(key), http)
        assert [r.url.path for r in fake.requests] == ["/v2/cameras/footage/token"]
        fake.permission = ["history"]
        error = _error(VerkadaProvider().check, _settings(key), http)
    assert error.code == AUTH and "live" in error.message


def test_the_key_goes_to_no_other_host(key):
    fake = FakeVerkada()
    with fake.http() as http:
        assert _error(VerkadaProvider().check, _settings(key, region="evil.example"), http).code == INVALID
    assert fake.requests == []


# --------------------------------------------------------------------------- #
# The engine with a type that needs a newer Core
# --------------------------------------------------------------------------- #


class Verkada(VerkadaProvider):
    """The real type's Core rule with addresses made here (30 minutes, one path)."""

    def __init__(self):
        self.mints, self.probes, self.playing = [], [], True

    def mint(self, settings, camera_id, previous, http, last_info=None):
        self.mints.append(camera_id)
        return Address(url=f"https://v.example/s.m3u8?camera_id={camera_id}&jwt={len(self.mints)}",
                       expires_at=engine.now() + 1800)

    def probe(self, address, http):
        self.probes.append(address.url)
        return self.playing


@pytest.fixture
def rig(monkeypatch):
    r = Rig(monkeypatch)
    r.verkada = Verkada()
    monkeypatch.setitem(registry.PROVIDER_TYPES, "verkada", r.verkada)
    r.vid = r.add_provider("Cloud", type_id="verkada", settings={}, secrets_={})
    yield r
    r.close()
    registry.PROVIDER_TYPES.pop("fixed", None)


def _status(rig, pc_id="PC_A"):
    with rig.db() as db:
        return engine.status_for_pc(db, pc_id)


@pytest.mark.parametrize("health", [{"core_installed_version": "1.3.2+4be6dce"}, {}])
def test_old_or_unknown_core_gets_no_address(rig, health):
    """Also with the admin's "plays HLS" checkbox ticked."""
    rig.add_pc("PC_A", hls_capable=True, **health)
    rig.set_layout("PC_A", [ref(rig.vid, 1)])
    result = rig.deploy("PC_A")["results"][0]
    assert result["status"] == "deployed" and "TrueLive Live 1.3.3" in result["message"]
    assert cell_urls(rig.station.last("PC_A"))["src-0"] == engine.PLACEHOLDER + "core-too-old"
    assert cell_urls(rig.station.last("PC_A"))["src-rtsp"] == camera_url()
    rig.clock.advance(61)
    assert rig.tick()["in_use"] == 0
    assert rig.refresh("PC_A", "connect")["status"] == rig.refresh("PC_A", "failure")["status"] == "current"
    assert "TrueLive Live 1.3.3" in _status(rig)["unresolved"][0]["message"]
    assert rig.verkada.mints == [] and rig.verkada.probes == []


def test_lumana_on_the_same_wall_is_served(rig):
    lumana = rig.add_provider()
    rig.add_pc("PC_A", hls_capable=True)
    rig.set_layout("PC_A", [ref(lumana, 1), ref(rig.vid, 1)])
    unresolved = rig.deploy("PC_A")["results"][0]["provider_streams"]["unresolved"]
    assert [(u["camera_id"], u["code"]) for u in unresolved] == [("CAM_1", "core-too-old")]
    assert "?token=" in cell_urls(rig.station.last("PC_A"))["src-0"]
    rig.clock.advance(61)
    assert rig.tick()["in_use"] == 1 and rig.verkada.mints == []


def test_one_deploy_to_an_old_and_a_new_station(rig):
    rig.add_pc("PC_A", core_installed_version="1.3.2")
    rig.add_pc("PC_B", core_installed_version="1.3.3+abc")
    for pc_id in ("PC_A", "PC_B"):
        rig.set_layout(pc_id, [ref(rig.vid, 1)])
    old, new = sorted(rig.deploy("PC_A", "PC_B")["results"], key=lambda r: r["pc_id"])
    assert old["provider_streams"]["unresolved"] and new["provider_streams"]["unresolved"] == []
    assert cell_urls(rig.station.last("PC_A"))["src-0"].endswith("code=core-too-old")
    assert "jwt=" in cell_urls(rig.station.last("PC_B"))["src-0"] and rig.verkada.mints == ["cam1"]
    # Core was updated and the Client reported it: the next tick serves the station.
    with rig.db() as db:
        db.query(PcHealth).filter(PcHealth.pc_id == "PC_A").one().core_installed_version = "1.3.3"
        db.commit()
    rig.clock.advance(61)
    assert rig.tick()["delivered"] == 1
    assert cell_urls(rig.station.last("PC_A"))["src-0"] == cell_urls(rig.station.last("PC_B"))["src-0"]
    # And rolled back again: the address is taken away.
    with rig.db() as db:
        db.query(PcHealth).filter(PcHealth.pc_id == "PC_A").one().core_installed_version = "1.3.2"
        db.commit()
    rig.clock.advance(61)
    rig.tick()
    assert cell_urls(rig.station.last("PC_A"))["src-0"].endswith("code=core-too-old")


def test_version_rule_that_cannot_be_read_never_gives_an_address(rig, monkeypatch):
    rig.add_pc("PC_A", core_installed_version="1.3.2")
    rig.set_layout("PC_A", [ref(rig.vid, 1)])

    def broken(*_args):
        raise RuntimeError("db")
    monkeypatch.setattr(engine, "core_blocks", broken)
    result = rig.deploy("PC_A")["results"][0]
    assert result["status"] == "deployed" and result["provider_streams"]["unresolved"][0]["code"] == "pending"
    assert cell_urls(rig.station.last("PC_A"))["src-0"].endswith("code=pending") and rig.verkada.mints == []


def test_renewed_every_fifteen_minutes(rig):
    rig.add_pc("PC_A", core_installed_version="1.3.3")
    rig.set_layout("PC_A", [ref(rig.vid, 1), ref(rig.vid, 2)])
    rig.deploy("PC_A")
    deliveries = 0
    for _ in range(4 * 60):  # two hours of ticks
        rig.clock.advance(30)
        deliveries += rig.tick()["delivered"]
    assert deliveries == 7 or deliveries == 8
    assert len(rig.verkada.mints) == 2 + 2 * deliveries


def test_address_that_does_not_play_shows_its_reason(rig):
    """A 30-minute address is not "expiring" all its life."""
    rig.add_pc("PC_A", core_installed_version="1.3.3")
    target = ref(rig.vid, 1)
    rig.set_layout("PC_A", [target])
    rig.deploy("PC_A")
    rig.verkada.playing = False
    for _ in range(6):
        rig.clock.advance(30)
        rig.tick()
    status = engine.status_for_cameras([target])[target]
    assert (status["state"], status["message"]) == ("error", engine.MSG_NOT_PLAYING)
    rig.clock.t = rig.addr(target)["expires_at"] - 400
    assert engine.status_for_cameras([target])[target]["state"] == "expiring"


def test_short_outage_at_the_renewal_reaches_no_station(rig, monkeypatch):
    """Verkada is away from minute 15 to 23 of a 30-minute address: it is asked again in time, and the
    station gets the new address, never the placeholder that would rebuild its view."""
    rig.add_pc("PC_A", core_installed_version="1.3.3")
    rig.set_layout("PC_A", [ref(rig.vid, 1)])
    rig.deploy("PC_A")
    start, good, sent = rig.clock.t, rig.verkada.mint, []

    def mint(*args, **kwargs):
        if 15 * 60 <= rig.clock.t - start < 23 * 60:
            raise ProviderError(UNAVAILABLE, "Verkada did not answer")
        return good(*args, **kwargs)
    monkeypatch.setattr(rig.verkada, "mint", mint)
    first = cell_urls(rig.station.last("PC_A"))["src-0"]
    while rig.clock.t - start < 32 * 60:
        rig.clock.advance(30)
        rig.tick()
        sent.append(cell_urls(rig.station.last("PC_A"))["src-0"])
    assert all(url.startswith("https://v.example/") for url in sent)
    changed = next(i for i, url in enumerate(sent, 1) if url != first) * 30
    assert 23 * 60 <= changed <= 26 * 60


def test_address_goes_out_although_the_camera_does_not_play(rig):
    rig.verkada.playing = False
    rig.add_pc("PC_A", core_installed_version="1.3.3")
    rig.set_layout("PC_A", [ref(rig.vid, 1)])
    rig.deploy("PC_A")
    assert "jwt=1" in cell_urls(rig.station.last("PC_A"))["src-0"]


def test_failing_camera_does_not_renew_the_others(rig, monkeypatch):
    fixed = register_fixed()
    provider_id = rig.add_provider("Fixed one", type_id="fixed", settings={"host": "https://f.example"}, secrets_={})
    rig.add_pc("PC_A")
    rig.set_layout("PC_A", [ref(provider_id, 1), ref(provider_id, 2)])
    rig.deploy("PC_A")
    good = type(fixed).mint

    def mint(settings, camera_id, *args):
        if camera_id == "cam2":
            raise ProviderError(UNAVAILABLE, "no")
        return good(fixed, settings, camera_id, *args)
    monkeypatch.setattr(fixed, "mint", mint)
    fixed.mints.clear()
    for _ in range(19):  # 570 s: one renewal is due at 300 s, the address lives 600 s
        rig.clock.advance(30)
        rig.tick()
    assert fixed.mints == ["cam1"]
    assert rig.addr(ref(provider_id, 2))["failures"] >= 3


def test_fingerprints_are_those_of_backend_1_2_2():
    """Computed with that version: an update of the server re-delivers no wall."""
    pid = "0b0e8a52-6f0f-4d4e-9d0a-5f2a1c3e7b11"
    a, b = f"provider://{pid}/a", f"provider://{pid}/b"
    resolved = {a: engine.Resolved("https://h/a.m3u8?token=1", engine.OK, ""),
                b: engine.Resolved(None, engine.CODE_KEY, "x")}
    old = engine.Resolved(None, engine.CODE_OLD_CORE, "any text")
    assert engine.fingerprint([a, b], resolved) == "d0d3d58ec8380e9c90d12013d559e7a3ded63be3dd7a748bc56257bd82e43a21"
    assert engine.fingerprint([a, b], {a: old, b: old}) == \
        "c4d11c567f011f35537ab92f9b786eb4edf1ca3409d06627e821198f26dd58e0"
    assert engine.fingerprint([a, b], {}) == "b6d4c5ba358bbe4d62c20c8e8cdb3ba70f49ba4f9990e147e69e88f3fb469da5"
