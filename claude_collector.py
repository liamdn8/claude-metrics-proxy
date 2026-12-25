#!/usr/bin/env python3
"""Thu telemetry của Claude Code (OTLP http/json) và ghi ra CSV theo ngày. Chỉ dùng thư viện chuẩn.

  python3 claude_collector.py                                   chỉ máy này, ghi vào ./data
  COLLECTOR_TOKEN=... python3 claude_collector.py --host 0.0.0.0  nhận từ nhiều máy
  Tùy chọn: --port 4318  --data ./data  --keep-days 90

File: api_requests-, api_errors-, tool_calls-, prompts-, metrics-<ngày UTC>.csv
Không ghi nội dung prompt, lệnh Bash hay source code, kể cả khi máy dev có gửi lên.
"""
import argparse, csv, gzip, hmac, json, os, sys, threading, time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

COMMON = {"time": "event.timestamp", "team": "team", "tool": "tool", "dev": "dev", "task": "task",
          "session": "session.id", "prompt_id": "prompt.id", "seq": "event.sequence"}
EVENTS = {
    "api_request": ("api_requests", ["model", "input_tokens", "output_tokens", "cache_read_tokens",
                    "cache_creation_tokens", "duration_ms", "ttft_ms", "cost_usd", "effort", "query_source"]),
    "api_error": ("api_errors", ["model", "status_code", "attempt", "duration_ms"]),
    "tool_result": ("tool_calls", ["tool_name", "success", "duration_ms", "error_type",
                    "tool_input_size_bytes", "tool_result_size_bytes"]),
    "user_prompt": ("prompts", ["prompt_length"]),
}
METRIC = ["metric", "type", "model", "value", "temporality"]
MAX_BODY = 32 * 1024 * 1024
LOCK = threading.Lock()


def val(v):
    if "intValue" in v:
        return int(v["intValue"])
    return next((x for x in v.values() if not isinstance(x, (dict, list))), "")


def attrs(items):
    return {x["key"]: val(x.get("value", {})) for x in items or []}


def safe(v):
    """Chặn công thức khi mở CSV bằng Excel."""
    return "'" + v if isinstance(v, str) and v[:1] in ("=", "+", "-", "@") else v


def iso(ns):
    return datetime.fromtimestamp(int(ns or 0) / 1e9, timezone.utc).isoformat(timespec="milliseconds")


def check_time(t, ns):
    """Tên file lấy từ thời gian nên chỉ nhận đúng định dạng ISO."""
    try:
        return datetime.fromisoformat(str(t).replace("Z", "+00:00")).astimezone(timezone.utc).isoformat(timespec="milliseconds")
    except ValueError:
        return iso(ns or time.time_ns())


def common(a):
    return {c: a.get(k, "") for c, k in COMMON.items()}


def parse_logs(data):
    for rl in data.get("resourceLogs", []):
        res = attrs(rl.get("resource", {}).get("attributes"))
        for sl in rl.get("scopeLogs", []):
            for r in sl.get("logRecords", []):
                a = {**res, **attrs(r.get("attributes"))}
                spec = EVENTS.get(str(a.get("event.name", "")).replace("claude_code.", ""))
                if spec:
                    row = common(a)
                    row["time"] = check_time(row["time"], r.get("timeUnixNano"))
                    row.update({c: a.get(c, "") for c in spec[1]})
                    yield spec[0], list(COMMON) + spec[1], row


def parse_metrics(data):
    for rm in data.get("resourceMetrics", []):
        res = attrs(rm.get("resource", {}).get("attributes"))
        for sm in rm.get("scopeMetrics", []):
            for m in sm.get("metrics", []):
                s = m.get("sum") or {}
                for p in s.get("dataPoints", []):
                    a = {**res, **attrs(p.get("attributes"))}
                    row = common(a)
                    v = p.get("asDouble", p.get("asInt", 0))
                    row.update(time=iso(p.get("timeUnixNano")), metric=m["name"], type=a.get("type", ""),
                               model=a.get("model", ""), value=float(v),
                               temporality={1: "delta", 2: "cumulative"}.get(s.get("aggregationTemporality"), ""))
                    yield "metrics", list(COMMON) + METRIC, row


def write(data_dir, rows):
    files = {}
    for name, cols, row in rows:
        files.setdefault((f"{name}-{str(row['time'])[:10]}.csv", tuple(cols)), []).append(row)
    with LOCK:
        for (fn, cols), rs in files.items():
            p = data_dir / fn
            new = not p.exists() or p.stat().st_size == 0
            with open(p, "a", newline="", encoding="utf-8") as f:
                w = csv.DictWriter(f, cols)
                if new:
                    w.writeheader()
                w.writerows({k: safe(v) for k, v in r.items()} for r in rs)


def start_cleanup(data_dir, days):
    def loop():
        while True:
            for p in Path(data_dir).glob("*-????-??-??.csv"):
                if p.stat().st_mtime < time.time() - days * 86400:
                    p.unlink()
            time.sleep(6 * 3600)
    threading.Thread(target=loop, daemon=True).start()


PATHS = {"/v1/logs": parse_logs, "/v1/metrics": parse_metrics}


def ingest(path, headers, raw, data_dir):
    """Xử lý một gói OTLP, trả về (mã HTTP, nội dung). Chương trình khác có thể import hàm này."""
    if path not in PATHS:
        return 404, "{}"
    if "json" not in (headers.get("Content-Type") or ""):
        return 415, '{"error":"dat OTEL_EXPORTER_OTLP_PROTOCOL=http/json"}'
    try:
        if headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        rows = list(PATHS[path](json.loads(raw)))
    except (ValueError, KeyError, TypeError, AttributeError, OSError, EOFError) as e:
        print("Bỏ qua gói telemetry lỗi:", repr(e), file=sys.stderr, flush=True)
        return 400, "{}"
    write(Path(data_dir), rows)
    return 200, "{}"


def make_handler(data_dir, token):
    class H(BaseHTTPRequestHandler):
        timeout = 30

        def log_message(self, *a):
            pass

        def reply(self, code, msg="{}"):
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg.encode())))
            self.end_headers()
            self.wfile.write(msg.encode())

        def do_GET(self):
            self.reply(200 if self.path == "/health" else 404)

        def do_POST(self):
            size = int(self.headers.get("Content-Length") or 0)
            if size > MAX_BODY:
                self.close_connection = True
                return self.reply(413)
            raw = self.rfile.read(size)
            got = self.headers.get("Authorization", "")
            if token and not hmac.compare_digest(got.encode(), f"Bearer {token}".encode()):
                return self.reply(401)
            self.reply(*ingest(self.path, self.headers, raw, data_dir))
    return H


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=4318)
    ap.add_argument("--data", type=Path, default=Path("data"))
    ap.add_argument("--keep-days", type=int, default=90)
    a = ap.parse_args()
    tok = os.environ.get("COLLECTOR_TOKEN", "")
    if a.host not in ("127.0.0.1", "localhost") and not tok:
        sys.exit("Nhận từ máy khác thì phải đặt COLLECTOR_TOKEN.")
    os.umask(0o077)
    a.data.mkdir(parents=True, exist_ok=True)
    start_cleanup(a.data, a.keep_days)
    print(f"Đang nhận tại http://{a.host}:{a.port}, ghi vào {a.data.resolve()}", flush=True)
    try:
        ThreadingHTTPServer((a.host, a.port), make_handler(a.data, tok)).serve_forever()
    except KeyboardInterrupt:
        pass
