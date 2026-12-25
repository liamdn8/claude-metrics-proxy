#!/usr/bin/env python3
"""Chạy proxy ghi log LLM, trang báo cáo và bộ thu telemetry trên cùng một cổng. Sửa phần CẤU HÌNH rồi chạy: python3 main.py"""
import sys
import webbrowser
from pathlib import Path

import claude_collector
import llm_proxy
import read_requests

# ==================== CẤU HÌNH ====================

# Claude Code: các endpoint chuẩn Anthropic Messages. Địa chỉ gốc, không kèm /v1/messages
CLAUDE_UPSTREAMS = {
    "active": "anthropic",  # chọn một tên bên dưới, hoặc None để tắt
    "upstreams": {
        "vai": "http://<ip>:<port>/model-as-a-service",
        "anthropic": "https://api.anthropic.com",
    },
}

# Codex: các endpoint chuẩn OpenAI Responses. Địa chỉ đầy đủ, chỉ bỏ phần /responses ở cuối
CODEX_UPSTREAMS = {
    "active": "chatgpt",  # chọn một tên bên dưới, hoặc None để tắt
    "upstreams": {
        "chatgpt": "https://chatgpt.com/backend-api/codex",  # đăng nhập bằng tài khoản ChatGPT (subscription)
        "openai": "https://api.openai.com/v1",               # dùng API key
    },
}
# Hai công cụ luôn mở cùng lúc. Đổi "active" xong phải chạy lại main.py

# Proxy mạng của công ty để ra Internet, ví dụ "http://10.0.0.1:3128". Chỉ dùng cho địa chỉ https
NETWORK_PROXY = None

# Cổng của proxy và trang báo cáo trên máy này
PORT = 8787

# Thư mục lưu log. Đổi tên cho mỗi đợt test, ví dụ "~/claude-otel/dot-1"
LOG_DIR = "~/claude-otel/proxy-bodies"

# Thu thêm telemetry ra CSV: số dòng code, thời gian chạy tool, nhãn team/task
COLLECT_TELEMETRY = True
CSV_DIR = "~/claude-otel/data"
KEEP_DAYS = 90  # tự xóa file CSV cũ hơn số ngày này

# Thư mục/file được coi là core, để tách riêng số dòng AI sửa ở phần này.
# File có đường dẫn chứa một trong các chuỗi dưới đây, ví dụ ["src/common/", "domain/"]
CORE_PATHS = []

# Che chuỗi giống mật khẩu/API key trên trang báo cáo (file log gốc luôn không che)
MASK_SECRETS = True

# Tự mở trang báo cáo khi khởi động
OPEN_BROWSER = True

# File chứng chỉ CA nội bộ (.pem), chỉ cần khi địa chỉ https dùng chứng chỉ công ty
CA_FILE = None

# ==================================================


def pick(var, group):
    """Địa chỉ đang được chọn trong một nhóm; None nếu nhóm bị tắt."""
    name, ups = group["active"], group["upstreams"]
    if not name:
        return None
    if name not in ups:
        sys.exit(f'{var}: "active" là "{name}" nhưng không có trong "upstreams". Các tên hợp lệ: {", ".join(ups)}')
    if "<" in ups[name]:
        sys.exit(f'{var}: hãy điền địa chỉ "{name}" trong main.py trước khi chạy.')
    return ups[name]


def ready(url):
    env = {"ANTHROPIC_BASE_URL": f"http://127.0.0.1:{PORT}"}
    if COLLECT_TELEMETRY:
        print("CSV:        ", Path(CSV_DIR).expanduser())
        env.update({
            "CLAUDE_CODE_ENABLE_TELEMETRY": "1",
            "OTEL_LOGS_EXPORTER": "otlp",
            "OTEL_METRICS_EXPORTER": "otlp",
            "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE": "delta",
            "OTEL_EXPORTER_OTLP_PROTOCOL": "http/json",
            "OTEL_EXPORTER_OTLP_ENDPOINT": f"http://127.0.0.1:{PORT}",
        })
    if CLAUDE_UPSTREAMS["active"]:
        print("\nClaude Code, khối env trong ~/.claude/settings.json cần có:")
        print(",\n".join(f'  "{k}": "{v}"' for k, v in env.items()))
    if CODEX_UPSTREAMS["active"]:
        login = "chatgpt.com" in CODEX_UPSTREAMS["upstreams"][CODEX_UPSTREAMS["active"]]
        print(f'''
Codex, trong ~/.codex/config.toml:
  model_provider = "do_luong"      # đặt ở đầu file
  [model_providers.do_luong]       # đặt ở cuối file
  name = "Proxy do luong"
  base_url = "http://127.0.0.1:{PORT}"
  wire_api = "responses"
  {'requires_openai_auth = true      # dùng lại đăng nhập ChatGPT, không khai env_key' if login else 'env_key = "OPENAI_API_KEY"'}''')
    print("\nBấm Ctrl+C để dừng.\n", flush=True)
    if OPEN_BROWSER and url:
        webbrowser.open(url)


if __name__ == "__main__":
    claude_url = pick("CLAUDE_UPSTREAMS", CLAUDE_UPSTREAMS)
    codex_url = pick("CODEX_UPSTREAMS", CODEX_UPSTREAMS)
    if not claude_url and not codex_url:
        sys.exit("Cần bật ít nhất một nhóm: CLAUDE_UPSTREAMS hoặc CODEX_UPSTREAMS.")
    read_requests.MASK = MASK_SECRETS
    read_requests.CORE_PATHS = CORE_PATHS
    telemetry = None
    if COLLECT_TELEMETRY:
        csv_dir = Path(CSV_DIR).expanduser()
        csv_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        claude_collector.start_cleanup(csv_dir, KEEP_DAYS)

        def telemetry(path, headers, body):
            return claude_collector.ingest(path, headers, body, csv_dir)

    llm_proxy.serve(claude_url, LOG_DIR, PORT, CA_FILE, ready, telemetry, NETWORK_PROXY, codex_url)