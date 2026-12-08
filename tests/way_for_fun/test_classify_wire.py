"""用真的 anthropic SDK，對一個假的本機 HTTP 伺服器跑一次分類：確認送出去的請求長什麼樣子。

test_classify.py 用假的 client，只證明我們的程式怎麼呼叫 SDK；這裡證明 SDK 真的照那樣送出：
網址、金鑰、batch 的內容，以及收結果時 SDK 怎麼讀 JSONL。

★ 金鑰和網址一律用設定裡的值，不吃 shell 的 ANTHROPIC_BASE_URL、ANTHROPIC_API_KEY：開發工具常常會
  設它們，吃到的話，分類的請求會被送到別的地方、記到別人的帳上。

anthropic 只裝在開發環境（requirements-dev.txt）；沒裝就跳過。要測試資料庫（TEST_DATABASE_URL）。
"""

from __future__ import annotations

import dataclasses
import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

pytest.importorskip("anthropic")

from apps.way_for_fun import classification as cl  # noqa: E402
from apps.way_for_fun import config  # noqa: E402
from apps.way_for_fun.importers import classify  # noqa: E402

from .test_classify import _places, _sql  # noqa: E402


class FakeAnthropic:
    """只會 Message Batches 的四個端點：建立、列出、查狀態、下載結果。"""

    def __init__(self):
        self.requests = []      # (method, path, headers, body)
        self.batch_requests = []
        self.created_at = "2026-12-08T00:00:00Z"
        # 建立 batch 時收下了請求，卻沒有正常回應："drop" 是連線直接斷掉，500 是回伺服器錯誤。
        self.create_failure = None
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()

    def batch(self, status):
        return {"id": "msgbatch_wire", "type": "message_batch", "processing_status": status,
                "request_counts": {"processing": 0, "succeeded": len(self.batch_requests), "errored": 0,
                                   "canceled": 0, "expired": 0},
                "created_at": self.created_at, "expires_at": "2026-12-31T00:00:00Z",
                "ended_at": "2026-12-08T00:10:00Z" if status == "ended" else None,
                "cancel_initiated_at": None, "archived_at": None,
                "results_url": f"{self.url}/v1/messages/batches/msgbatch_wire/results" if status == "ended" else None}

    def result_line(self, request):
        name = request["params"]["messages"][0]["content"].splitlines()[0].removeprefix("名稱：")
        output = {
            "category": {"value": "park", "quote": name},
            "family_place": {"value": "yes", "quote": name},
            "setting": {"value": "outdoor", "quote": name},
            "facilities": [],
            "ages": {"kind": "none", "min_number": "", "min_unit": "", "max_number": "", "max_unit": "",
                     "max_exclusive": False, "quote": ""},
            "confidence": "high",
        }
        message = {"id": "msg_wire", "type": "message", "role": "assistant", "model": cl.MODEL,
                   "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                               {"type": "text", "text": json.dumps(output, ensure_ascii=False)}],
                   "stop_reason": "end_turn", "stop_sequence": None,
                   "usage": {"input_tokens": 1200, "output_tokens": 150, "cache_read_input_tokens": 1000,
                             "cache_creation_input_tokens": 0}}
        return json.dumps({"custom_id": request["custom_id"],
                           "result": {"type": "succeeded", "message": message}}, ensure_ascii=False)

    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):  # 測試輸出保持乾淨
                pass

            def _send(self, status, body, content_type="application/json"):
                data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")
                fake.requests.append(("POST", self.path, dict(self.headers), body))
                if self.path == "/v1/messages/batches":
                    fake.batch_requests = body["requests"]
                    fake.created_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    if fake.create_failure == "drop":
                        self.close_connection = True      # 收下了，連線卻斷掉：不回任何東西
                        return None
                    if fake.create_failure == 500:
                        return self._send(500, {"type": "error",
                                                "error": {"type": "api_error", "message": "internal"}})
                    return self._send(200, fake.batch("in_progress"))
                return self._send(404, {"type": "error", "error": {"type": "not_found_error", "message": "no"}})

            def do_GET(self):
                fake.requests.append(("GET", self.path, dict(self.headers), None))
                path = urlsplit(self.path).path
                if path == "/v1/messages/batches":
                    data = [fake.batch("in_progress")] if fake.batch_requests else []
                    return self._send(200, {"data": data, "has_more": False,
                                            "first_id": data[0]["id"] if data else None,
                                            "last_id": data[-1]["id"] if data else None})
                if self.path == "/v1/messages/batches/msgbatch_wire":
                    return self._send(200, fake.batch("ended"))
                if self.path == "/v1/messages/batches/msgbatch_wire/results":
                    lines = "\n".join(fake.result_line(r) for r in fake.batch_requests) + "\n"
                    return self._send(200, lines, "application/binary")
                return self._send(404, {"type": "error", "error": {"type": "not_found_error", "message": "no"}})

        return Handler


