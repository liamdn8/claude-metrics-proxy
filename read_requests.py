#!/usr/bin/env python3
"""Biến request/response thô của Claude Code và Codex thành trang HTML đọc được. Chỉ dùng thư viện chuẩn.

Bật ghi nội dung (đường dẫn tuyệt đối):
  OTEL_LOG_RAW_API_BODIES=file:$HOME/claude-otel/bodies claude
Đọc:
  python3 read_requests.py ~/claude-otel/bodies                 báo cáo tổng quan + mọi phiên -> ./readable/index.html
  python3 read_requests.py ~/claude-otel/bodies --session cf59  chỉ phiên có ID bắt đầu bằng cf59
  Cũng đọc được thư mục do llm_proxy.py ghi (có thinking).
  --name cf59="Sửa lỗi phân trang"   đặt tên cho phiên có ID bắt đầu bằng cf59
  --lines cf59="120 45"              nhập tay số dòng thêm, xóa
  --no-mask   không che chuỗi giống secret (mặc định có che, nhưng không bảo đảm che hết)
"""
import argparse, difflib, html, json, math, os, re, statistics as st, sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import codex_adapter

SECRET = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|\b(?:sk|pk|ghp|gho|glpat|xox[abp])[-_][A-Za-z0-9_\-]{16,}|\bAKIA[0-9A-Z]{16}\b"
    r"|\beyJ[\w\-]{10,}\.[\w\-]{10,}\.[\w\-]+"
    r"|(?<=Bearer )[\w\-.=]{12,}"
    r"|(?i:(?<=password=)|(?<=passwd=)|(?<=secret=)|(?<=token=)|(?<=api_key=))[^\s\"'&]{4,}", re.S)
MASK = True
CORE_PATHS = []  # ví dụ ["src/common/", "domain/"]: file có đường dẫn chứa một trong các chuỗi này là core
KINDS = {"system": "System prompt", "tools": "Mô tả tool", "reminder": "Công cụ tự chèn",
         "prompt": "Yêu cầu của người dùng", "result": "Kết quả tool", "assistant": "Câu trả lời cũ của AI"}


def esc(s):
    s = s if isinstance(s, str) else json.dumps(s, ensure_ascii=False, indent=2)
    return html.escape(SECRET.sub("[ĐÃ CHE]", s) if MASK else s)


def size(o):
    return len(o) if isinstance(o, str) else len(json.dumps(o, ensure_ascii=False))


def n(x):
    return f"{int(x or 0):,}".replace(",", ".")


def blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [{k: v for k, v in b.items() if k != "cache_control"} for b in content or []]


def norm(msg):
    return {"role": msg["role"], "content": blocks(msg["content"])}


def kind(role, b):
    if role == "assistant":
        return "assistant"
    if b.get("type") == "tool_result":
        return "result"
    if role == "system" or b.get("text", "").lstrip().startswith("<system-reminder>"):
        return "reminder"
    return "prompt"


def box(title, body, cls="", opened=True, note=""):
    return (f'<details class="b {cls}"{" open" if opened else ""}><summary>{html.escape(title)}'
            f'<span class="note">{html.escape(note)}</span></summary>{body}</details>')


def pre(s):
    return f"<pre>{esc(s)}</pre>"


def show_input(name, inp):
    """Tham số tool: chuỗi nhiều dòng (code, lệnh) hiển thị nguyên dạng thay vì JSON có \\n."""
    if not isinstance(inp, dict):
        return pre(inp)
    out = []
    for k, v in inp.items():
        cls = "del" if k == "old_string" else "add" if k == "new_string" else ""
        out.append(f'<div class="arg {cls}"><b>{esc(k)}</b>{pre(v)}</div>')
    return "".join(out) or pre("(không có tham số)")


def result_text(c):
    if isinstance(c, str):
        return c
    return "\n".join(b.get("text", f"[{b.get('type')}]") for b in c or [])


def render_block(role, b, names):
    t, s = b.get("type"), size(b)
    note = f"{n(s)} ký tự"
    if t == "tool_use":
        names[b.get("id")] = b.get("name", "?")
        return box(f"AI gọi tool: {b.get('name')}", show_input(b.get("name"), b.get("input")), "tool", True, note)
    if t == "tool_result":
        err = b.get("is_error")
        txt = result_text(b.get("content"))
        return box(f"Kết quả tool {names.get(b.get('tool_use_id'), '')}{' – LỖI' if err else ''}",
                   pre(txt), "err" if err else "result", len(txt) < 1500 or bool(err), note)
    if t in ("thinking", "redacted_thinking"):
        raw = b.get("thinking") or ""
        txt = raw.replace("<REDACTED>", "")
        why = "(Claude Code che nội dung này trong log, cần dùng llm_proxy.py)" if raw else "(endpoint không trả về nội dung này)"
        return box("AI suy nghĩ", pre(txt or why), "think", bool(txt), note)
    if t == "text":
        k = kind(role, b)
        title = {"assistant": "AI trả lời", "reminder": "Công cụ tự chèn", "prompt": "Người dùng"}[k]
        return box(title, pre(b["text"]), k, k != "reminder", note)
    return box(f"Khối {t}", pre(b), "", False, note)


def composition(req):
    c = dict.fromkeys(KINDS, 0)
    c["system"] = sum(size(b.get("text", "")) for b in blocks(req.get("system")))
    c["tools"] = size(req.get("tools") or [])
    for m in req.get("messages", []):
        for b in blocks(m["content"]):
            c[kind(m["role"], b)] += size(b)
    return c


def bar(c):
    tot = sum(c.values()) or 1
    segs = "".join(f'<i class="s-{k}" style="width:{100 * v / tot:.2f}%"></i>' for k, v in c.items() if v)
    leg = "".join(f'<span><i class="s-{k}"></i>{KINDS[k]} <b>{100 * v / tot:.0f}%</b></span>' for k, v in c.items() if v)
    return f'<div class="bar">{segs}</div><div class="leg">{leg}</div>'


JUNK = re.compile(r"<(system-reminder|ide_opened_file|ide_selection|ide_diagnostics|local-command-[a-z]+|task-notification|"
                  r"command-message|user-prompt-submit-hook)>.*?</\1>|\[Request interrupted by user[^\]]*\]", re.S)
AUTO = ("This session is being continued from a previous", "CRITICAL: Respond with TEXT ONLY", "Your task is to create a detailed summary",
        "[SUGGESTION MODE", "<tools-used-before-summary>")


def clean(text):
    """Phần người dùng thật sự gõ, bỏ ngữ cảnh do IDE và Claude Code chèn."""
    text = JUNK.sub("", text).strip()
    if text.startswith(AUTO):
        return ""
    cmd = re.search(r"<command-name>(.*?)</command-name>", text, re.S)
    if cmd:
        arg = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
        return f"{cmd[1].strip()} {arg[1].strip() if arg else ''}".strip()
    return text


def tail(req):
    """Các khối nằm sau câu trả lời cuối cùng của AI trong lịch sử, tức phần mới gửi lên."""
    out = []
    for m in reversed(req.get("messages", [])):
        if m["role"] == "assistant":
            break
        out = [(m["role"], b) for b in blocks(m["content"])] + out
    return out


def prompts(req, only_tail=True):
    src = tail(req) if only_tail else [(m["role"], b) for m in req.get("messages", []) for b in blocks(m["content"])]
    return [t for r, b in src if b.get("type") == "text" and kind(r, b) == "prompt" for t in [clean(b["text"])] if t]


