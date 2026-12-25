#!/usr/bin/env python3
"""Xuất số liệu các phiên ra một file JSON để đưa cho AI (như Claude) phân tích.

  python3 export_data.py ~/claude-otel/proxy-bodies --out danh-gia.json
  python3 export_data.py ~/claude-otel/proxy-bodies --out danh-gia.json --content   kèm yêu cầu, câu trả lời, lệnh
  --session cf59   chỉ phiên có ID bắt đầu bằng cf59

Mặc định KHÔNG có prompt, câu trả lời, tên file hay source code.
"""
import argparse, json, os, sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import read_requests as R

LIMIT = {"prompt": 2000, "answer": 2000, "input": 500, "error": 500}

NOTES = [
    "Mỗi bảng gồm columns và rows. Nối các bảng bằng cột session.",
    "Thời gian tính bằng giây. Token do endpoint báo về.",
    "CHƯA có dữ liệu về việc kết quả đúng hay sai. Không kết luận công cụ nào tốt hơn chỉ từ thời gian, token hay số dòng code; hãy hỏi người dùng kết quả nghiệm thu từng phiên.",
    "Các phiên có thể khác nhau về độ khó. Chỉ so trực tiếp những phiên làm cùng một task; nếu không rõ thì hỏi người dùng.",
    "Token của các model khác nhau dùng tokenizer khác nhau, chênh lệch nhỏ không có ý nghĩa.",
    "cache_tokens bằng 0 có thể do endpoint không báo số liệu, không chắc là cache hỏng.",
    "tool_and_wait_s gồm cả thời gian chờ người dùng duyệt quyền, không chỉ thời gian chạy tool.",
    "Số dòng code có lines_source = auto là tổng các lần AI sửa bằng công cụ sửa file, có thể thiếu nếu AI ghi file bằng lệnh shell (xem shell_write_calls). manual là số người dùng nhập, thường lấy từ git diff. Không so auto với manual.",
    "Codex thường gộp nhiều thao tác vào một tool call exec, nên không so số tool call giữa Codex và Claude Code.",
    "Mỗi cấu hình có ít phiên thì chỉ nên nêu xu hướng, không khẳng định.",
]
COLUMNS = {
    "sessions": {
        "session": "Mã phiên rút gọn", "name": "Tên phiên", "client": "Công cụ: claude-code hoặc codex", "model": "Model chính", "effort": "Mức suy luận",
        "started_at": "Lúc bắt đầu", "asks": "Số yêu cầu của người dùng", "total_s": "Tổng thời gian hoàn thành, không tính lúc nghỉ giữa hai yêu cầu",
        "llm_s": "Phần thời gian chờ model", "tool_and_wait_s": "Phần còn lại: chạy tool và chờ duyệt",
        "time_is_estimate": "true: log thiếu thời gian request, thời gian chỉ là ước tính",
        "requests": "Số request tới LLM", "failed_requests": "Request không có response", "input_new_tokens": "Input không từ cache",
        "cache_tokens": "Input đọc từ cache", "output_tokens": "Output, gồm cả suy luận nếu endpoint tính", "median_ttft_s": "Trung vị thời gian chờ token đầu",
        "lines_added": "Dòng thêm", "lines_removed": "Dòng xóa", "core_added": "Dòng thêm ở phần core", "core_removed": "Dòng xóa ở phần core",
        "core_defined": "false: chưa khai báo thư mục core nên số core bằng 0 không có ý nghĩa", "lines_source": "auto hoặc manual", "files_changed": "Số file AI sửa, đếm tự động",
        "tool_calls": "Số lần gọi tool", "tool_errors": "Số lần tool trả lỗi", "repeated_calls": "Số lệnh giống hệt nhau bị gọi từ 3 lần", "shell_write_calls": "Lệnh shell có vẻ đã ghi file",
        "tools_declared": "Số tool khai báo", "tools_used": "Số loại tool đã dùng", "truncated_answers": "Câu trả lời bị cắt vì max_tokens"},
    "asks": {
        "session": "Mã phiên", "ask": "Thứ tự yêu cầu", "status": "Trạng thái", "total_s": "Tổng thời gian", "llm_s": "Chờ model", "tool_and_wait_s": "Chạy tool và chờ duyệt",
        "requests": "Số request", "input_tokens": "Tổng input, gồm cả cache", "output_tokens": "Output", "lines_added": "Dòng thêm", "lines_removed": "Dòng xóa"},
    "requests": {
        "session": "Mã phiên", "n": "Thứ tự request", "role": "main: hội thoại chính; sub: subagent; bg: chạy nền", "model": "Model", "duration_s": "Thời gian", "ttft_s": "Chờ token đầu",
        "input_new_tokens": "Input mới", "cache_tokens": "Từ cache", "output_tokens": "Output", "stop_reason": "Lý do dừng; trống nếu lỗi", "http_status": "Mã HTTP nếu có", "tools": "Tool được gọi",
        **{f"chars_{k}": f"Số ký tự gửi đi thuộc phần: {v}" for k, v in R.KINDS.items()}},
    "tools": {"session": "Mã phiên", "tool": "Tên tool", "calls": "Số lần gọi", "errors": "Số lần lỗi"},
}