def test_the_real_sdk_sends_our_batch_to_the_configured_url_with_the_configured_key(db_config, monkeypatch):
    # 開發工具留在 shell 裡的設定：吃到任何一個，請求就不會照我們的設定送出。
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-from-the-shell")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-from-the-shell")
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    ids = _places(公園甲={}, 公園乙={"description": "有大草皮。"})

    with FakeAnthropic() as fake:
        cfg = dataclasses.replace(config.get(), anthropic_api_key="key-from-dotenv", anthropic_base_url=fake.url)
        client = classify.make_client(cfg, max_retries=0)
        lines = []
        assert classify.run(client=client, out=lines.append, poll_seconds=0) == 0

    methods_and_paths = [(m, p) for m, p, _, _ in fake.requests]
    assert methods_and_paths[0] == ("POST", "/v1/messages/batches")
    assert ("GET", "/v1/messages/batches/msgbatch_wire/results") in methods_and_paths
    for _, _, headers, _ in fake.requests:
        lower = {k.lower(): v for k, v in headers.items()}
        # SDK 2.x 把 API key 放在 Authorization（Bearer），不是舊的 x-api-key。
        assert lower["authorization"] == "Bearer key-from-dotenv"
        assert "x-api-key" not in lower
        assert lower.get("anthropic-version")

    body = fake.requests[0][3]
    assert sorted(r["custom_id"] for r in body["requests"]) == sorted(
        f"place-{pid}-{sha[:16]}" for pid, sha in _sql("SELECT id, content_sha256 FROM places"))
    params = body["requests"][0]["params"]
    assert set(params) == {"model", "max_tokens", "system", "output_config", "messages"}
    assert params["output_config"]["effort"] == "low"
    assert params["output_config"]["format"] == {"type": "json_schema", "schema": cl.SCHEMA}

    saved = dict(_sql("SELECT place_id, verified FROM place_classifications"))
    assert saved[ids["公園甲"]] == {"category": "park", "family_place": True, "setting": "outdoor",
                                    "confidence": "high"}
    (detail,) = _sql("SELECT detail FROM import_runs WHERE source = 'classify' AND status = 'ok'")[0]
    assert detail["tokens"] == {"input": 2400, "output": 300, "cache_read": 2000, "cache_write": 0}


@pytest.mark.parametrize("failure", ["drop", 500])
def test_the_real_sdk_sends_a_batch_only_once_and_finds_a_dropped_upload_again(db_config, monkeypatch, failure):
    """API 沒有冪等鍵：送出 batch 的請求如果被 SDK 自動重試，就可能多建一批、付兩次錢。

    client 用預設的重試次數建立（不是 0），證明是 classify 自己在送出那一下關掉重試；
    連線斷在 Anthropic 收下之後，下次執行從列表找回那一批，不重送。
    """
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    _places(公園甲={}, 公園乙={})

    with FakeAnthropic() as fake:
        cfg = dataclasses.replace(config.get(), anthropic_api_key="key-from-dotenv", anthropic_base_url=fake.url)
        client = classify.make_client(cfg)                  # 預設會重試
        fake.create_failure = failure
        with pytest.raises(Exception) as raised:
            classify.run(client=client, out=[].append, poll_seconds=0)
        assert type(raised.value).__name__ == ("APIConnectionError" if failure == "drop" else "InternalServerError")
        assert [p for m, p, _, _ in fake.requests if m == "POST"] == ["/v1/messages/batches"]   # 只送一次
        assert _sql("SELECT status, detail ->> 'upload' FROM import_runs") == [("failed", "unknown")]

        fake.create_failure = None
        lines = []
        assert classify.run(client=client, out=lines.append, poll_seconds=0) == 0

    assert [p for m, p, _, _ in fake.requests if m == "POST"] == ["/v1/messages/batches"]       # 沒有重送
    assert any("Anthropic 有收到（batch msgbatch_wire）" in line for line in lines)
    assert _sql("SELECT status, detail ->> 'batch_id', detail ->> 'upload' FROM import_runs") == [
        ("ok", "msgbatch_wire", "found")]
    assert _sql("SELECT count(*) FROM place_classifications") == [(2,)]


_CREDENTIAL_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_PROFILE", "ANTHROPIC_IDENTITY_TOKEN",
                   "ANTHROPIC_IDENTITY_TOKEN_FILE", "ANTHROPIC_FEDERATION_RULE_ID", "ANTHROPIC_ORGANIZATION_ID",
                   "ANTHROPIC_SERVICE_ACCOUNT_ID", "ANTHROPIC_SCOPE", "ANTHROPIC_WORKSPACE_ID")


def test_the_credential_named_before_sending_is_the_one_the_real_sdk_picked(db_config, monkeypatch, tmp_path):
    """.env 沒設金鑰時，SDK 自己找憑證；送出前印的要跟 SDK 實際選到的一樣（費用記在那個帳號上）。"""
    for name in _CREDENTIAL_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path))     # 沒有 `ant auth login` 的設定檔
    cfg = dataclasses.replace(config.get(), anthropic_api_key="", anthropic_base_url="http://127.0.0.1:9")

    with pytest.raises(RuntimeError, match="ant auth login"):    # 什麼都沒有：送出前就停，說要怎麼設
        classify.make_client(cfg)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "token-from-the-shell")
    assert classify.credential_source(cfg, classify.make_client(cfg)).startswith(
        "shell 的環境變數 ANTHROPIC_AUTH_TOKEN")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "key-from-the-shell")    # 兩個都有時，SDK 用 API key
    assert classify.credential_source(cfg, classify.make_client(cfg)).startswith(
        "shell 的環境變數 ANTHROPIC_API_KEY")
    with_key = dataclasses.replace(cfg, anthropic_api_key="key-from-dotenv")
    assert classify.credential_source(with_key, classify.make_client(with_key)) == (
        "router-backend/.env 的 WAY_FOR_FUN__ANTHROPIC_API_KEY")


def test_with_no_credential_anywhere_the_run_stops_before_touching_anything(monkeypatch, tmp_path):
    """什麼都沒設（沒有環境變數、沒有 `ant auth login`）時 SDK 照樣建得出 client；要在這裡就停。"""
    for name in _CREDENTIAL_ENV + ("ANTHROPIC_CONFIG_DIR",):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    cfg = dataclasses.replace(config.get(), anthropic_api_key="", anthropic_base_url="http://127.0.0.1:9")
    with pytest.raises(RuntimeError, match="ant auth login"):
        classify.make_client(cfg)
