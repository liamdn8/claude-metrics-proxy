#!/usr/bin/env python3
"""Proxy cục bộ giữa Claude Code/Codex và endpoint LLM (chuẩn Anthropic Messages hoặc OpenAI Responses). Chỉ dùng thư viện chuẩn.

  python3 llm_proxy.py --upstream https://ENDPOINT-VAI --out ~/claude-otel/proxy-bodies
  Tùy chọn: --port 8787   --ca /duong/dan/ca-noi-bo.pem

Xem báo cáo trực tiếp: http://127.0.0.1:8787/_report/  (cần read_requests.py cùng thư mục; tự cập nhật, đổi được tên phiên)

Dữ liệu được chuyển nguyên vẹn, không sửa. Request/response, gồm cả thinking nếu endpoint có trả về,
được lưu cùng định dạng với OTEL_LOG_RAW_API_BODIES để đọc bằng read_requests.py.
Không ghi API key trong header. Chỉ lắng nghe trên 127.0.0.1.
"""
import argparse, base64, gzip, http.client, json, os, ssl, sys, threading, time, uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

import codex_adapter

try:
    import export_data
    import read_requests
except ImportError:  # thiếu file thì proxy vẫn chạy, chỉ không có trang báo cáo
    read_requests = export_data = None

REPORT = "/_report"

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "upgrade", "host", "content-length", "accept-encoding"}
LOCK = threading.Lock()


def from_sse(raw):
    """Ghép các sự kiện stream thành một response hoàn chỉnh."""
    msg, parts = None, {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        try:
            e = json.loads(line[5:])
        except ValueError:
            continue
        t = e.get("type")
        if t == "message_start":
            msg = e["message"]
            msg["content"] = []
        elif msg is None:
            continue
        elif t == "content_block_start":
            msg["content"].append(dict(e["content_block"]))
            parts[e["index"]] = (msg["content"][-1], [])
        elif t == "content_block_delta" and e["index"] in parts:
            b, js = parts[e["index"]]
            d = e["delta"]
            if d["type"] == "input_json_delta":
                js.append(d.get("partial_json", ""))
            else:
                for k in ("text", "thinking", "signature"):
                    if k in d:
                        b[k] = (b.get(k) or "") + d[k]
        elif t == "message_delta":
            msg.update({k: v for k, v in e.get("delta", {}).items() if v is not None})
            msg["usage"] = {**(msg.get("usage") or {}),
                            **{k: v for k, v in (e.get("usage") or {}).items() if v is not None}}
        elif t == "error":
            msg["content"].append({"type": "text", "text": "[LỖI STREAM] " + json.dumps(e.get("error"), ensure_ascii=False)})
    for b, js in parts.values():
        if js:
            try:
                b["input"] = json.loads("".join(js) or "{}")
            except ValueError:
                b["input"] = {"(JSON không hợp lệ)": "".join(js)}
    return msg


def save(out, body, raw, ctype, status, session, ts, dur=None, ttft=None, headers=None):
    try:
        req = json.loads(gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body)
    except (ValueError, OSError, EOFError):
        print("Request không phải JSON, bỏ qua ghi log", file=sys.stderr, flush=True)
        return
    clock = datetime.now().strftime("%H:%M:%S")
    rid = str(uuid.uuid4())
    (out / f"{rid}.request.json").write_text(json.dumps(req, ensure_ascii=False), encoding="utf-8")
    res, codex, extra = None, codex_adapter.is_codex(req), {"agent": (headers or {}).get("x-claude-code-agent-id")}
    if codex:
        extra = codex_adapter.meta(req, headers or {})
        session = extra.pop("session")
    why = ""
    if status == 200:
        try:
            raw = codex_adapter.unpack(raw)
            res = (codex_adapter.from_sse if codex else from_sse)(raw) if codex_adapter.is_sse(raw) else json.loads(raw)
            why = "" if res else "không thấy response trong luồng dữ liệu"
        except Exception as e:  # lỗi đọc log không được ảnh hưởng tới phiên làm việc
            why = repr(e)[:150]
    if not res:
        (out / f"{rid}.error.txt").write_bytes(raw if status == 200 else raw[:100_000])
        if status == 200:
            print(f"{clock} HTTP 200 nhưng không ghi được nội dung: {why} (Content-Type: {ctype or 'không có'}, {len(raw)} byte), "
                  f"xem {rid}.error.txt", flush=True)
        else:
            print(f"{clock} HTTP {status} – lỗi, xem {rid}.error.txt", flush=True)
    if not session:
        try:
            session = json.loads(req["metadata"]["user_id"])["session_id"]
        except (KeyError, ValueError, TypeError):
            session = "khong-ro-phien"
    if res:
        (out / f"{rid}.response.json").write_text(json.dumps(res, ensure_ascii=False), encoding="utf-8")
    with LOCK, open(out / "index.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps({"timestamp": ts, "session_id": session, "query_source": "", "model": (res or req).get("model"),
                            "request_file": f"{rid}.request.json", "response_file": f"{rid}.response.json" if res else None, "status": status, **extra,
                            "duration_ms": dur, "ttft_ms": ttft}) + "\n")
    if not res:
        return
    if codex:
        res = codex_adapter.response(res)
    u = res.get("usage") or {}
    think = sum(len(b.get("thinking") or "") for b in res.get("content", []) if b.get("type") == "thinking")
    print(f"{clock} {res.get('model')} | output {u.get('output_tokens')} token | thinking {think} ký tự", flush=True)


