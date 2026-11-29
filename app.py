#!/usr/bin/env python3
"""infinall-bridge: OpenAI-compatible bridge to Infinall Chat (app.infinall.ai).

Auth: holds the account refresh_token cookie (credential.json, mode 600),
exchanges it for 15-min access tokens via POST /api/v1/auth/refresh,
persists rotated refresh tokens. Chat: POST /api/v1/chat/api/chat
(multipart) -> run_id, then SSE GET /api/v1/chat/api/runs/<id>/events.
"""
import base64, json, os, threading, time, urllib.request, urllib.error, uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json")))
BRIDGE_KEY = CFG.get("bridge_key", "")
CRED_PATH = CFG.get("credential_path", os.path.expanduser("~/dahl/infinall/credential.json"))
APP_API = "https://app.infinall.ai/api/v1"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"

MODELS = [
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-fable-5-2", "Claude Fable 5.2"),
    ("gpt-6.2-astra", "GPT-6.2 Astra"),
    ("gpt-6.2-sol", "GPT-6.2 Sol"),
    ("FW-GLM-5.3", "GLM 5.3"),
    ("Kimi-K3.1-Pro", "Kimi K3.1 Pro"),
]
MODEL_IDS = {m for m, _ in MODELS}

# ---------------- token manager ----------------
_tok_lock = threading.Lock()
_tok = {"access": None, "exp": 0}

def _load_refresh():
    cred = json.load(open(CRED_PATH))
    for c in cred.get("cookies", []):
        if c.get("name") == "refresh_token":
            return c["value"]
    raise RuntimeError("no refresh_token in credential file")

def _save_refresh(value):
    cred = json.load(open(CRED_PATH))
    cred["cookies"] = [{"name": "refresh_token", "value": value,
                        "domain": "app.infinall.ai", "path": "/", "expires": None}]
    tmp = CRED_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cred, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CRED_PATH)

def _jwt_exp(tok):
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0)
    except Exception:
        return 0

