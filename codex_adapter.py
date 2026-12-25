#!/usr/bin/env python3
"""Chuyển log của Codex (OpenAI Responses API) sang dạng Anthropic Messages để dùng chung báo cáo.

File log trên đĩa vẫn là bản gốc của Codex; việc chuyển đổi chỉ diễn ra khi đọc.
"""
import gzip, json, re, zlib

CONTEXT = ("<environment_context>", "<skills_instructions>", "<user_instructions>", "<permissions instructions>",
           "<collaboration_mode>", "<apps_instructions>", "<plugins_instructions>", "<subagent_notification>", "# AGENTS.md instructions")
EXIT = re.compile(r"(?:Process exited with code|Exit code:)\s*(-?\d+)")


def is_codex(req):
    return "input" in req and "messages" not in req


def _text(c):
    if isinstance(c, str):
        return c
    return "\n".join(p.get("text") or f"[{p.get('type')}]" for p in c or [] if isinstance(p, dict))


def _block(it):
    """Một item của Responses API -> (role, block)."""
    t = it.get("type", "message")
    if t == "message":
        role, s = it.get("role", "user"), _text(it.get("content"))
        if role == "user" and s.lstrip().startswith("<turn_aborted>"):
            s = "[Request interrupted by user]"
        elif role == "developer" or (role == "user" and s.lstrip().startswith(CONTEXT)):
            role = "system"
        return role, {"type": "text", "text": s}
    if t == "reasoning":
        return "assistant", {"type": "thinking", "thinking": _text(it.get("content")) or _text(it.get("summary"))}
    if t == "function_call":
        try:
            inp = json.loads(it.get("arguments") or "{}")
        except ValueError:
            inp = {"arguments": it.get("arguments")}
        return "assistant", {"type": "tool_use", "id": it.get("call_id"), "name": it.get("name", "?"), "input": inp}
    if t == "custom_tool_call":
        key = {"apply_patch": "patch", "exec": "code"}.get(it.get("name"), "input")
        return "assistant", {"type": "tool_use", "id": it.get("call_id"), "name": it.get("name", "?"), "input": {key: it.get("input", "")}}
    if t.endswith("_output"):
        s = _text(it.get("output"))
        code = EXIT.search(s[:500])
        return "user", {"type": "tool_result", "tool_use_id": it.get("call_id"), "content": s,
                        "is_error": bool(code and code[1] != "0") or s.startswith(("apply_patch verification failed", "Failed", "Script failed"))}
    if t.endswith("_call"):  # web_search_call, local_shell_call...: máy chủ hoặc tool dựng sẵn
        return "assistant", {"type": "tool_use", "id": it.get("call_id") or it.get("id"), "name": t[:-5], "input": it.get("action") or {}}
    return "system", {"type": "text", "text": json.dumps(it, ensure_ascii=False)}


def request(r):
    msgs, system = [], [r["instructions"]] if r.get("instructions") else []
    items = r["input"] if isinstance(r["input"], list) else [{"role": "user", "content": r["input"]}]
    declared, first_dev = list(r.get("tools") or []), True
    for it in items:
        if it.get("type") == "additional_tools":  # model mới khai báo tool trong input thay vì trường tools
            declared += it.get("tools") or []
            continue
        role, b = _block(it)
        if it.get("role") == "developer" and first_dev and not msgs:
            system.append(b["text"])
            first_dev = False
        elif msgs and msgs[-1]["role"] == role:  # gộp các item liền nhau của cùng một bên
            msgs[-1]["content"].append(b)
        else:
            msgs.append({"role": role, "content": [b]})
    flat = [x for t in declared for x in (t.get("tools") or [] if t.get("type") == "namespace" else [t])]
    tools = [{"name": t.get("name") or t.get("type", "?"), "description": t.get("description", ""),
              "input_schema": {k: v for k, v in t.items() if k not in ("name", "description", "type")}} for t in flat]
    return {"client": "codex", "model": r.get("model"), "messages": msgs, "system": [{"type": "text", "text": s} for s in system], "tools": tools,
            "max_tokens": r.get("max_output_tokens"), "output_config": {"effort": (r.get("reasoning") or {}).get("effort")}}


def response(r):
    u = r.get("usage") or {}
    cached = (u.get("input_tokens_details") or {}).get("cached_tokens") or 0
    content = [_block(i)[1] for i in r.get("output") or []]
    if r.get("error"):
        content.append({"type": "text", "text": "[LỖI TỪ ENDPOINT] " + json.dumps(r["error"], ensure_ascii=False)})
    stop = ("max_tokens" if r.get("status") == "incomplete" else "tool_use" if any(b["type"] == "tool_use" for b in content)
            else "end_turn" if r.get("status") == "completed" else None)
    return {"model": r.get("model"), "content": content, "stop_reason": stop,
            "usage": {"input_tokens": max(0, (u.get("input_tokens") or 0) - cached), "cache_read_input_tokens": cached,
                      "output_tokens": u.get("output_tokens") or 0}}