class Report:
    """Dựng trang báo cáo bằng read_requests; chỉ đọc lại log khi có request mới."""

    def __init__(self, out):
        self.out, self.lock, self.sig, self.sessions, self.pages = out, threading.Lock(), None, {}, {}
        self.files, self.stats, self.names, self.lines = {}, {}, {}, {}

    def version(self):
        idx = self.out / "index.jsonl"
        return self.out.stat().st_mtime_ns, idx.stat().st_size if idx.exists() else 0

    def update(self, field, save, body):
        x = json.loads(body)
        with self.lock:
            if x["session"] not in self.sessions:
                return False
            save(self.out, x["session"], x[field])
            self.sig = None
            return True

    def export(self, body):
        x = json.loads(body)
        with self.lock:
            sessions = read_requests.load(self.out, self.files)
            chosen = {k: sessions[k] for k in x["sessions"] if k in sessions}
            if not chosen:
                return None
            return export_data.dumps(export_data.build(chosen, read_requests.load_names(self.out), read_requests.load_lines(self.out), x.get("content") is True))

    def manage(self, body):
        x = json.loads(body)
        with self.lock, LOCK:  # LOCK: không cho ghi thêm vào index trong lúc sắp xếp lại
            if x["action"] == "delete":
                self.sessions = read_requests.load(self.out, self.files)
                n = read_requests.delete_sessions(self.out, self.sessions, x["sessions"])
                print(f"Đã chuyển {n} phiên vào thùng rác: {self.out / read_requests.TRASH}", flush=True)
            elif x["action"] == "restore":
                read_requests.restore_trash(self.out)
            elif x["action"] == "purge":
                read_requests.empty_trash(self.out)
            else:
                return False
            self.sig = None
            self.files.clear()
            return True

    def get(self, name):
        with self.lock:
            sig = self.version()
            if sig != self.sig:
                self.sessions, self.pages, self.sig = read_requests.load(self.out, self.files), {}, sig
                self.names = read_requests.load_names(self.out)
                self.lines = read_requests.load_lines(self.out)
            if name not in self.pages:
                if name == "index.html":
                    self.pages[name] = (read_requests.index_html(self.sessions, self.names, True, self.stats, self.lines,
                                                                 read_requests.trash_info(self.out)) if self.sessions or read_requests.trash_info(self.out) else
                                        "<!doctype html><meta charset=utf-8><p>Chưa có request nào. Hãy gửi một câu trong Claude Code rồi chờ vài giây.<script>setTimeout(()=>location.reload(),4000)</script>")
                else:
                    sid = next((s for s in self.sessions if read_requests.page_name(s) == name), None)
                    if sid is None:
                        return None
                    self.pages[name] = read_requests.session_html(sid, self.sessions[sid], self.names.get(sid), True, self.lines.get(sid))
            return self.pages[name]