def get_token(force=False):
    with _tok_lock:
        now = time.time()
        if not force and _tok["access"] and _tok["exp"] - now > 120:
            return _tok["access"]
        rt = _load_refresh()
        req = urllib.request.Request(APP_API + "/auth/refresh", data=b"", method="POST",
                                     headers={"User-Agent": UA, "Cookie": f"refresh_token={rt}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode())
            setc = r.headers.get_all("Set-Cookie") or []
        access = body["data"]["accessToken"]
        for c in setc:
            if c.startswith("refresh_token="):
                new_rt = c.split(";")[0].split("=", 1)[1]
                if new_rt and new_rt != rt:
                    _save_refresh(new_rt)
        _tok["access"] = access
        _tok["exp"] = _jwt_exp(access)
        return access

# ---------------- upstream chat ----------------
class UpstreamError(Exception):
    def __init__(self, status, body):
        super().__init__(f"upstream {status}")
        self.status = status
        self.body = body

def _multipart(fields):
    boundary = "----infbridge" + uuid.uuid4().hex[:12]
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n")
    body = ("".join(parts) + f"--{boundary}--\r\n").encode()
    return body, f"multipart/form-data; boundary={boundary}"

def run_chat(model, message, history, user_seq, title, token):
    fields = {
        "message": message,
        "conversation_id": "conversation-" + str(uuid.uuid4()),
        "model": model,
        "history": json.dumps(history),
        "doc_ids": "[]",
        "user_seq": str(user_seq),
        "brand_id": "",
        "web_search": "false",
        "title": title,
        "time_zone": "Asia/Jakarta",
    }
    body, ctype = _multipart(fields)
    req = urllib.request.Request(APP_API + "/chat/api/chat", data=body, method="POST",
                                 headers={"User-Agent": UA, "Authorization": "Bearer " + token,
                                          "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise UpstreamError(e.code, e.read().decode("utf-8", "replace")[:800])
    run_id = resp.get("run_id")
    if not run_id:
        raise UpstreamError(502, f"no run_id in response: {str(resp)[:300]}")
    ev_req = urllib.request.Request(APP_API + f"/chat/api/runs/{run_id}/events?after=0",
                                    headers={"User-Agent": UA, "Authorization": "Bearer " + token})
    try:
        resp_ev = urllib.request.urlopen(ev_req, timeout=900)
    except urllib.error.HTTPError as e:
        raise UpstreamError(e.code, e.read().decode("utf-8", "replace")[:800])
    return resp_ev

def parse_events(resp_ev):
    """Yield (kind, value): ('text', str) ('model', id) ('context', dict) ('end', status) ('error', dict)"""
    buf = ""
    while True:
        chunk = resp_ev.read(4096)
        if not chunk:
            break
        buf += chunk.decode("utf-8", "replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                return
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if isinstance(obj, str):
                yield ("text", obj)
            elif isinstance(obj, dict):
                t = obj.get("type")
                if t == "model":
                    yield ("model", obj.get("model"))
                elif t == "context":
                    yield ("context", obj)
                elif t == "run_end":
                    yield ("end", obj.get("status"))
                elif t == "error":
                    yield ("error", obj)
                # other event types (thinking/tool/etc.) are ignored for chat text

def do_chat(model, message, history, user_seq, title):
    """Returns generator of events with one auth retry."""
    token = get_token()
    try:
        ev = run_chat(model, message, history, user_seq, title, token)
    except UpstreamError as e:
        if e.status == 401:
            token = get_token(force=True)
            ev = run_chat(model, message, history, user_seq, title, token)
        else:
            raise
    return parse_events(ev)

# ---------------- message shaping ----------------
def flatten(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("text", "input_text"):
                out.append(p.get("text", ""))
            elif isinstance(p, str):
                out.append(p)
        return "\n".join(out)
    return str(content or "")

def split_messages(messages):
    system_parts, convo = [], []
    for m in messages:
        role = m.get("role")
        text = flatten(m.get("content"))
        if role == "system":
            if text.strip():
                system_parts.append(text)
        elif role in ("user", "assistant"):
            convo.append({"role": role, "content": text})
    last_user = -1
    for i, m in enumerate(convo):
        if m["role"] == "user":
            last_user = i
    if last_user < 0:
        return None, None, None
    message = convo[last_user]["content"]
    history = convo[:last_user] + convo[last_user + 1:]
    if system_parts:
        preamble = "\n\n".join(system_parts)
        # Infinall ignores system entries in history; fold into first user turn.
        folded = False
        for m in history:
            if m["role"] == "user":
                m["content"] = preamble + "\n\n" + m["content"]
                folded = True
                break
        if not folded:
            message = preamble + "\n\n" + message
    user_seq = sum(1 for m in history if m["role"] == "user")
    title_src = next((m["content"] for m in convo if m["role"] == "user"), message)
    return message, history, (user_seq, title_src[:60])

# ---------------- app ----------------
app = FastAPI(title="infinall-bridge")

def check_key(req: Request):
    if BRIDGE_KEY:
        auth = req.headers.get("authorization", "")
        if auth != "Bearer " + BRIDGE_KEY:
            return JSONResponse({"error": {"message": "invalid bridge key", "type": "auth_error"}}, status_code=401)
    return None

@app.get("/healthz")
def healthz():
    return {"status": "ok"}

@app.get("/readyz")
def readyz():
    try:
        get_token()
        return {"status": "ready"}
    except Exception as e:
        return JSONResponse({"status": "not_ready", "error": str(e)[:120]}, status_code=503)

@app.get("/v1/models")
def models(req: Request):
    bad = check_key(req)
    if bad: return bad
    return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "infinall"} for m, _ in MODELS]}

@app.post("/v1/chat/completions")
def chat_completions(payload: dict, req: Request):
    bad = check_key(req)
    if bad: return bad
    body = payload
    model = body.get("model", "")
    if model not in MODEL_IDS:
        return JSONResponse({"error": {"message": f"unknown model: {model}", "type": "invalid_request_error"}}, status_code=400)
    message, history, meta = split_messages(body.get("messages") or [])
    if message is None:
        return JSONResponse({"error": {"message": "no user message", "type": "invalid_request_error"}}, status_code=400)
    user_seq, title = meta
    stream = bool(body.get("stream"))
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    t0 = time.time()

    if stream:
        def gen():
            routed, err = model, None
            try:
                for kind, val in do_chat(model, message, history, user_seq, title):
                    if kind == "model" and val:
                        routed = val
                    elif kind == "text":
                        chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                                 "model": routed, "choices": [{"index": 0, "delta": {"content": val}, "finish_reason": None}]}
                        yield f"data: {json.dumps(chunk)}\n\n"
                    elif kind == "error":
                        err = val
                        break
            except Exception as e:
                err = {"message": str(e)[:300]}
            if err:
                yield f"data: {json.dumps({'error': {'message': str(err)[:300], 'type': 'upstream_error'}})}\n\n"
            else:
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                         "model": routed, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"
            print(f"[inf] stream {model} routed={routed} {round(time.time()-t0,1)}s", flush=True)
        return StreamingResponse(gen(), media_type="text/event-stream")

    routed, texts, ctx_used, err = model, [], 0, None
    try:
        for kind, val in do_chat(model, message, history, user_seq, title):
            if kind == "model" and val:
                routed = val
            elif kind == "text":
                texts.append(val)
            elif kind == "context" and isinstance(val, dict):
                ctx_used = val.get("used") or 0
            elif kind == "error":
                err = val
                break
    except UpstreamError as e:
        return JSONResponse({"error": {"message": f"infinall upstream {e.status}: {e.body[:300]}", "type": "upstream_error"}}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": {"message": f"bridge error: {str(e)[:300]}", "type": "upstream_error"}}, status_code=502)
    if err:
        return JSONResponse({"error": {"message": f"infinall run error: {str(err)[:300]}", "type": "upstream_error"}}, status_code=502)
    content = "".join(texts)
    print(f"[inf] {model} routed={routed} {round(time.time()-t0,1)}s chars={len(content)}", flush=True)
    return {"id": cid, "object": "chat.completion", "created": created, "model": routed,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": ctx_used, "completion_tokens": max(1, len(content) // 4),
                      "total_tokens": ctx_used + max(1, len(content) // 4)}}