def roles(reqs):
    """main: hội thoại chính; sub: subagent; bg: request nền (đặt tên phiên, gợi ý, tóm tắt...)."""
    agent_prompts, out = set(), []
    for _, _, _, res, _ in reqs:
        for b in blocks((res or {}).get("content")):
            if b.get("type") == "tool_use" and b.get("name") in ("Agent", "Task") and isinstance(b.get("input"), dict):
                agent_prompts.add(str(b["input"].get("prompt", "")).strip())
    for _, _, req, _, meta in reqs:
        sysm = "".join(b.get("text", "")[:300] for b in blocks(req.get("system"))[:2])
        raw = [b["text"].lstrip() for r, b in tail(req) if b.get("type") == "text" and kind(r, b) == "prompt"]
        first = prompts(req, False)[:1]
        if "background" in meta:  # Codex báo rõ loại request
            quiet = meta["background"]
        else:
            quiet = not req.get("tools") or any(t.startswith(("[SUGGESTION MODE", AUTO[1], AUTO[2])) for t in raw)
        if quiet:
            out.append("bg")
        elif meta.get("agent") or "cc_is_subagent=true" in sysm or (first and first[0] in agent_prompts):
            out.append("sub")
        else:
            out.append("main")
    return out


def ai_title(reqs):
    """Tên phiên do chính Claude Code sinh ra bằng một request nền; lấy tên mới nhất."""
    title = ""
    for _, _, req, res, _ in reqs:
        schema = ((req.get("output_config") or {}).get("format") or {}).get("schema") or {}
        if req.get("tools") or not res:
            continue
        if "title" not in (schema.get("properties") or {}) and "naming a coding session" not in str(req.get("system"))[:3000]:
            continue
        text = "".join(b.get("text", "") for b in blocks(res.get("content")))
        m = re.search(r"\{.*\}", text, re.S)
        try:
            t = json.loads(m[0]).get("title") if m else None
        except (ValueError, AttributeError):
            t = None
        title = str(t).strip() if t else title
    return title


def title_of(reqs, name=None):
    """Thứ tự ưu tiên: tên đặt tay, tên Claude Code tự đặt, câu yêu cầu đầu tiên."""
    if name:
        return name
    t = ai_title(reqs)
    if t:
        return t
    for (_, _, req, _, _), role in zip(reqs, roles(reqs)):
        if role == "main":
            p = prompts(req, False)
            if p:
                return p[0]
    return "(chưa có yêu cầu)"


def load_names(d):
    try:
        x = json.loads((Path(d) / "names.json").read_text(encoding="utf-8"))
        return x if isinstance(x, dict) else {}
    except (OSError, ValueError):
        return {}