def connect(up, ctx, via):
    """Mở kết nối tới LLM; via là proxy mạng của công ty (chỉ áp dụng cho upstream https)."""
    if up.scheme != "https":
        return http.client.HTTPConnection(up.hostname, up.port, timeout=600)
    if not via:
        return http.client.HTTPSConnection(up.hostname, up.port, timeout=600, context=ctx)
    conn = http.client.HTTPSConnection(via.hostname, via.port or 8080, timeout=600, context=ctx)
    auth = {}
    if via.username:
        cred = f"{unquote(via.username)}:{unquote(via.password or '')}".encode()
        auth["Proxy-Authorization"] = "Basic " + base64.b64encode(cred).decode()
    conn.set_tunnel(up.hostname, up.port or 443, headers=auth)
    return conn


def handler(up, out, ctx, port, telemetry=None, via=None, codex_up=None):
    report = Report(out) if read_requests else None
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def serve_report(self, path, body=b""):
            code, loc, text = 200, None, ""
            if self.headers.get("Host") not in hosts:  # chặn trang web lạ đọc log qua DNS rebinding
                code, text = 403, "Forbidden"
            elif report is None:
                code, text = 503, "Thiếu read_requests.py cùng thư mục với llm_proxy.py"
            elif self.command == "POST":
                origin = self.headers.get("Origin")
                forms = {"rename": ("name", read_requests.save_name), "lines": ("lines", read_requests.save_lines)}
                form = forms.get(path[len(REPORT) + 1:])
                many, export = path == REPORT + "/sessions", path == REPORT + "/export"
                if (not (form or many or export) or "json" not in self.headers.get("Content-Type", "")
                        or (origin and urlsplit(origin).netloc not in hosts)):
                    code, text = 403, "Forbidden"
                else:
                    try:
                        if export:
                            text = report.export(body)
                            code, text = (200, text) if text else (404, "")
                        else:
                            code = 200 if (report.manage(body) if many else report.update(*form, body)) else 404
                    except (ValueError, KeyError, TypeError) as e:
                        print("Yêu cầu từ trang báo cáo bị lỗi:", repr(e)[:200], file=sys.stderr, flush=True)
                        code = 400
            elif path == REPORT + "/version":
                text = "-".join(map(str, report.version()))
            elif path == REPORT:
                code, loc = 302, REPORT + "/"
            else:
                try:
                    text = report.get(path[len(REPORT) + 1:] or "index.html")
                    if text is None:
                        code, text = 404, "Không có phiên này"
                except Exception as e:  # lỗi báo cáo không được làm dừng proxy
                    print("Lỗi dựng báo cáo:", repr(e), file=sys.stderr, flush=True)
                    code, text = 500, "Lỗi dựng báo cáo, xem cửa sổ proxy"
            data = text.encode()
            self.send_response_only(code)
            if loc:
                self.send_header("Location", loc)
            self.send_header("Content-Type", ("application/json" if self.command == "POST" else "text/html" if code == 200 else "text/plain") + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def take_telemetry(self, path, body):
            code, text = 404, "{}"
            if telemetry:
                try:
                    code, text = telemetry(path, self.headers, body)
                except Exception as e:  # lỗi ghi CSV không được làm dừng proxy
                    print("Không ghi được telemetry:", repr(e), file=sys.stderr, flush=True)
                    code = 503
            self.send_response_only(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(text.encode())))
            self.end_headers()
            self.wfile.write(text.encode())

        def forward(self):
            path = urlsplit(self.path).path
            if self.command in ("GET", "POST") and (path == REPORT or path.startswith(REPORT + "/")):
                return self.serve_report(path, self.rfile.read(int(self.headers.get("Content-Length") or 0)))
            t0, ttft = time.monotonic(), None
            ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds")
            body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
            if self.command == "POST" and path in ("/v1/logs", "/v1/metrics"):
                return self.take_telemetry(path, body)  # không bao giờ chuyển telemetry tới LLM
            hdr = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
            hdr["Accept-Encoding"] = "identity"
            # Codex đi tới địa chỉ riêng, nên key của bên này không bị gửi nhầm sang bên kia
            codex = path.endswith(("/responses", "/responses/compact")) or "codex" in (self.headers.get("User-Agent") or "").lower()
            to = codex_up if codex else up
            if to is None:
                print(f"Từ chối request của {'Codex' if codex else 'Claude Code'}: chưa chọn địa chỉ trong main.py", file=sys.stderr, flush=True)
                self.close_connection = True
                return self.send_error(403, "Upstream not selected in main.py")
            conn = connect(to, ctx, via)
            try:
                conn.request(self.command, to.path.rstrip("/") + self.path, body or None, hdr)
                r = conn.getresponse()
            except (OSError, http.client.HTTPException) as e:
                print("Không nối được tới endpoint:", repr(e), file=sys.stderr, flush=True)
                self.send_error(502, "Upstream error")
                conn.close()
                return
            raw = bytearray()
            has_body = self.command != "HEAD" and r.status not in (204, 304)
            self.send_response_only(r.status, r.reason)
            for k, v in r.getheaders():
                if k.lower() not in HOP:
                    self.send_header(k, v)
            if has_body:
                self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                while has_body:
                    c = r.read1(65536)
                    if not c:
                        break
                    raw += c
                    if ttft is None and (b"content_block_delta" in raw or b"response.output_item.added" in raw):
                        ttft = round(1000 * (time.monotonic() - t0))
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(c), c))
                    self.wfile.flush()
                if has_body:
                    self.wfile.write(b"0\r\n\r\n")
            except (OSError, http.client.HTTPException):  # một bên ngắt giữa chừng: vẫn lưu phần đã nhận
                self.close_connection = True
            finally:
                conn.close()
            if self.command == "POST" and path.endswith(("/v1/messages", "/responses")):
                try:
                    save(out, body, bytes(raw), r.getheader("Content-Type") or "", r.status,
                         self.headers.get("x-claude-code-session-id"), ts,
                         round(1000 * (time.monotonic() - t0)), ttft,
                         self.headers)
                except Exception as e:  # lỗi ghi log không được ảnh hưởng tới phiên làm việc
                    print("Không ghi được log:", repr(e), file=sys.stderr, flush=True)

        do_GET = do_POST = do_HEAD = do_PUT = do_DELETE = do_OPTIONS = forward
    return H


