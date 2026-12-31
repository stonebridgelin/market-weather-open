"""谷歌 Gemini Interactions API 调用（任务卡 S20 第 3 节）。只用标准库；http.client 不跟随重定向。

官方文档：
- 端点：POST https://generativelanguage.googleapis.com/v1beta/interactions
- 认证：请求头 x-goog-api-key（不放网址）
- 结构化输出：response_format = {"type": "text", "mime_type": "application/json", "schema": ...}
- 参考：https://aistudio.google.com/docs/structured-output
       https://aistudio.google.com/api-reference/interactions-api/create-interaction
"""
import http.client
import json
import re

from .client import keepalive, leaked

ENDPOINT = ("https", "generativelanguage.googleapis.com", 443, "/v1beta/interactions")
MODEL_RX = re.compile(r"[A-Za-z0-9._-]+")
ERR_CLEAN_RX = re.compile(r"[^A-Za-z0-9_]")
MAX_ERR_CODE_LEN = 60
CONNECT_TIMEOUT_S = 30
READ_TIMEOUT_S = 60
FATAL_STATUS = (400, 401, 403, 404)


class CallFailed(Exception):
    """单次翻译请求失败。reason 不含任何接口回显或密钥内容。"""


class RetryableError(CallFailed):
    """连接失败、超时、429、5xx 或返回内容无法解析：可立即改用备用模型重试一次。"""


class FatalError(CallFailed):
    """400/401/403/404 等不可重试错误：整个翻译直接结束。"""


class KeyEcho(CallFailed):
    def __init__(self, status, length):
        super().__init__(f"接口回显密钥（状态 {status}，{length} 字节，内容已丢弃）")


def _clean_code(value) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if not isinstance(value, (str, int)):
        return ""
    return ERR_CLEAN_RX.sub("", str(value))[:MAX_ERR_CODE_LEN]


def _error_code(data: bytes) -> str:
    """只提取错误体中的 error.status 或 error.code（仅字母、数字、下划线，最长 60 字符）。"""
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        return ""
    if not isinstance(payload, dict):
        return ""
    err = payload.get("error")
    if not isinstance(err, dict):
        return ""
    for field in ("status", "code"):
        cleaned = _clean_code(err.get(field))
        if cleaned:
            return cleaned
    return ""


def post(body: bytes, key: str):
    if key.encode("utf-8") in body:
        raise FatalError("请求正文含实际密钥，未发送")
    scheme, host, port, path = ENDPOINT
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=CONNECT_TIMEOUT_S)
    try:
        try:
            conn.connect()
        except OSError as e:
            raise RetryableError(f"连接未建立（{type(e).__name__}）") from None
        keepalive(conn.sock)
        conn.sock.settimeout(READ_TIMEOUT_S)
        try:
            conn.request("POST", path, body=body, headers={
                "x-goog-api-key": key,
                "content-type": "application/json",
            })
            response = conn.getresponse()
            return response.status, response.read()
        except (OSError, http.client.HTTPException) as e:
            # 只带异常类名：异常文本可能含请求头
            raise RetryableError(f"读取超时或连接中断（{type(e).__name__}）") from None
    finally:
        conn.close()


def _parse_response(data: bytes) -> tuple[dict, dict]:
    """解析 Interactions API 响应，返回 (JSON 译文字典, 用量字典)。跳过 thought 步骤，不保存 signature。"""
    try:
        payload = json.loads(data)
    except (ValueError, RecursionError):
        raise RetryableError("响应不是合规的 JSON") from None
    if not isinstance(payload, dict):
        raise RetryableError("响应结构无效")
    status = payload.get("status")
    if status != "completed":
        tag = _clean_code(status)
        raise RetryableError(f"响应状态未完成（{tag}）" if tag else "响应状态未完成")
    steps = payload.get("steps")
    if not isinstance(steps, list):
        raise RetryableError("响应缺少 steps")
    chunks = []
    for step in steps:
        if not isinstance(step, dict) or step.get("type") != "model_output":
            continue
        content = step.get("content")
        if not isinstance(content, list):
            continue
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                chunks.append(item["text"])
    text = "".join(chunks).strip()
    if not text:
        raise RetryableError("响应正文为空")
    try:
        result = json.loads(text)
    except (ValueError, RecursionError):
        raise RetryableError("响应正文不是合规的 JSON") from None
    if not isinstance(result, dict):
        raise RetryableError("响应正文不是 JSON 对象")
    meta = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
    usage = dict(
        input_tokens=meta.get("total_input_tokens") or 0,
        output_tokens=meta.get("total_output_tokens") or 0,
    )
    return result, usage


def generate_json(model: str, system_prompt: str, user_text: str, keys: list[str], key: str) -> tuple[dict, dict]:
    """单次调用 Gemini Interactions API 返回 JSON 对象。不启用工具、不用流式、不发 thinking_level。"""
    if not MODEL_RX.fullmatch(model):
        raise FatalError("模型名称无效")
    schema = {
        "type": "object",
        "properties": {k: {"type": "string"} for k in keys},
        "required": list(keys),
    }
    body = json.dumps({
        "model": model,
        "system_instruction": system_prompt,
        "input": user_text,
        "response_format": {
            "type": "text",
            "mime_type": "application/json",
            "schema": schema,
        },
        "store": False,
    }, ensure_ascii=False).encode("utf-8")

    status, data = post(body, key)
    if leaked(data, key):
        raise KeyEcho(status, len(data))
    if status != 200:
        code = _error_code(data)
        reason = f"接口返回 {status}（{code}）" if code else f"接口返回 {status}"
        if status in FATAL_STATUS:
            raise FatalError(reason)
        raise RetryableError(reason)
    return _parse_response(data)
