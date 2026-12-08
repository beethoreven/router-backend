"""寶寶走走的測試設定。

- 不碰資料庫的測試用一個連不上的 DATABASE_URL（127.0.0.1:1 會立刻被拒絕），所以設定是完整的，
  但任何連線都會失敗。
- 要資料庫的測試用 `db_env` / `db_client` / `db_config`（底下是 tests/conftest.py 的 empty_database：
  TEST_DATABASE_URL 沒設就跳過）。**不要拿正式的資料庫來跑**：每次都會把整個 public schema 清空。
- 從不呼叫真的 Google 或 Claude：外部呼叫在各個測試裡換成假的。
- `client` 是整個服務（router）的測試用戶端，路徑自動加上 /way-for-fun，測試裡照舊寫 /api/...。
"""

from __future__ import annotations

import pytest

PREFIX = "/way-for-fun"
UNREACHABLE_DB = "postgresql://nobody@127.0.0.1:1/none?connect_timeout=1"
ORIGIN = "http://localhost:5173"

ENV = {
    "WAY_FOR_FUN__DATABASE_URL": UNREACHABLE_DB,
    "WAY_FOR_FUN__GOOGLE_MAPS_API_KEY": "test-maps-key",
    "WAY_FOR_FUN__ALLOWED_ORIGINS": ORIGIN,
    "WAY_FOR_FUN__START_CACHE_LOADER": "0",
}


class PrefixedClient:
    """路徑自動加上 /way-for-fun 的測試用戶端（其他行為照 Flask 的 test client）。"""

    def __init__(self, client):
        self.raw = client

    def __getattr__(self, name):
        method = getattr(self.raw, name)
        if name not in ("get", "post", "put", "patch", "delete", "options", "open"):
            return method

        def call(path, *args, **kwargs):
            return method(PREFIX + path, *args, **kwargs)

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