def serve(upstream, out, port=8787, ca=None, on_ready=None, telemetry=None, network_proxy=None, codex_upstream=None):
    """Chạy proxy tới khi bấm Ctrl+C. on_ready(url_báo_cáo) được gọi khi đã sẵn sàng.
    telemetry(path, headers, body) -> (mã HTTP, nội dung): nhận OTLP trên cùng cổng."""
    up = urlsplit(upstream) if upstream else None
    if not up and not codex_upstream:
        sys.exit("Cần ít nhất một địa chỉ LLM.")
    if up and (up.scheme not in ("http", "https") or not up.hostname):
        sys.exit("Địa chỉ upstream phải có dạng http(s)://ten-may[:port][/duong-dan]")
    if any(x and x.hostname in ("127.0.0.1", "localhost") and x.port == port for x in (up, urlsplit(codex_upstream or ""))):
        sys.exit("Địa chỉ upstream đang trỏ về chính proxy.")
    codex_up = urlsplit(codex_upstream) if codex_upstream else None
    if codex_up and (codex_up.scheme not in ("http", "https") or not codex_up.hostname):
        sys.exit("Địa chỉ Codex phải có dạng http(s)://ten-may[:port][/duong-dan]")
    via = urlsplit(network_proxy) if network_proxy else None
    if via and (via.scheme != "http" or not via.hostname):
        sys.exit("Proxy mạng phải có dạng http://ten-may:port")
    os.umask(0o077)
    out = Path(out).expanduser()
    out.mkdir(parents=True, exist_ok=True)
    ctx = ssl.create_default_context(cafile=str(Path(ca).expanduser()) if ca else None)
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", port), handler(up, out, ctx, port, telemetry, via, codex_up))
    except OSError as e:
        sys.exit(f"Không mở được cổng {port} ({e.strerror}). Có thể proxy khác đang chạy.")
    url = f"http://127.0.0.1:{port}{REPORT}/" if read_requests else None
    print((f"Claude Code: http://127.0.0.1:{port} -> {upstream}\n" if up else "")
          + (f"Codex:       http://127.0.0.1:{port} -> {codex_upstream}\n" if codex_up else "") + f"Log:         {out.resolve()}\n"
          f"Báo cáo:     {url or 'tắt, vì thiếu read_requests.py'}", flush=True)
    if on_ready:
        on_ready(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nĐã dừng.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--upstream", required=True)
    ap.add_argument("--out", type=Path, default=Path("proxy-bodies"))
    ap.add_argument("--port", type=int, default=8787)
    ap.add_argument("--ca")
    a = ap.parse_args()
    serve(a.upstream, a.out, a.port, a.ca)