def cut(text, limit):
    text = R.SECRET.sub("[ĐÃ CHE]", str(text or "")).strip()
    return text if len(text) <= limit else text[:limit] + f"… [cắt bớt, tổng {len(text)} ký tự]"


def sec(x):
    return None if x is None else round(x, 2)


def client_of(reqs):
    return "codex" if any(r[2].get("client") == "codex" for r in reqs) else "claude-code"


def content_of(reqs, s):
    """Nội dung từng yêu cầu: câu hỏi, câu trả lời cuối và các tool call đã rút gọn (không có kết quả tool, trừ lỗi)."""
    errors = {}
    for _, _, req, _, _ in reqs:
        for m in req.get("messages", []):
            for b in R.blocks(m["content"]):
                if b.get("type") == "tool_result" and b.get("is_error"):
                    errors[b.get("tool_use_id")] = R.result_text(b.get("content"))
    roles, out = R.roles(reqs), []
    for k, t in enumerate(s["turns"]):
        stop = s["turns"][k + 1]["first"] if k + 1 < len(s["turns"]) else len(reqs)
        answer, calls = "", []
        for i in range(t["first"], stop):
            if roles[i] == "bg":
                continue
            blk = R.blocks((reqs[i][3] or {}).get("content"))
            text = "\n".join(b["text"] for b in blk if b.get("type") == "text")
            answer = text if text and roles[i] == "main" else answer
            for b in blk:
                if b.get("type") == "tool_use":
                    c = {"request": i + 1, "tool": b.get("name"), "input": cut(json.dumps(b.get("input"), ensure_ascii=False), LIMIT["input"])}
                    if b.get("id") in errors:
                        c["error"] = cut(errors[b["id"]], LIMIT["error"])
                    calls.append(c)
        out.append({"ask": k + 1, "prompt": cut(t["text"], LIMIT["prompt"]), "final_answer": cut(answer, LIMIT["answer"]), "tool_calls": calls})
    return out


