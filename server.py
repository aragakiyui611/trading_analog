"""模拟盘网页服务。只依赖 Python 标准库。"""

from __future__ import annotations

import json
import mimetypes
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from engine import Market
from orders import OrderSystem

ROOT = Path(__file__).resolve().parent
STATIC = ROOT / "static"
HOST = "0.0.0.0"
PORT = 10001

market = Market()
orders = OrderSystem(market)
runner_state = {"speed": 4, "stop": False}
runner_lock = threading.Lock()


def market_loop() -> None:
    while True:
        with runner_lock:
            if runner_state["stop"]:
                return
            speed = runner_state["speed"]
        if speed <= 0:
            time.sleep(0.12)
            continue
        started = time.perf_counter()
        try:
            with market.lock:
                market.step()
        except Exception as exc:  # noqa: BLE001 - keep the clock alive
            print(f"行情步进失败: {exc}", flush=True)
        delay = max(0.0, 0.25 / speed - (time.perf_counter() - started))
        if delay:
            time.sleep(delay)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt: str, *args) -> None:
        return

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            self._state(parsed.query)
            return
        if parsed.path == "/api/health":
            self._send(200, {"ok": True})
            return
        self._static(parsed.path)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        try:
            payload = self._read_json()
        except ValueError as exc:
            self._send(400, {"ok": False, "error": str(exc)})
            return
        if parsed.path == "/api/order":
            try:
                lots = _optional_int(payload.get("lots"))
                amount = _optional_float(payload.get("amount"))
                price = _optional_float(payload.get("price"))
            except (TypeError, ValueError):
                self._send(400, {"ok": False, "error": "手数、金额或价格无效"})
                return
            result = orders.submit(
                str(payload.get("symbol") or ""),
                str(payload.get("side") or ""),
                lots,
                amount,
                order_type=str(payload.get("type") or payload.get("orderType") or "market"),
                price=price,
            )
            self._send(200 if result.get("ok") else 400, result)
            return
        if parsed.path == "/api/cancel":
            try:
                order_id = int(payload.get("orderId"))
            except (TypeError, ValueError):
                self._send(400, {"ok": False, "error": "挂单编号无效"})
                return
            result = market.cancel_order(order_id)
            self._send(200 if result.get("ok") else 400, result)
            return
        if parsed.path == "/api/control":
            self._control(payload)
            return
        if parsed.path == "/api/reset":
            self._send(200, market.reset_account())
            return
        self._send(404, {"ok": False, "error": "未知接口"})

    def _state(self, query: str) -> None:
        params = parse_qs(query)
        symbol = (params.get("symbol") or [""])[0]
        timeframe = (params.get("tf") or ["1m"])[0]
        with runner_lock:
            speed = runner_state["speed"]
        data = market.snapshot(symbol, timeframe)
        data["speed"] = speed
        data["paused"] = speed <= 0
        self._send(200, data)

    def _control(self, payload: dict) -> None:
        if "speed" not in payload and "liquidity" not in payload:
            self._send(400, {"ok": False, "error": "缺少速度或流动性"})
            return
        result: dict = {"ok": True}
        if "speed" in payload:
            try:
                speed = int(payload["speed"])
            except (TypeError, ValueError):
                self._send(400, {"ok": False, "error": "速度无效"})
                return
            if speed not in (0, 1, 4, 16, 60):
                self._send(400, {"ok": False, "error": "速度只能是 0、1、4、16、60"})
                return
            with runner_lock:
                runner_state["speed"] = speed
            result["speed"] = speed
        if "liquidity" in payload:
            adjusted = market.set_liquidity(payload["liquidity"])
            if not adjusted.get("ok"):
                self._send(400, adjusted)
                return
            result.update(adjusted)
        self._send(200, result)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0 or length > 100_000:
            raise ValueError("请求体无效")
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("请求体无效")
        return data

    def _static(self, path: str) -> None:
        if path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        file = (STATIC / rel).resolve()
        if not str(file).startswith(str(STATIC.resolve())) or not file.is_file():
            self._send(404, {"ok": False, "error": "页面不存在"})
            return
        mime = {
            ".html": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".woff2": "font/woff2",
            ".ttf": "font/ttf",
        }.get(file.suffix, mimetypes.guess_type(file.name)[0] or "application/octet-stream")
        body = file.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            return

    def _send(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            return


def _optional_int(value) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _optional_float(value) -> float | None:
    if value is None or value == "":
        return None
    return float(value)


def main() -> None:
    print("正在生成约 120 个交易日的历史行情…", flush=True)
    market.warmup(120)
    thread = threading.Thread(target=market_loop, name="market", daemon=True)
    thread.start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"模拟时钟 {market._clock_text()}", flush=True)
    print(f"模拟盘已启动: http://127.0.0.1:{PORT}", flush=True)
    print("默认 4 倍速，大约 15 秒走完一个交易日。1 倍速大约 1 分钟。", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        with runner_lock:
            runner_state["stop"] = True
        server.server_close()


if __name__ == "__main__":
    main()