def unpack(raw):
    """Giải nén nếu máy chủ vẫn nén dù proxy đã yêu cầu không nén."""
    if raw[:2] == b"\x1f\x8b":
        return gzip.decompress(raw)
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        try:
            from compression import zstd  # Python 3.14+
        except ImportError:
            import zstandard as zstd  # pip install zstandard
            return zstd.ZstdDecompressor().decompressobj().decompress(raw)
        return zstd.decompress(raw)
    return raw


def is_sse(raw):
    """Nhận diện theo nội dung, vì có máy chủ không gửi Content-Type: text/event-stream."""
    return raw.lstrip()[:6].startswith((b"event:", b"data:", b"id:", b":"))


def salvage(path):
    """Đọc lại response từ file .error.txt do bản proxy cũ ghi nhầm là lỗi. File có thể bị cắt ở 100 KB."""
    try:
        raw = unpack(path.read_bytes())
        return from_sse(raw) if is_sse(raw) else None
    except (OSError, ValueError, KeyError, TypeError, EOFError, zlib.error, ImportError):
        return None


def from_sse(raw):
    """Ghép stream của Responses API thành một response hoàn chỉnh (dạng gốc của OpenAI)."""
    res, items = None, {}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.startswith("data:"):
            continue
        try:
            e = json.loads(line[5:])
        except ValueError:
            continue
        if isinstance(e.get("response"), dict):
            res = e["response"]
        elif e.get("type") == "error":
            res = {**(res or {"object": "response"}), "status": "failed", "error": e.get("error") or e}
        if e.get("type") == "response.output_item.done" and "item" in e:
            items[e.get("output_index", len(items))] = e["item"]
    if res and not res.get("output"):
        res["output"] = [items[k] for k in sorted(items)]
    return res


def meta(req, headers):
    """Mã phiên, mã lượt và vai trò của request, lấy từ thông tin Codex gửi kèm."""
    cm = req.get("client_metadata") or {}
    try:
        m = json.loads(headers.get("x-codex-turn-metadata") or cm.get("x-codex-turn-metadata") or "{}")
    except (ValueError, TypeError):
        m = {}
    sub = m.get("agent_name") not in (None, "/root") or "subagent" in str(m.get("thread_source"))
    return {"session": m.get("session_id") or cm.get("session_id") or req.get("prompt_cache_key"),
            "turn": m.get("root_turn_id") or m.get("turn_id"), "agent": (m.get("agent_name") or "subagent") if sub else None,
            "background": m.get("request_kind") not in (None, "turn")}


def patch_edits(patch):
    """[(file, số dòng thêm, số dòng xóa)] trong một patch của Codex."""
    out = []
    for line in patch.splitlines():
        m = re.match(r"\*\*\* (?:Add|Update|Delete) File: (.+)", line)
        if m:
            out.append([m[1].strip().replace("\\", "/"), 0, 0])
        elif out and line[:1] == "+":
            out[-1][1] += 1
        elif out and line[:1] == "-":
            out[-1][2] += 1
    return out


def _from_js(seg):
    """Khôi phục patch viết trong mã JavaScript: chuỗi có \\n, mảng dòng .join, hoặc cộng chuỗi."""
    if "\n" not in seg.strip():
        return re.sub(r"\\(.)", lambda m: {"n": "\n", "t": "\t", "r": ""}.get(m[1], m[1]), seg)
    quoted = re.compile(r"""^\s*(["'`])(.*?)(?:\\n)?\1\s*[,+]?\s*$""")
    lines = seg.split("\n")
    if sum(bool(quoted.match(x)) for x in lines[1:]) > len(lines) / 2:
        lines = [m[2] if (m := quoted.match(x)) else x for x in lines]
    return "\n".join(lines)


def find_patch(inp):
    """Mọi patch nằm trong tham số tool, kể cả khi gọi apply_patch qua lệnh shell hoặc trong mã của tool exec."""
    out = []
    for v in inp.values() if isinstance(inp, dict) else []:
        s = " ".join(map(str, v)) if isinstance(v, list) else str(v)
        out += [_from_js(m[0]) for m in re.finditer(r"\*\*\* Begin Patch.*?(?=\*\*\* End Patch)", s, re.S)]
    return "\n".join(out)