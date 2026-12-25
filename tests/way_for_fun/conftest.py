"""寶寶走走的測試設定。

- 不碰資料庫的測試用一個連不上的 DATABASE_URL（127.0.0.1:1 會立刻被拒絕），所以設定是完整的，
  但任何連線都會失敗。
- 要資料庫的測試用 `db_env` / `db_client` / `db_config`（底下是 tests/conftest.py 的 empty_database：
  TEST_DATABASE_URL 沒設就跳過）。**不要拿正式的資料庫來跑**：每次都會把整個 public schema 清空。
- 從不呼叫真的 Google 或 Claude：外部呼叫在各個測試裡換成假的。
- `client` 是整個服務（router）的測試用戶端，路徑自動加上 /way-for-fun，測試裡照舊寫 /api/...；
  也自動帶上家人通行碼（要測沒帶的，傳 headers={"Authorization": ...} 蓋掉）。
"""

from __future__ import annotations

import pytest

PREFIX = "/way-for-fun"
UNREACHABLE_DB = "postgresql://nobody@127.0.0.1:1/none?connect_timeout=1"
ORIGIN = "http://localhost:5173"
FAMILY_KEY = "test-family-key-0123456789abcdefghij"

ENV = {
    "WAY_FOR_FUN__DATABASE_URL": UNREACHABLE_DB,
    "WAY_FOR_FUN__GOOGLE_MAPS_API_KEY": "test-maps-key",
    "WAY_FOR_FUN__ALLOWED_ORIGINS": ORIGIN,
    "WAY_FOR_FUN__FAMILY_KEY": FAMILY_KEY,
    "WAY_FOR_FUN__START_CACHE_LOADER": "0",
}


class PrefixedClient:
    """路徑自動加上 /way-for-fun、自動帶通行碼的測試用戶端（其他行為照 Flask 的 test client）。"""

    def __init__(self, client):
        self.raw = client

    def __getattr__(self, name):
        method = getattr(self.raw, name)
        if name not in ("get", "post", "put", "patch", "delete", "options", "open"):
            return method

        def call(path, *args, headers=None, **kwargs):
            headers = {"Authorization": f"Bearer {FAMILY_KEY}", **(headers or {})}
            return method(PREFIX + path, *args, headers=headers, **kwargs)

        return call


def reset_memory():
    from apps.way_for_fun import cache, config, db

    db.database.reset_for_tests()
    cache.reset_for_tests()
    config.set_current(config.WayForFunConfig())
    try:
        from apps.way_for_fun import routes
        reset = getattr(routes, "reset_for_tests", None)
        if reset:
            reset()
    except ImportError:
        pass


@pytest.fixture
def make_service():
    """make_service(env) -> 只掛寶寶走走的整個服務。"""
    from router.dispatcher import Mount
    from router.root import build

    reset_memory()

    def make(env=None):
        return build(mounts=(Mount("way-for-fun", "apps.way_for_fun.app:create_app"),),
                     environ=ENV if env is None else env)

    yield make
    reset_memory()


@pytest.fixture
def client(make_service):
    return PrefixedClient(make_service().test_client())


@pytest.fixture
def db_env(empty_database):
    reset_memory()
    yield dict(ENV, WAY_FOR_FUN__DATABASE_URL=empty_database)
    reset_memory()


@pytest.fixture
def db_client(make_service, db_env):
    return PrefixedClient(make_service(db_env).test_client())


@pytest.fixture
def db_config(empty_database):
    """不經過 HTTP、直接用模組的測試：設定好指向測試資料庫的 config。"""
    from apps.way_for_fun import config

    reset_memory()
    config.set_current(config.WayForFunConfig(database_url=empty_database, google_maps_api_key="test-maps-key",
                                              allowed_origins=(ORIGIN,), start_cache_loader=False))
    yield config.get()
    reset_memory()


# ---------------------------------------------------------------- 假的 Google

def place_json(place_id, name, lat, lng, *, primary_type="park", types=None, status="OPERATIONAL",
               address="", formatted="", accessibility=None):
    """Places API (New) 回傳的一個地點（只放我們 field mask 要的欄位）。"""
    item = {"id": place_id, "displayName": {"text": name, "languageCode": "zh-TW"},
            "location": {"latitude": lat, "longitude": lng}, "primaryType": primary_type,
            "types": types or [primary_type, "point_of_interest", "establishment"],
            "shortFormattedAddress": address, "formattedAddress": formatted or address,
            "googleMapsUri": f"https://maps.google.com/?cid={abs(hash(place_id)) % 10**12}",
            "businessStatus": status}
    if accessibility is not None:
        item["accessibilityOptions"] = accessibility
    return item