def build(sessions, names=None, lines=None, content=False):
    names, lines = names or {}, lines or {}
    T, texts = {k: [] for k in COLUMNS}, []
    ordered = sorted(sessions.items(), key=lambda x: x[1][0][0])
    short = {sid: f"P{i:02d}-{sid[-6:]}" for i, (sid, _) in enumerate(ordered, 1)}
    for sid, reqs in ordered:
        s, me = R.collect(reqs, lines.get(sid)), short[sid]
        calls, errs = R.tools_of(s)
        roles = R.roles(reqs)
        main = [r for r, x in zip(reqs, roles) if x == "main"] or reqs
        model = Counter(str((r[3] or {}).get("model") or r[2].get("model")) for r in main).most_common(1)[0][0]
        effort = next((e for r in reversed(main) if (e := (r[2].get("output_config") or {}).get("effort"))), None)
        # tên tự động lấy từ prompt nên chỉ xuất khi người dùng đồng ý kèm nội dung; tên đặt tay thì luôn xuất
        name = names.get(sid) or (R.title_of(reqs) if content else None)
        T["sessions"].append(dict(
            session=me, name=cut(name, 160) if name else None, client=client_of(reqs), model=model, effort=effort,
            started_at=datetime.fromisoformat(reqs[0][0].replace("Z", "+00:00")).astimezone().isoformat(timespec="seconds"),
            asks=s["asks"], total_s=sec(s["work"]), llm_s=sec(s["llm"]), tool_and_wait_s=sec(max(0, s["work"] - s["llm"])), time_is_estimate=not s["timed"],
            requests=s["requests"], failed_requests=s["failed"], input_new_tokens=s["new"], cache_tokens=s["cache"], output_tokens=s["out"],
            median_ttft_s=sec(R.st.median(s["ttft"])) if s["ttft"] else None, lines_added=s["add"], lines_removed=s["rem"], core_added=s["cadd"], core_removed=s["crem"],
            core_defined=bool(R.CORE_PATHS or s["cadd"] or s["crem"]), lines_source="manual" if s["manual"] else "auto", files_changed=len(s["files"]),
            tool_calls=sum(calls.values()), tool_errors=sum(errs.values()), repeated_calls=len(s["loops"]), shell_write_calls=s["shell"],
            tools_declared=len(s["declared"]), tools_used=len(calls), truncated_answers=s["cut"]))
        for k, t in enumerate(s["turns"], 1):
            T["asks"].append(dict(session=me, ask=k, status=t["status"], total_s=sec(t["total"]), llm_s=sec(t["llm"]), tool_and_wait_s=sec(max(0, t["total"] - t["llm"])),
                                  requests=t["n"], input_tokens=t["inp"], output_tokens=t["out"], lines_added=t["add"], lines_removed=t["rem"]))
        for i, ((_, _, req, res, meta), role) in enumerate(zip(reqs, roles), 1):
            new, cached, out = R.usage(res)
            used = Counter(b["name"] for b in R.blocks((res or {}).get("content")) if b.get("type") == "tool_use")
            ms = lambda key: sec(meta[key] / 1000) if meta.get(key) else None
            T["requests"].append(dict(session=me, n=i, role=role, model=(res or {}).get("model") or req.get("model"), duration_s=ms("duration_ms"), ttft_s=ms("ttft_ms"),
                                      input_new_tokens=new, cache_tokens=cached, output_tokens=out, stop_reason=(res or {}).get("stop_reason"), http_status=meta.get("status"),
                                      tools=", ".join(f"{k} x{v}" if v > 1 else k for k, v in used.items()), **{f"chars_{k}": v for k, v in R.composition(req).items()}))
        T["tools"] += [dict(session=me, tool=k, calls=v, errors=errs[k]) for k, v in calls.most_common()]
        if content:
            texts.append({"session": me, "asks": content_of(reqs, s)})
    data = {"about": "Số liệu đo khi dùng AI để lập trình (Claude Code, Codex), thu qua proxy cục bộ.",
            "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"), "includes_content": content, "how_to_read": NOTES,
            "columns": COLUMNS, "tables": {k: {"columns": list(COLUMNS[k]), "rows": [[r[c] for c in COLUMNS[k]] for r in v]} for k, v in T.items()}}
    if content:
        data["content"] = texts
    return data


def dumps(data):
    """JSON gọn: mỗi dòng của bảng nằm trên một dòng để dễ xem lại trước khi gửi đi."""
    d = lambda x: json.dumps(x, ensure_ascii=False)
    parts = [f"{d(k)}: {json.dumps(v, ensure_ascii=False, indent=1)}" for k, v in data.items() if k != "tables"]
    tabs = [f'{d(k)}: {{"columns": {d(t["columns"])}, "rows": [\n' + ",\n".join(d(r) for r in t["rows"]) + "\n]}" for k, t in data["tables"].items()]
    return "{\n" + ",\n".join(parts + ['"tables": {\n' + ",\n".join(tabs) + "\n}"]) + "\n}\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bodies", type=Path)
    ap.add_argument("--out", type=Path, default=Path("danh-gia.json"))
    ap.add_argument("--session", default="")
    ap.add_argument("--content", action="store_true")
    a = ap.parse_args()
    d = a.bodies.expanduser()
    sessions = {k: v for k, v in R.load(d).items() if k.startswith(a.session)}
    if not sessions:
        sys.exit("Không tìm thấy phiên nào.")
    os.umask(0o077)
    a.out.write_text(dumps(build(sessions, R.load_names(d), R.load_lines(d), a.content)), encoding="utf-8")
    print(f"Đã xuất {len(sessions)} phiên ra {a.out} ({a.out.stat().st_size / 1024:.0f} KB)")


if __name__ == "__main__":
    main()