def save_name(d, sid, name):
    """Đặt tên phiên; tên rỗng nghĩa là quay về tên tự động."""
    x = load_names(d)
    name = " ".join(str(name).split())[:120]
    if name:
        x[sid] = name
    else:
        x.pop(sid, None)
    tmp = Path(d) / "names.json.tmp"
    tmp.write_text(json.dumps(x, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, Path(d) / "names.json")


TRASH = "da-xoa"


def _move(src, dst, metas, entries):
    """Chuyển file log của các request từ thư mục src sang dst, kèm dòng index tương ứng."""
    dst.mkdir(exist_ok=True)
    for m in metas:
        rid = Path(m["request_file"]).name.removesuffix(".request.json")
        for name in {f"{rid}.request.json", f"{rid}.error.txt", Path(m.get("response_file") or f"{rid}.response.json").name}:
            if (src / name).is_file():
                os.replace(src / name, dst / name)
    if entries:
        with open(dst / "index.jsonl", "a", encoding="utf-8") as f:
            f.writelines(entries)


def _split_index(d, sids):
    """Tách index.jsonl thành (dòng của các phiên trong sids, các dòng còn lại)."""
    hit, rest = [], []
    p = d / "index.jsonl"
    for line in p.read_text(encoding="utf-8").splitlines(True) if p.exists() else []:
        try:
            (hit if json.loads(line).get("session_id") in sids else rest).append(line)
        except ValueError:
            rest.append(line)
    return hit, rest


def _write_index(d, rows):
    tmp = d / "index.jsonl.tmp"
    tmp.write_text("".join(rows), encoding="utf-8")
    os.replace(tmp, d / "index.jsonl")


def delete_sessions(d, sessions, sids):
    """Chuyển các phiên vào thùng rác. Người gọi phải giữ khóa ghi index. sessions là kết quả của load()."""
    d, sids = Path(d), [s for s in sids if s in sessions]
    if not sids:
        return 0
    hit, rest = _split_index(d, set(sids))
    metas = [r[4] for s in sids for r in sessions[s]] + [json.loads(x) for x in hit]
    _move(d, d / TRASH, metas, hit)
    _write_index(d, rest)
    return len(sids)


def trash_info(d):
    t = Path(d) / TRASH
    return len(load(t)) if t.is_dir() else 0


def restore_trash(d):
    d = Path(d)
    if not (d / TRASH).is_dir():
        return
    gone = load(d / TRASH)
    hit, rest = _split_index(d / TRASH, set(gone))
    _move(d / TRASH, d, [r[4] for v in gone.values() for r in v], hit)
    _write_index(d / TRASH, rest)


def empty_trash(d):
    """Xóa vĩnh viễn các phiên trong thùng rác, kèm tên và số dòng đã nhập tay của chúng."""
    d, t = Path(d), Path(d) / TRASH
    if not t.is_dir():
        return
    gone = set(load(t)) - set(load(d))
    for p in t.iterdir():  # chỉ xóa file log do chương trình tạo ra
        if p.name in ("index.jsonl", "index.jsonl.tmp") or p.name.endswith((".request.json", ".response.json", ".error.txt")):
            p.unlink()
    for name in ("names.json", "lines.json"):
        try:
            x = json.loads((d / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        tmp = d / (name + ".tmp")
        tmp.write_text(json.dumps({k: v for k, v in x.items() if k not in gone}, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, d / name)


def load_lines(d):
    """Số dòng code nhập tay: {mã phiên: [thêm, xóa, core thêm, core xóa]}"""
    try:
        x = json.loads((Path(d) / "lines.json").read_text(encoding="utf-8"))
        return {k: tuple(v) for k, v in x.items()} if isinstance(x, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def parse_lines(text):
    """Nhận "120 45", "120 45 30 10" (hai số sau là core) hoặc nguyên dòng git diff --shortstat. Rỗng: None."""
    text = str(text).strip()
    if not text:
        return None
    if "changed" in text:
        a, r = (re.search(rf"(\d+) {w}", text) for w in ("insertion", "deletion"))
        return int(a[1]) if a else 0, int(r[1]) if r else 0, 0, 0
    if not re.fullmatch(r"[\d\s,;+\-−/]+", text):
        raise ValueError("Không hiểu số dòng code")
    v = [int(x) for x in re.findall(r"\d+", text)]
    if len(v) not in (2, 4):
        raise ValueError("Cần 2 hoặc 4 số")
    return tuple(v + [0, 0])[:4]


def save_lines(d, sid, text):
    """Lưu số dòng nhập tay; chuỗi rỗng nghĩa là quay về số tự động."""
    v, x = parse_lines(text), load_lines(d)
    if v:
        x[sid] = v
    else:
        x.pop(sid, None)
    tmp = Path(d) / "lines.json.tmp"
    tmp.write_text(json.dumps(x, indent=1), encoding="utf-8")
    os.replace(tmp, Path(d) / "lines.json")


def epoch(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()


def union(iv):
    """Tổng thời gian của các khoảng, phần chồng nhau (subagent chạy song song) chỉ tính một lần."""
    tot, end = 0.0, None
    for a, b in sorted(iv):
        if end is None or a > end:
            tot, end = tot + b - a, b
        elif b > end:
            tot, end = tot + b - end, b
    return tot


def line_diff(old, new):
    add = rem = 0
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines()).get_opcodes():
        if op != "equal":
            add, rem = add + j2 - j1, rem + i2 - i1
    return add, rem


SHELL_WRITE = re.compile(r"sed -i|perl -[a-z]*i|\btee\s+(?!/dev)|\b(?:cat|echo|printf)\b[^|;&>]*>{1,2}\s*(?![&\s>]|/dev/null)|write_text|writeFile"
                         r"|open\([^)]*['\"][wa]|Set-Content|Out-File|git apply")


def is_core(path):
    return any(c.replace("\\", "/") in path for c in CORE_PATHS)


def edits_of(reqs):
    """[(chỉ số request, file, thêm, xóa)] từ các lần sửa file thành công bằng Edit/Write."""
    results = {}
    for _, _, req, _, _ in reqs:
        for m in req.get("messages", []):
            for b in blocks(m["content"]):
                if b.get("type") == "tool_result":
                    results.setdefault(b.get("tool_use_id"), (bool(b.get("is_error")), b.get("content")))
    state, out, seen = {}, [], set()
    for i, (_, _, _, res, _) in enumerate(reqs):
        for b in blocks((res or {}).get("content")):
            inp = b.get("input")
            if b.get("type") != "tool_use" or b.get("id") in seen or not isinstance(inp, dict):
                continue
            seen.add(b.get("id"))
            err, text = results.get(b.get("id"), (True, ""))
            patch = codex_adapter.find_patch(inp)
            if patch and not err:
                out += [(i, p, a, r) for p, a, r in codex_adapter.patch_edits(patch)]
                continue
            path = str(inp.get("file_path") or inp.get("notebook_path") or "").replace("\\", "/")
            if err or not path:
                continue
            name, add, rem = b.get("name"), 0, 0
            if name == "Read":
                if not inp.get("offset") and not inp.get("limit"):
                    ls = re.findall(r"^[ ]*\d+[\t→](.*)$", result_text(text), re.M)
                    if ls:
                        state[path] = "\n".join(ls)
                continue
            if name in ("Edit", "MultiEdit"):
                for e in inp.get("edits") or [inp]:
                    old, new, cur = str(e.get("old_string", "")), str(e.get("new_string", "")), state.get(path)
                    times = cur.count(old) if cur and old and e.get("replace_all") else 1
                    a, r = line_diff(old, new)
                    add, rem = add + a * max(1, times), rem + r * max(1, times)
                    if cur is not None and old and old in cur:
                        state[path] = cur.replace(old, new, -1 if e.get("replace_all") else 1)
            elif name == "Write":
                new = str(inp.get("content", ""))
                add, rem = line_diff(state.get(path, ""), new)
                state[path] = new
            elif name == "NotebookEdit":
                add = len(str(inp.get("new_source", "")).splitlines())
            else:
                continue
            out.append((i, path, add, rem))
    return out


def turns_of(reqs, edits):
    """Mỗi yêu cầu của người dùng: từ lúc gửi tới lúc AI trả lời xong (không tính thời gian nghỉ giữa hai yêu cầu)."""
    T, cur = [], None
    for i, ((ts, _, req, res, meta), role) in enumerate(zip(reqs, roles(reqs))):
        if role == "bg":
            continue
        start = epoch(ts)
        end = start + (meta.get("duration_ms") or 0) / 1000
        if role == "main":
            tl, p = tail(req), prompts(req)
            cont = any(b.get("type") == "tool_result" for _, b in tl) and not any("[Request interrupted" in str(b.get("text")) for _, b in tl)
            key = (len(req.get("messages", [])), p[-1] if p else "")
            turn = meta.get("turn")  # Codex gửi kèm mã lượt nên không phải suy đoán
            new = turn != cur["turn"] if turn and cur else p and not cont and (cur is None or key != cur["key"])
            if new or cur is None:
                p = p or prompts(req, False)
                cur = dict(turn=turn, key=key, text=p[-1] if p else "(tiếp tục phiên trước)", first=i, start=start, end=end, iv=[], n=0, inp=0, out=0,
                           byfile={}, model=str((res or {}).get("model") or req.get("model")))
                T.append(cur)
            cur["status"] = "Lỗi" if res is None else "Xong" if res.get("stop_reason") in ("end_turn", "stop_sequence") else "Chưa xong"
        if cur is None:
            continue
        cur["end"] = max(cur["end"], end)
        cur["iv"].append((start, end))
        a, c, o = usage(res)
        cur["n"], cur["inp"], cur["out"], cur["last"] = cur["n"] + 1, cur["inp"] + a + c, cur["out"] + o, i
    for i, path, add, rem in edits:
        t = next((t for t in reversed(T) if t["first"] <= i), None)
        if t:
            f = t["byfile"].setdefault(path, [0, 0, 0])
            f[0], f[1], f[2] = f[0] + 1, f[1] + add, f[2] + rem
    for t in T:
        fs = t["byfile"].items()
        t["add"], t["rem"] = sum(f[1] for _, f in fs), sum(f[2] for _, f in fs)
        t["cadd"], t["crem"] = sum(f[1] for p, f in fs if is_core(p)), sum(f[2] for p, f in fs if is_core(p))
        t["total"], t["llm"] = t["end"] - t["start"], union(t["iv"])
    return T


def dur(s):
    s = int(round(s))
    return f"{s} giây" if s < 60 else f"{s // 60} phút {s % 60:02d} giây" if s < 3600 else f"{s // 3600} giờ {s % 3600 // 60:02d} phút"


def pm(a, r):
    return f'<span class="pm"><b class="plus">+{n(a)}</b> <b class="minus">−{n(r)}</b></span>'


def load(d, cache=None):
    """Ghép request với response theo index.jsonl; request không có trong index là request lỗi/bị hủy."""
    sessions, used = defaultdict(list), set()
    cache = {} if cache is None else cache  # file log không đổi sau khi ghi, nên chỉ cần đọc một lần

    def read(name):
        name = Path(name).name
        if name not in cache:
            x = json.loads((d / name).read_text(encoding="utf-8"))
            if codex_adapter.is_codex(x):
                x = codex_adapter.request(x)
            elif x.get("object") == "response":
                x = codex_adapter.response(x)
            cache[name] = x
        return cache[name]

    idx = d / "index.jsonl"
    for line in idx.read_text(encoding="utf-8").splitlines() if idx.exists() else []:
        try:
            e = json.loads(line)
            req = read(e["request_file"])
            res = read(e["response_file"]) if e["response_file"] else None
            if res is None:
                err = d / Path(e["request_file"]).name.replace(".request.json", ".error.txt")
                if err.name not in cache:  # bản proxy cũ có thể đã ghi nhầm response tốt thành lỗi
                    old = codex_adapter.salvage(err) if e.get("status") == 200 else None
                    text = err.read_bytes()[:3000].decode("utf-8", "replace") if err.exists() and not old else ""
                    cache[err.name] = (codex_adapter.response(old) if old else None, text)
                res, e["error"] = cache[err.name]
        except (ValueError, KeyError, OSError):
            continue
        used.add(Path(e["request_file"]).name)
        sessions[e["session_id"]].append((e["timestamp"], e.get("query_source", ""), req, res, e))
    for f in d.glob("*.request.json"):
        if f.name in used:
            continue
        try:
            req = read(f.name)
            sid = json.loads(req.get("metadata", {}).get("user_id", "{}")).get("session_id", "khong-ro-phien")
        except (ValueError, OSError, AttributeError):
            continue
        ts = datetime.fromtimestamp(f.stat().st_mtime, timezone.utc).isoformat()
        sessions[sid].append((ts, "", req, None, {"request_file": f.name}))
    return {k: sorted(v, key=lambda x: x[0]) for k, v in sessions.items()}


def local(ts):
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%d/%m %H:%M:%S")


def compact(x):
    for d, u in ((1e9, " tỷ"), (1e6, " tr"), (1e3, "K")):
        if abs(x) >= d:
            return f"{x / d:.1f}".rstrip("0").rstrip(".").replace(".", ",") + u
    return n(x)


def pct(a, b):
    return 100 * a / b if b else 0


def usage(res):
    u = (res or {}).get("usage") or {}
    return ((u.get("input_tokens") or 0) + (u.get("cache_creation_input_tokens") or 0),
            u.get("cache_read_input_tokens") or 0, u.get("output_tokens") or 0)


def collect(reqs, manual=None):
    """Số liệu tổng hợp của một phiên; cộng được nhiều phiên bằng merge()."""
    s = dict(sessions=1, requests=len(reqs), failed=0, new=0, cache=0, out=0, cut=0, think=0, hidden=0,
             comp=Counter(), dur=[], ttft=[], calls={}, results={}, declared={}, models=defaultdict(Counter))
    for _, _, req, res, meta in reqs:
        i, c, o = usage(res)
        m = s["models"][str((res or {}).get("model") or req.get("model"))]
        blk = blocks((res or {}).get("content"))
        think = sum(len(b.get("thinking") or "") for b in blk if b.get("type") == "thinking" and b.get("thinking") != "<REDACTED>")
        s["hidden"] += any(b.get("type") == "thinking" and b.get("thinking") in ("", None, "<REDACTED>") for b in blk)
        for k, v in (("new", i), ("cache", c), ("out", o), ("think", think), ("failed", res is None)):
            s[k] += v
            m[k] += v
        m["requests"] += 1
        s["cut"] += (res or {}).get("stop_reason") == "max_tokens"
        s["comp"].update(composition(req))
        for k, f in (("dur", "duration_ms"), ("ttft", "ttft_ms")):
            if res and meta.get(f):
                s[k].append(meta[f] / 1000)
        for t in req.get("tools") or []:
            s["declared"].setdefault(t.get("name", "?"), []).append(size(t))
        for msg in req.get("messages", []) + [{"role": "assistant", "content": blk}]:
            for b in blocks(msg["content"]):
                if b.get("type") == "tool_use":
                    s["calls"][b.get("id")] = (b.get("name", "?"), json.dumps(b.get("input"), sort_keys=True))
                elif b.get("type") == "tool_result":
                    s["results"][b.get("tool_use_id")] = bool(b.get("is_error"))
    ed = edits_of(reqs)
    s["turns"] = turns_of(reqs, ed)
    s["files"] = {}
    for t in s["turns"]:
        for path, (k, a, r) in t["byfile"].items():
            f = s["files"].setdefault(path, [0, 0, 0])
            f[0], f[1], f[2] = f[0] + 1, f[1] + a, f[2] + r
    s["shell"] = sum(
        bool(SHELL_WRITE.search(v[1])) and not codex_adapter.find_patch(json.loads(v[1]) or {}) for v in s["calls"].values())
    for k, f in (("work", "total"), ("llm", "llm"), ("add", "add"), ("rem", "rem"), ("cadd", "cadd"), ("crem", "crem")):
        s[k] = sum(t[f] for t in s["turns"])
    s["manual"], s["auto"] = int(bool(manual)), (s["add"], s["rem"])
    if manual:
        keys = ("add", "rem", "cadd", "crem")
        if len(s["turns"]) == 1:
            s["turns"][0].update(zip(keys, manual))
        elif s["turns"]:  # giữ số tự động của từng yêu cầu, phần chênh lệch tính cho model chính
            m = s["models"][s["turns"][0]["model"]]
            m["add"], m["rem"] = m["add"] + manual[0] - s["add"], m["rem"] + manual[1] - s["rem"]
        s.update(zip(keys, manual))
    s["asks"], s["timed"] = len(s["turns"]), bool(s["dur"])
    for t in s["turns"]:
        s["models"][t["model"]].update(asks=1, work=t["total"], add=t["add"], rem=t["rem"])
    s["loops"] = Counter({k: v for k, v in Counter(s["calls"].values()).items() if v >= 3})
    return s


def merge(all_s):
    t = None
    for s in all_s:
        if t is None:
            t = {k: (type(v)(v) if isinstance(v, (dict, list)) and k != "models" else v) for k, v in s.items()}
            t["models"] = defaultdict(Counter, {k: Counter(v) for k, v in s["models"].items()})
            t["declared"] = {k: list(v) for k, v in s["declared"].items()}
            continue
        for k in ("sessions", "requests", "failed", "new", "cache", "out", "cut", "think", "hidden",
                  "shell", "manual", "work", "llm", "add", "rem", "cadd", "crem", "asks"):
            t[k] += s[k]
        t["timed"] = t["timed"] and s["timed"]
        for k in ("comp", "loops"):
            t[k].update(s[k])
        for k in ("dur", "ttft"):
            t[k] += s[k]
        for k in ("calls", "results"):
            t[k].update(s[k])
        for k, v in s["declared"].items():
            t["declared"].setdefault(k, []).extend(v)
        for k, v in s["models"].items():
            t["models"][k].update(v)
    return t


def tools_of(s):
    calls = Counter(v[0] for v in s["calls"].values())
    errs = Counter(s["calls"][i][0] for i, e in s["results"].items() if e and i in s["calls"])
    return calls, errs


def tiles(s, many):
    inp = s["new"] + s["cache"]
    calls, errs = tools_of(s)
    T = [("Phiên", n(s["sessions"]), "")] if many else []
    T += [("Thời gian hoàn thành" if not many else "Tổng thời gian AI làm việc", dur(s["work"]),
           f"{n(s['asks'])} yêu cầu; " + (f"LLM {dur(s['llm'])}" if s["timed"] else "ước tính, log thiếu thời gian request")),
          ("Dòng code AI sửa", pm(s["add"], s["rem"]), f"trong đó core +{n(s['cadd'])} −{n(s['crem'])}" if CORE_PATHS or s["cadd"] or s["crem"] else
           (f"{n(len(s['files']))} file, " if not many and not s["manual"] else "") + ("nhập tay" if s["manual"] == s["sessions"] else "một phần nhập tay" if s["manual"] else "tính từ lệnh sửa file"))]
    T += [("Request tới LLM", n(s["requests"]), f"{n(s['failed'])} không có response" if s["failed"] else "tất cả có response"),
          ("Token input", compact(inp), f"trung bình {compact(inp / max(1, s['requests'] - s['failed']))}/request"),
          ("Đọc từ cache", f"{pct(s['cache'], inp):.0f}%", "của token input"),
          ("Token output", compact(s["out"]), f"trung bình {compact(s['out'] / max(1, s['requests'] - s['failed']))}/request"),
          ("Tool call", n(sum(calls.values())), f"{n(sum(errs.values()))} trả về lỗi")]
    if s["dur"]:
        T.append(("Thời gian mỗi request", f"{st.median(s['dur']):.1f}s".replace(".", ","), f"trung vị; lâu nhất {max(s['dur']):.1f}s".replace(".", ",")))
    if s["ttft"]:
        T.append(("Chờ token đầu", f"{st.median(s['ttft']):.1f}s".replace(".", ","), "trung vị"))
    return '<div class="tiles">' + "".join(f'<div class="tile"><span>{a}</span><strong>{b}</strong><small>{c}</small></div>' for a, b, c in T) + "</div>"


def findings(s):
    inp, F = s["new"] + s["cache"], []
    ok = s["requests"] - s["failed"]
    calls, _ = tools_of(s)
    if s["failed"]:
        F.append(f"<b>{n(s['failed'])}/{n(s['requests'])} request không có response</b>: bị lỗi, bị hủy hoặc đang chạy.")
    if ok >= 3 and inp and s["cache"] == 0:
        F.append("<b>Không có token nào đọc từ cache.</b> Cache không hoạt động, hoặc endpoint không báo số liệu này.")
    elif ok >= 3 and pct(s["cache"], inp) < 60:
        F.append(f"<b>Chỉ {pct(s['cache'], inp):.0f}% input đọc từ cache.</b> Xem các request có dấu ⚠ để tìm chỗ mất cache.")
    unused = {k: v for k, v in s["declared"].items() if k not in calls}
    if calls and unused:
        sh = pct(sum(map(sum, unused.values())), sum(s["comp"].values()))
        if sh >= 10:
            F.append(f"<b>{len(unused)}/{len(s['declared'])} tool được khai báo nhưng chưa dùng lần nào</b>, chiếm {sh:.0f}% nội dung gửi đi (theo ký tự).")
    if s["loops"]:
        (name, _), c = s["loops"].most_common(1)[0]
        F.append(f"<b>AI gọi lặp:</b> {len(s['loops'])} lệnh giống hệt nhau được gọi từ 3 lần trở lên, nhiều nhất là {esc(name)} ({c} lần). Chạy lại test là bình thường; đọc lại cùng một file nhiều lần thì nên xem.")
    if s["shell"] and s["manual"] < s["sessions"]:
        F.append(f"<b>{n(s['shell'])} lệnh shell có vẻ đã ghi file</b> thay vì dùng công cụ sửa file, nên số dòng code tự động có thể bị thiếu. Hãy lấy số từ git và nhập tay.")
    if s["cut"]:
        F.append(f"<b>{n(s['cut'])} câu trả lời bị cắt</b> vì chạm giới hạn output (max_tokens).")
    if s["hidden"]:
        F.append(f"<b>{n(s['hidden'])} response có thinking nhưng không có nội dung.</b> Nếu log lấy từ Claude Code, hãy dùng llm_proxy.py.")
    if not F:
        return '<p class="muted">Không phát hiện dấu hiệu bất thường theo các quy tắc có sẵn.</p>'
    return '<ul class="find">' + "".join(f"<li>{x}</li>" for x in F) + "</ul>"


def legend(items):
    return '<div class="leg">' + "".join(f'<span><i class="{c}"></i>{t}</span>' for c, t in items) + "</div>"


def hbars(rows):
    """rows: (nhãn HTML, [(class, giá trị)], chữ ở đầu cột, tooltip). Thanh ngang, chung một thang đo."""
    top = max((sum(v for _, v in r[1]) for r in rows), default=0) or 1
    out = []
    for label, segs, end, tip in rows:
        parts = [f'<i class="{c}" style="flex:{v}"></i>' for c, v in segs if v]
        out.append(f'<div class="hb" tabindex="0" data-t="{html.escape(tip)}"><span class="hl">{label}</span><span class="ht">'
                   f'<span class="hv" style="width:{80 * sum(v for _, v in segs) / top:.2f}%">{"".join(parts)}</span><em>{end}</em></span></div>')
    return '<div class="hbars">' + "".join(out) + "</div>"


def cols(rows):
    """rows: (số request, [(class, giá trị)], tooltip). Cột đứng theo thứ tự request."""
    top = max((sum(v for _, v in r[1]) for r in rows), default=0)
    if not top:
        return '<p class="muted">Chưa có số liệu.</p>'
    raw = top / 4
    mag = 10 ** math.floor(math.log10(raw))
    step = next((k * mag for k in (1, 2, 2.5, 5, 10) if k * mag >= raw), 10 * mag)
    ymax = step * math.ceil(top / step)
    grid = "".join(f'<u style="bottom:{100 * k * step / ymax:.2f}%"><b>{compact(k * step)}</b></u>' for k in range(int(ymax / step + .5) + 1))
    every = max(1, math.ceil(len(rows) / 12))
    bars = "".join(f'<a href="#r{i}" data-t="{html.escape(tip)}" aria-label="{html.escape(tip)}"><span style="height:{100 * sum(v for _, v in segs) / ymax:.2f}%">'
                   + "".join(f'<i class="{c}" style="flex:{v}"></i>' for c, v in reversed(segs) if v)
                   + f'</span><small>{i if (i - 1) % every == 0 else ""}</small></a>' for i, segs, tip in rows)
    return f'<div class="scroll"><div class="cols" style="min-width:{len(rows) * 7 + 60}px"><div class="grid">{grid}</div><div class="cb">{bars}</div></div></div>'


def card(title, sub, body, wide=False):
    return f'<div class="card{" wide" if wide else ""}"><h3>{title}</h3><p class="muted">{sub}</p>{body}</div>'


def comp_card(comp):
    tot = sum(comp.values()) or 1
    return card("Nội dung gửi tới LLM gồm những gì", "Tỷ lệ theo số ký tự, cộng dồn mọi request",
                hbars([(KINDS[k], [("s-" + k, v)], f"{100 * v / tot:.0f}%" if v / tot >= .01 or not v else "&lt;1%", f"{KINDS[k]}: {n(v)} ký tự") for k, v in sorted(comp.items(), key=lambda x: -x[1])]))


def tool_card(s):
    calls, errs = tools_of(s)
    if not calls:
        return card("Tool AI đã gọi", "Số lần gọi", '<p class="muted">AI chưa gọi tool nào.</p>')
    top = calls.most_common(10)
    rows = [(esc(k), [("c1", v - errs[k]), ("ce", errs[k])], n(v), f"{k}: {v} lần gọi, {errs[k]} lỗi") for k, v in top]
    return card("Tool AI đã gọi", "Số lần gọi" + (f", 10 tool nhiều nhất trong {len(calls)}" if len(calls) > 10 else ""),
                legend([("c1", "Không lỗi"), ("ce", "✕ Trả về lỗi")]) + hbars(rows))


def manage_bar(trash):
    bin_ = (f'<p class="muted">Thùng rác có {trash} phiên. <button class="mg" data-act="restore">Khôi phục tất cả</button> '
            '<button class="mg" data-act="purge">Xóa vĩnh viễn</button></p>') if trash else ""
    return ('<p>Đã chọn <b id="pkn">0</b> phiên. <button class="mg" data-act="keep" disabled>Chỉ giữ phiên đã chọn</button> '
            '<button class="mg" data-act="delete" disabled>Xóa phiên đã chọn</button></p>'
            '<p>Xuất để phân tích: <button class="ex" data-content="0">Xuất số liệu</button> <button class="ex" data-content="1">Xuất kèm nội dung</button> '
            '<span class="muted">Xuất các phiên đã chọn; không chọn phiên nào thì xuất tất cả.</span></p>' + bin_)


def lines_btn(sid, s):
    cur = f"{s['add']} {s['rem']}" + (f" {s['cadd']} {s['crem']}" if s["cadd"] or s["crem"] else "")
    note = f'<span class="muted">Số tự động: +{n(s["auto"][0])} −{n(s["auto"][1])}</span>' if s["manual"] else ""
    return f'<p><button class="ln" data-sid="{html.escape(sid)}" data-cur="{cur}">Nhập số dòng code</button> {note}</p>'


def rename_btn(sid, title):
    return f' <button class="rn" data-sid="{html.escape(sid)}" data-name="{esc(title[:120])}">Đổi tên</button>'


def session_report(reqs, s, extra=""):
    a, b, d = [], [], []
    for i, (_, _, req, res, meta) in enumerate(reqs, 1):
        nw, ca, o = usage(res)
        a.append((i, [("c1", nw), ("c2", ca)], f"Request #{i}: {n(nw)} token mới, {n(ca)} từ cache" + ("" if res else " (không có response)")))
        b.append((i, [("c1", o)], f"Request #{i}: {n(o)} token output"))
        t = (meta.get("duration_ms") or 0) / 1000 if res else 0
        d.append((i, [("c1", t)], f"Request #{i}: {t:.1f} giây".replace(".", ",")))
    out = card("Token input theo từng request", "Bấm vào cột để tới request đó", legend([("c1", "Input mới"), ("c2", "Đọc từ cache")]) + cols(a), True)
    out += card("Token output theo từng request", "Gồm cả token suy nghĩ nếu endpoint có tính", cols(b), not s["dur"] or len(reqs) > 50)
    if s["dur"]:
        out += card("Thời gian từng request (giây)", "Từ lúc gửi tới lúc nhận xong", cols(d), len(reqs) > 50)
    rows = "".join(f'<tr><td>{k}</td><td><a href="#r{t["first"] + 1}">{esc(t["text"][:140])}</a></td><td>{t["status"]}</td><td>{dur(t["total"])}</td>'
                   f'<td>{dur(t["llm"])}</td><td>{dur(max(0, t["total"] - t["llm"]))}</td><td>{t["n"]}</td><td>{pm(t["add"], t["rem"])}</td>'
                   + (f'<td>{pm(t["cadd"], t["crem"])}</td>' if CORE_PATHS else "") + f'<td>{compact(t["inp"])}</td></tr>' for k, t in enumerate(s["turns"], 1))
    ask = ('<h2>Từng yêu cầu trong phiên</h2><p class="muted">Tính từ lúc bạn gửi tới lúc AI trả lời xong, không tính thời gian nghỉ giữa hai yêu cầu.</p>'
           '<div class="scroll"><table class="ask"><tr><th>#</th><th>Yêu cầu</th><th>Trạng thái</th><th>Tổng thời gian</th><th>LLM xử lý</th><th>Chạy tool, chờ duyệt</th><th>Request</th><th>Dòng code</th>'
           + ("<th>Core</th>" if CORE_PATHS else "") + f"<th>Token input</th></tr>{rows}</table></div>")
    if s["files"]:
        fr = "".join(f'<tr><td>{esc(p)}{" <b>(core)</b>" if is_core(p) else ""}</td><td>{f[0]}</td><td>{pm(f[1], f[2])}</td></tr>'
                     for p, f in sorted(s["files"].items(), key=lambda x: -(x[1][1] + x[1][2])))
        ask += box(f"{len(s['files'])} file AI đã sửa", f'<div class="scroll"><table class="num"><tr><th>File</th><th>Số yêu cầu đã sửa</th><th>Dòng code</th></tr>{fr}</table></div>', "", len(s["files"]) <= 12)
    return tiles(s, False) + extra + ask + "<h2>Điểm cần chú ý</h2>" + findings(s) + '<div class="cards">' + out + comp_card(s["comp"]) + tool_card(s) + "</div>"


def overview(S, info):
    """S: {sid: số liệu}; info: {sid: (tên file, tiêu đề đã escape)}"""
    t = merge(S.values())
    big = sorted(S.items(), key=lambda x: -(x[1]["new"] + x[1]["cache"]))[:10]
    rows = [(f'<a href="{info[k][0]}">{info[k][1]}</a>', [("c1", s["new"]), ("c2", s["cache"])], compact(s["new"] + s["cache"]),
             html.unescape(info[k][1]) + f": {n(s['new'])} token mới, {n(s['cache'])} từ cache, {s['requests']} request") for k, s in big]
    m = "".join(f"<tr><td>{esc(k)}</td><td>{n(c['requests'])}</td><td>{n(c['failed'])}</td><td>{n(c['new'] + c['cache'])}</td>"
                f"<td>{pct(c['cache'], c['new'] + c['cache']):.0f}%</td><td>{n(c['out'])}</td><td>{n(c['asks'])}</td><td>{dur(c['work'] / c['asks']) if c['asks'] else '–'}</td><td>{pm(c['add'], c['rem'])}</td></tr>"
                for k, c in sorted(t["models"].items(), key=lambda x: -x[1]["requests"]))
    return (tiles(t, True) + "<h2>Điểm cần chú ý</h2>" + findings(t) + '<div class="cards">'
            + card("Phiên dùng nhiều token input nhất", f"Tối đa 10 phiên, trong tổng số {len(S)}", legend([("c1", "Input mới"), ("c2", "Đọc từ cache")]) + hbars(rows), True)
            + comp_card(t["comp"]) + tool_card(t) + "</div>"
            + '<h2>Theo model</h2><div class="scroll"><table class="num"><tr><th>Model</th><th>Request</th><th>Không response</th><th>Token input</th><th>Từ cache</th><th>Token output</th><th>Yêu cầu</th><th>Thời gian TB/yêu cầu</th><th>Dòng code</th></tr>'
            + m + "</table></div>")


def render_session(sid, reqs, stats, name=None, live=False):
    out, hist, names, toc = [], [], {}, []
    role, title = roles(reqs), title_of(reqs, name)
    tag = {"main": "", "sub": "Subagent: ", "bg": "Chạy nền: "}
    for i, (ts, src, req, res, meta) in enumerate(reqs, 1):
        msgs = [norm(m) for m in req.get("messages", [])]
        sysm, tools = blocks(req.get("system")), req.get("tools") or []
        # request trước có phần lịch sử chung dài nhất (tách được subagent chạy xen kẽ)
        best, common = None, 0
        for h in reversed(hist):
            k = 0
            while k < min(len(h["msgs"]), len(msgs)) and h["msgs"][k] == msgs[k]:
                k += 1
            if k > common:
                best, common = h, k
        new_in, cached, outp = usage(res)
        warn = []
        if res is None:
            warn.append("Không có response: " + (f"endpoint trả HTTP {meta['status']}." if meta.get("status") else "request bị lỗi, bị hủy hoặc đang chạy."))
        if best and common < len(best["msgs"]):
            warn.append(f"Lịch sử bị viết lại từ message {common + 1}: phần sau đó không dùng lại được cache.")
        if best and best["sys"] != sysm:
            warn.append("System prompt khác request trước: có thể làm mất cache.")
        if best and best["tools"] != tools:
            warn.append("Danh sách tool khác request trước: có thể làm mất cache.")
        if (res or {}).get("stop_reason") == "max_tokens":
            warn.append("AI bị cắt vì chạm giới hạn output (max_tokens).")
        body = []
        if best is None:
            body.append(box("System prompt", "".join(pre(b.get("text", "")) for b in sysm), "sys", False,
                            f"{n(sum(size(b.get('text', '')) for b in sysm))} ký tự"))
            tl = "".join(box(t.get("name", "?"), pre(t.get("description", "")) + pre(t.get("input_schema", {})), "", False,
                             f"{n(size(t))} ký tự") for t in sorted(tools, key=size, reverse=True))
            body.append(box(f"{len(tools)} tool được khai báo", tl, "sys", False, f"{n(size(tools))} ký tự"))
        elif common:
            body.append(f'<p class="muted">Gửi lại {common} message cũ (đã hiện ở request #{best["i"]}). Bên dưới chỉ là phần mới.</p>')
        for j, m in enumerate(msgs[common:]):
            if j == 0 and best and best["res"] and m["role"] == "assistant":
                continue  # chính là câu trả lời đã hiện ở request trước
            body += [render_block(m["role"], b, names) for b in m["content"]]
        answer = [render_block("assistant", b, names) for b in blocks((res or {}).get("content"))]
        if res is None and meta.get("error"):
            answer = [box("Nội dung lỗi", pre(meta["error"]), "err")]
        used_tools = [b["name"] for b in blocks((res or {}).get("content")) if b.get("type") == "tool_use"]
        act = "gọi " + ", ".join(used_tools) if used_tools else "trả lời" if res else "không có response"
        cfg = {"max_tokens": req.get("max_tokens"), "effort": (req.get("output_config") or {}).get("effort"),
               "thinking": (req.get("thinking") or {}).get("type"), "nguồn": src,
               "thời gian": f"{meta['duration_ms'] / 1000:.1f}s" if meta.get("duration_ms") else None}
        toc.append(f'<tr class="{"bad" if warn else ""}"><td><a href="#r{i}">#{i}</a></td><td>{local(ts)}</td><td>{tag[role[i - 1]]}{esc(act)}</td>'
                   f"<td>{n(new_in)}</td><td>{n(cached)}</td><td>{n(outp)}</td></tr>")
        out.append(f'<section id="r{i}"><h2>Request #{i} <small>{local(ts)} · {esc(str(req.get("model")))}</small></h2>'
                   f'<p class="stat"><b>{n(new_in)}</b> token input mới · <b>{n(cached)}</b> từ cache · <b>{n(outp)}</b> output'
                   f' <span class="muted">({esc(", ".join(f"{k}: {v}" for k, v in cfg.items() if v))})</span></p>'
                   + "".join(f'<p class="warn">{html.escape(w)}</p>' for w in warn) + bar(composition(req))
                   + '<h3>Gửi tới LLM</h3>' + "".join(body) + '<h3>LLM trả về</h3>'
                   + ("".join(answer) or '<p class="muted">(trống)</p>') + "</section>")
        hist.append(dict(i=i, res=res, msgs=msgs, sys=sysm, tools=tools))
    head = (f'<p><a href="index.html">← Báo cáo tổng quan</a></p><h1>{esc(title[:160])}{rename_btn(sid, title) if live else ""}</h1>'
            f'<p class="muted">Phiên {html.escape(sid)} · {esc(str(reqs[0][2].get("model")))}</p>' + session_report(reqs, stats, lines_btn(sid, stats) if live else "")
            + '<h2>Chi tiết từng request</h2>'
            '<p><button onclick="t(true)">Mở tất cả</button> <button onclick="t(false)">Thu gọn tất cả</button></p>'
            '<div class="scroll"><table><tr><th>#</th><th>Lúc</th><th>LLM làm gì</th><th>Input mới</th><th>Từ cache</th><th>Output</th></tr>'
            + "".join(toc) + "</table></div>")
    return head + "".join(out)


PAGE = """<!doctype html><html lang="vi"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>@@TITLE@@</title><style>
:root{color-scheme:light dark;--bg:#fff;--fg:#1d2430;--mu:#5d6878;--ln:#d9dee6;--pn:#f5f7fa;--warn:#8a4b00;--wb:#fff3df}
@media(prefers-color-scheme:dark){:root{--bg:#191919;--fg:#e8eaed;--mu:#9aa5b4;--ln:#323a47;--pn:#22252b;--warn:#ffc46b;--wb:#3a2a10}}
body{font:15px/1.55 system-ui,sans-serif;background:var(--bg);color:var(--fg);max-width:1000px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:8px 0;overflow-wrap:anywhere}h2{font-size:19px;margin:0 0 6px}h3{font-size:15px;margin:20px 0 6px}small,.muted,.note{color:var(--mu);font-weight:400}
section{border-top:2px solid var(--ln);margin-top:36px;padding-top:20px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%}td,th{padding:6px 10px;border-bottom:1px solid var(--ln);text-align:left}
td:nth-child(n+4),th:nth-child(n+4){text-align:right;font-variant-numeric:tabular-nums}.bad td:first-child::after{content:" ⚠";color:var(--warn)}
.b{border:1px solid var(--ln);border-radius:6px;margin:8px 0;background:var(--pn)}summary{cursor:pointer;padding:7px 12px;font-weight:600}
.note{float:right;font-size:13px}pre{margin:0;padding:10px 12px;white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.5 ui-monospace,Consolas,monospace;border-top:1px solid var(--ln);max-height:520px;overflow-y:auto}
.b .b{margin:8px}.arg b{display:block;padding:6px 12px 2px;font-size:13px;color:var(--mu)}.arg pre{border:0;padding-top:0}
.del pre{color:#b3261e}.add pre{color:#1a7f37}.prompt summary{color:#1f5fbf}.assistant summary{color:#1a7f37}.tool summary{color:#7a3fb8}.err summary{color:#b3261e}
@media(prefers-color-scheme:dark){.del pre,.err summary{color:#ff9a92}.add pre,.assistant summary{color:#7ddb94}.prompt summary{color:#8fbaff}.tool summary{color:#cfa6ff}}
.warn{background:var(--wb);color:var(--warn);padding:6px 12px;border-radius:6px;margin:6px 0}
.bar{display:flex;height:12px;border-radius:4px;overflow:hidden;margin-top:12px}.leg{display:flex;flex-wrap:wrap;gap:4px 16px;font-size:13px;margin-top:6px}.leg i{display:inline-block;width:10px;height:10px;border-radius:2px;margin-right:5px}
.s-system,.c1{background:var(--s1)}.s-tools,.c2{background:var(--s2)}.s-reminder{background:var(--s3)}.s-prompt{background:var(--s4)}.s-result{background:var(--s5)}.s-assistant{background:var(--s6)}.ce{background:#dc3c3d}
:root{--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--s5:#ee7fac;--s6:#008a17}
@media(prefers-color-scheme:dark){:root{--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;--s5:#e24d8b;--s6:#0aac23}a{color:#8fbaff}}
.bar{gap:2px}body>h2{margin:32px 0 8px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin:20px 0}
.tile{border:1px solid var(--ln);border-radius:8px;padding:12px 14px;display:flex;flex-direction:column}.tile>span{font-size:13px;color:var(--mu)}.tile strong{font-size:26px;font-weight:600;line-height:1.3}.tile small{font-size:12.5px}
.find{margin:0;padding-left:20px}.find li{margin:5px 0}
.cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px;margin:24px 0}.card{border:1px solid var(--ln);border-radius:8px;padding:14px 16px;min-width:0}.wide{grid-column:1/-1}
@media(max-width:720px){.tiles{grid-template-columns:1fr 1fr}.cards{grid-template-columns:minmax(0,1fr)}}
.card h3{margin:0}.card>p{margin:0 0 10px;font-size:13px}.card .leg{margin:0 0 10px}
.hb{display:grid;grid-template-columns:minmax(90px,38%) 1fr;gap:12px;align-items:center;padding:5px 4px;border-radius:4px}.wide .hb{grid-template-columns:minmax(120px,42%) 1fr}
.hl{overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-size:14px}.ht{display:flex;align-items:center;gap:8px;min-width:0}.hv{display:flex;gap:2px;height:16px;min-width:2px}.hv i{min-width:1px}.hv i:last-child{border-radius:0 4px 4px 0}
.ht em{font-style:normal;font-size:13px;font-variant-numeric:tabular-nums;white-space:nowrap}.hb:hover,.hb:focus-visible{background:var(--pn)}
.cols{position:relative;padding:8px 0 22px 48px}.grid{position:absolute;left:48px;right:0;top:8px;height:160px}.grid u{position:absolute;left:0;right:0;border-top:1px solid var(--ln);text-decoration:none}
.grid b{position:absolute;right:100%;top:-9px;margin-right:8px;font-size:12px;font-weight:400;color:var(--mu);white-space:nowrap}
.cb{position:relative;display:flex;height:160px;gap:2px}.cb a{flex:1;min-width:5px;display:flex;flex-direction:column;justify-content:flex-end;align-items:center;position:relative;text-decoration:none}
.cb a>span{width:100%;max-width:24px;display:flex;flex-direction:column;gap:2px;min-height:1px}.cb i{min-height:1px}.cb i:first-child{border-radius:4px 4px 0 0}.cb a:hover,.cb a:focus-visible{background:var(--pn)}
.cb small{position:absolute;top:100%;margin-top:4px;font-size:12px}
#tip{position:fixed;z-index:9;background:var(--fg);color:var(--bg);font-size:13px;padding:6px 10px;border-radius:6px;pointer-events:none;max-width:300px}
.ask td:nth-child(n+4),.ask th:nth-child(n+4){text-align:right}.ask td{white-space:nowrap}.ask td:nth-child(2){white-space:normal;min-width:220px}
.pm{white-space:nowrap}.pm b{font-weight:600}.plus{color:#006c10}.minus{color:#b3261e}@media(prefers-color-scheme:dark){.plus{color:#7ddb94}.minus{color:#ff9a92}}
.tile strong .pm b{font-weight:600}.rn,.ln,.mg,.ex{font-size:13px;font-weight:400;vertical-align:middle}#new{position:fixed;bottom:20px;left:50%;transform:translateX(-50%)}#new button{padding:9px 16px;font-size:14px;cursor:pointer}
.num td:nth-child(n+2),.num th:nth-child(n+2){text-align:right;font-variant-numeric:tabular-nums}
</style><body>@@BODY@@<div id="tip" hidden></div><script>function t(o){document.querySelectorAll('section>details').forEach(d=>d.open=o)}
const T=document.getElementById('tip');function sh(e,x,y){const m=e.target.closest&&e.target.closest('[data-t]');if(!m){T.hidden=true;return}
T.textContent=m.dataset.t;T.hidden=false;if(x==null){const r=m.getBoundingClientRect();x=r.left+r.width/2;y=r.top}
T.style.left=Math.max(4,Math.min(x+12,innerWidth-T.offsetWidth-8))+'px';T.style.top=Math.max(4,y-T.offsetHeight-10)+'px'}
addEventListener('mousemove',e=>sh(e,e.clientX,e.clientY));addEventListener('focusin',e=>sh(e));addEventListener('focusout',()=>T.hidden=true)</script>@@LIVE@@</body></html>"""

# Chỉ dùng khi trang được llm_proxy.py phục vụ: đổi tên phiên và tự cập nhật
LIVE = """<div id="new" hidden><button onclick="location.reload()">Có request mới – tải lại</button></div><script>
document.addEventListener('click',async e=>{const b=e.target.closest('.ln');if(!b)return;
const v=prompt('Nhập: thêm xóa (ví dụ 120 45), hoặc thêm xóa core-thêm core-xóa, hoặc dán dòng git diff --shortstat. Để trống để dùng số tự động.',b.dataset.cur);if(v===null)return;
const r=await fetch('lines',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session:b.dataset.sid,lines:v})});
r.ok?location.reload():alert('Không hiểu số vừa nhập. Ví dụ đúng: 120 45')});
document.addEventListener('click',async e=>{const b=e.target.closest('.rn');if(!b)return;
const v=prompt('Tên phiên (để trống để dùng tên tự động):',b.dataset.name);if(v===null)return;
const r=await fetch('rename',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({session:b.dataset.sid,name:v})});
r.ok?location.reload():alert('Không đổi được tên')});
const PK=()=>[...document.querySelectorAll('.pk')];
document.addEventListener('change',e=>{if(e.target.id==='pkall')PK().forEach(c=>c.checked=e.target.checked);
if(!e.target.matches('.pk,#pkall'))return;const k=PK().filter(c=>c.checked).length;document.getElementById('pkn').textContent=k;
document.getElementById('pkall').checked=k===PK().length;document.querySelectorAll('[data-act=keep],[data-act=delete]').forEach(b=>b.disabled=!k)});
document.addEventListener('click',async e=>{const b=e.target.closest('.mg');if(!b)return;const a=b.dataset.act,on=PK().filter(c=>c.checked),off=PK().filter(c=>!c.checked);
const del=a==='keep'?off:a==='delete'?on:[];if(a==='keep'&&!del.length)return alert('Tất cả phiên đều đang được chọn, không có gì để xóa.');
const q={keep:`Giữ ${on.length} phiên đã chọn và chuyển ${del.length} phiên còn lại vào thùng rác?`,delete:`Chuyển ${del.length} phiên đã chọn vào thùng rác?`,
restore:'Khôi phục tất cả phiên trong thùng rác?',purge:'Xóa vĩnh viễn mọi phiên trong thùng rác? Không thể khôi phục.'}[a];if(!confirm(q))return;
const r=await fetch('sessions',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({action:a==='keep'?'delete':a,sessions:del.map(c=>c.dataset.sid)})});
r.ok?location.reload():alert('Không thực hiện được, xem cửa sổ proxy')});
document.addEventListener('click',async e=>{const b=e.target.closest('.ex');if(!b)return;const c=b.dataset.content==='1',on=PK().filter(x=>x.checked);
if(c&&!confirm('File sẽ chứa yêu cầu, câu trả lời, lệnh, tên file và một phần source code. Chỉ gửi ra ngoài công ty khi được phép. Tiếp tục?'))return;
const r=await fetch('export',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({content:c,sessions:(on.length?on:PK()).map(x=>x.dataset.sid)})});
if(!r.ok)return alert('Không xuất được, xem cửa sổ proxy');const l=document.createElement('a'),d=new Date(),p=n=>String(n).padStart(2,'0');l.href=URL.createObjectURL(await r.blob());
l.download=`danh-gia-ai-${d.getFullYear()}${p(d.getMonth()+1)}${p(d.getDate())}-${p(d.getHours())}${p(d.getMinutes())}${c?'-kem-noi-dung':''}.json`;l.click();setTimeout(()=>URL.revokeObjectURL(l.href),9999)});
let V=null;setInterval(async()=>{if(document.hidden)return;try{const t=await(await fetch('version')).text();
if(V===null)V=t;else if(t!==V){if(@@AUTO@@&&!document.querySelector('.pk:checked'))location.reload();else document.getElementById('new').hidden=false}}catch(e){}},4000)</script>"""



def page(title, body, live=None):
    """live: None là file tĩnh; True thì tự tải lại khi có dữ liệu mới; False thì chỉ báo có dữ liệu mới."""
    js = "" if live is None else LIVE.replace("@@AUTO@@", "true" if live else "false")
    return PAGE.replace("@@TITLE@@", html.escape(title)).replace("@@LIVE@@", js).replace("@@BODY@@", body)


# --- API cho chương trình khác import: load(), page_name(), session_html(), index_html() ---

def page_name(sid):
    return re.sub(r"[^\w-]", "_", sid) + ".html"


def session_html(sid, reqs, name=None, live=False, manual=None):
    return page(title_of(reqs, name)[:80], render_session(sid, reqs, collect(reqs, manual), name, live), False if live else None)


def index_html(sessions, names=None, live=False, cache=None, lines=None, trash=0):
    names, lines, cache = names or {}, lines or {}, {} if cache is None else cache
    rows, stats, info = [], {}, {}
    for sid, reqs in sorted(sessions.items(), key=lambda x: x[1][0][0], reverse=True):
        key = (len(reqs), sum(r[3] is not None for r in reqs), lines.get(sid))
        if cache.get(sid, (None,))[0] != key:
            cache[sid] = (key, collect(reqs, lines.get(sid)))
        x = stats[sid] = cache[sid][1]
        title = title_of(reqs, names.get(sid))
        info[sid] = (page_name(sid), esc(title[:120]))
        pick = f'<input type="checkbox" class="pk" data-sid="{html.escape(sid)}" aria-label="Chọn phiên {esc(title[:60])}"> ' if live else ""
        rows.append(f'<tr><td>{pick}{local(reqs[0][0])}</td><td><a href="{info[sid][0]}">{info[sid][1]}</a>{rename_btn(sid, title) if live else ""}</td>'
                    f'<td>{esc(str(reqs[0][2].get("model")))}</td><td>{len(x["turns"])}</td><td>{dur(x["work"])}</td><td>{pm(x["add"], x["rem"])}</td><td>{len(reqs)}</td><td>{compact(x["new"] + x["cache"])}</td></tr>')
    return page("Báo cáo sử dụng LLM",
        "<h1>Báo cáo sử dụng LLM</h1>" + (f"<p class='muted'>Dữ liệu từ {local(min(r[0][0] for r in sessions.values()))} đến {local(max(r[-1][0] for r in sessions.values()))}</p>"
        + overview(stats, info) if sessions else "<p>Không còn phiên nào.</p>")
        + '<h2 id="all">Tất cả phiên</h2>' + (manage_bar(trash) if live else "")
        + '<div class="scroll"><table><tr><th>' + ('<input type="checkbox" id="pkall" aria-label="Chọn tất cả"> ' if live else "") + 'Bắt đầu</th><th>Phiên</th><th>Model</th><th>Yêu cầu</th><th>Thời gian</th><th>Dòng code</th><th>Request</th><th>Token input</th></tr>'
        + "".join(rows) + "</table></div>", live or None)


def main():
    global MASK
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("bodies", type=Path)
    ap.add_argument("--session", default="")
    ap.add_argument("--out", type=Path, default=Path("readable"))
    ap.add_argument("--name", metavar="ID=TÊN")
    ap.add_argument("--lines", metavar="ID=\"120 45\"")
    ap.add_argument("--no-mask", action="store_true")
    a = ap.parse_args()
    MASK = not a.no_mask
    bodies = a.bodies.expanduser()
    everything = load(bodies)
    for arg, save in ((a.name, save_name), (a.lines, save_lines)):
        if not arg:
            continue
        pre_, _, new = arg.partition("=")
        hit = [k for k in everything if k.startswith(pre_)]
        if len(hit) != 1:
            sys.exit(f"Cần đúng một phiên khớp {pre_!r}, tìm thấy {len(hit)}.")
        try:
            save(bodies, hit[0], new)
        except ValueError as e:
            sys.exit(str(e))
    names, lines = load_names(bodies), load_lines(bodies)
    sessions = {k: v for k, v in everything.items() if k.startswith(a.session)}
    if not sessions:
        sys.exit("Không tìm thấy request nào. Kiểm tra lại đường dẫn thư mục log.")
    os.umask(0o077)
    a.out.mkdir(parents=True, exist_ok=True)
    for sid, reqs in sessions.items():
        (a.out / page_name(sid)).write_text(session_html(sid, reqs, names.get(sid), manual=lines.get(sid)), encoding="utf-8")
    (a.out / "index.html").write_text(index_html(sessions, names, lines=lines), encoding="utf-8")
    print(f"Đã tạo {len(sessions)} phiên. Mở {(a.out / 'index.html').resolve()}")


if __name__ == "__main__":
    main()