def transit_step(vehicle_type, depart, arrive, *, agency="臺北市公車", line="307", seconds=None):
    """computeRoutes 的一個大眾運輸步驟；depart、arrive 是 datetime。"""
    return {"travelMode": "TRANSIT", "staticDuration": f"{seconds or int((arrive - depart).total_seconds())}s",
            "distanceMeters": 3000,
            "transitDetails": {
                "stopDetails": {"departureStop": {"name": "上車站"}, "arrivalStop": {"name": "下車站"},
                                "departureTime": depart.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                "arrivalTime": arrive.strftime("%Y-%m-%dT%H:%M:%SZ")},
                "headsign": "往終點", "headway": "600s", "stopCount": 5,
                "transitLine": {"agencies": [{"name": agency}], "name": line, "nameShort": line,
                                "vehicle": {"type": vehicle_type, "name": {"text": "車"}}}}}


def walk_step(seconds, meters=300):
    return {"travelMode": "WALK", "staticDuration": f"{seconds}s", "distanceMeters": meters}


class FakeGoogle:
    """換掉 google_maps.client.send：依網址回假的 Places／Routes 回應，並記下每個請求。

    Route Matrix 用直線距離 × 1.3 和各交通方式的速度算時間；起訖點序號是 0 時照 Google 的 JSON 省略不給。
    """

    SPEEDS_KMH = {"DRIVE": 40.0, "TRANSIT": 15.0, "WALK": 4.0}

    def __init__(self):
        self.calls = []
        self.nearby = []
        self.text = []
        self.suggestions = []
        self.details = {}
        self.failures = {}          # 網址片段 → (狀態碼, JSON) 或 Exception
        self.no_route = set()       # 這些 (lat, lng) 終點 Route Matrix 回 ROUTE_NOT_FOUND
        self.transit_vehicle = "BUS"
        self.transit_agency = "臺北市公車"

    def urls(self, fragment):
        return [c for c in self.calls if fragment in c["url"]]

    def send(self, method, url, *, headers, body, params, timeout):
        self.calls.append({"method": method, "url": url, "headers": dict(headers), "body": body,
                           "params": params, "timeout": timeout})
        for fragment, failure in self.failures.items():
            if fragment in url:
                if isinstance(failure, Exception):
                    raise failure
                return failure
        if url.endswith(":searchNearby"):
            return 200, {"places": self.nearby}
        if url.endswith(":searchText"):
            return 200, {"places": self.text}
        if url.endswith(":autocomplete"):
            return 200, {"suggestions": self.suggestions}
        if "/v1/places/" in url:
            place_id = url.rsplit("/", 1)[1]
            if place_id in self.details:
                return 200, self.details[place_id]
            return 404, {"error": {"code": 404, "status": "NOT_FOUND", "message": "not found"}}
        if url.endswith(":computeRouteMatrix"):
            return 200, self._matrix(body)
        if url.endswith(":computeRoutes"):
            return 200, self._routes(body)
        return 404, None

    @staticmethod
    def _point(w):
        ll = w["location"]["latLng"]
        return ll["latitude"], ll["longitude"]

    def _seconds(self, mode, a, b):
        from apps.way_for_fun import geo
        km = geo.distance_m(a[0], a[1], b[0], b[1]) / 1000 * 1.3
        extra = 600 if mode == "TRANSIT" else 0
        return int(km / self.SPEEDS_KMH[mode] * 3600) + extra, int(km * 1000)

    def _matrix(self, body):
        mode = body["travelMode"]
        out = []
        for i, o in enumerate(body["origins"]):
            for j, d in enumerate(body["destinations"]):
                a, b = self._point(o["waypoint"]), self._point(d["waypoint"])
                element = {"condition": "ROUTE_EXISTS", "status": {}}
                if i:
                    element["originIndex"] = i
                if j:
                    element["destinationIndex"] = j
                if b in self.no_route:
                    element["condition"] = "ROUTE_NOT_FOUND"
                else:
                    seconds, meters = self._seconds(mode, a, b)
                    element["duration"] = f"{seconds}s"
                    if meters:
                        element["distanceMeters"] = meters
                out.append(element)
        return out

    def _routes(self, body):
        from datetime import datetime, timedelta
        depart = datetime.fromisoformat(body["departureTime"])
        a, b = self._point({"location": body["origin"]["location"]}), self._point(
            {"location": body["destination"]["location"]})
        seconds, meters = self._seconds("TRANSIT", a, b)
        board = depart + timedelta(minutes=10)
        ride = timedelta(seconds=max(60, seconds - 900))
        steps = [walk_step(300), transit_step(self.transit_vehicle, board, board + ride, agency=self.transit_agency),
                 walk_step(300)]
        return {"routes": [{"duration": f"{seconds}s", "distanceMeters": meters,
                            "legs": [{"steps": steps}]}]}


@pytest.fixture
def fake_google(monkeypatch):
    from apps.way_for_fun.google_maps import client

    fake = FakeGoogle()
    monkeypatch.setattr(client, "send", fake.send)
    return fake
