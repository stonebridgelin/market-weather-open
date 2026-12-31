"""Claude Messages API 调用（任务卡 S19 第 5 节）。只用标准库；http.client 不跟随重定向。"""
import http.client
import json
import socket
import time

ENDPOINT = ("https", "api.anthropic.com", 443, "/v1/messages")
API_VERSION = "2023-06-01"
CONNECT_TIMEOUT_S = 30
READ_TIMEOUT_S = 600
KEEPALIVE_S = 60
MAX_TOKENS = 32000
MAX_CONTINUATIONS = 2
MAX_RETRIES = 2
RETRY_WAIT_S = 60
NOT_BILLED_STATUS = (400, 401, 403, 404, 429, 529)
RETRY_STATUS = (429, 529)
SEARCH_TOOL = {"type": "web_search_20250305", "name": "web_search", "max_uses": 10}


class NotConnected(Exception):
    pass


class CallFailed(Exception):
    """billed 为 False 表示能确定没有计费。reason 不含任何接口回显内容。"""

    def __init__(self, reason, billed, raw=()):
        super().__init__(reason)
        self.reason, self.billed, self.raw = reason, billed, list(raw)


class KeyEcho(CallFailed):
    def __init__(self, status, length):
        super().__init__(f"接口回显密钥（状态 {status}，{length} 字节，内容已丢弃）", True)


def keepalive(sock):
    """接口等待期间可能长时间没有数据，缩短保活间隔，免得被网络设备断开。"""
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
    idle = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)  # Linux / macOS
    for option in (idle, getattr(socket, "TCP_KEEPINTVL", None)):
        if option:
            sock.setsockopt(socket.IPPROTO_TCP, option, KEEPALIVE_S)


def post(body: bytes, key: str):
    scheme, host, port, path = ENDPOINT
    cls = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
    conn = cls(host, port, timeout=CONNECT_TIMEOUT_S)
    try:
        try:
            conn.connect()
        except OSError as e:
            raise NotConnected(type(e).__name__)
        keepalive(conn.sock)
        conn.sock.settimeout(READ_TIMEOUT_S)
        try:
            conn.request("POST", path, body=body, headers={
                "x-api-key": key, "anthropic-version": API_VERSION, "content-type": "application/json"})
            response = conn.getresponse()
            return response.status, response.read()
        except (OSError, http.client.HTTPException) as e:
            # 只带异常类名：异常文本可能含请求头
            raise CallFailed(f"读取超时或连接中断（{type(e).__name__}）", True) from None
    finally:
        conn.close()


def leaked(data: bytes, key: str) -> bool:
    if key.encode() in data:
        return True
    try:
        return key in json.dumps(json.loads(data), ensure_ascii=False)
    except (ValueError, RecursionError):
        return False


def converse(model, message, tools, key, sleep=time.sleep):
    """返回 (各轮响应对象, 各轮原始文本)。首个请求能确定未计费的连接失败、429、529 自动重试。"""
    messages = [{"role": "user", "content": message}]
    responses, raw = [], []
    retries = 0
    while True:
        first = not responses
        body = json.dumps(dict(model=model, max_tokens=MAX_TOKENS, messages=messages, tools=tools),
                          ensure_ascii=False).encode("utf-8")
        try:
            status, data = post(body, key)
        except NotConnected as e:
            if first and retries < MAX_RETRIES:
                retries += 1
                sleep(RETRY_WAIT_S)
                continue
            raise CallFailed(f"连接未建立（{e}）", not first, raw) from None
        except CallFailed as e:
            e.raw = raw
            raise
        if leaked(data, key):
            error = KeyEcho(status, len(data))
            error.raw = []
            raise error
        raw.append(data.decode("utf-8", errors="replace"))
        if status != 200:
            if first and status in RETRY_STATUS and retries < MAX_RETRIES:
                retries += 1
                raw.pop()
                sleep(RETRY_WAIT_S)
                continue
            raise CallFailed(f"接口返回 {status}", not (first and status in NOT_BILLED_STATUS), raw)
        try:
            response = json.loads(data)
            content, stop = response["content"], response["stop_reason"]
            if not isinstance(content, list):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise CallFailed("响应不是合规的 JSON", True, raw) from None
        responses.append(response)
        if stop != "pause_turn":
            return responses, raw
        if len(responses) > MAX_CONTINUATIONS:
            raise CallFailed("续写次数超过上限", True, raw)
        messages.append({"role": "assistant", "content": content})


def submitted(responses):
    """最后一次且唯一的 submit_analysis 参数；没有或多次返回 None。"""
    if responses[-1].get("stop_reason") not in ("tool_use", "end_turn"):
        return None
    calls = [b for r in responses for b in r["content"]
             if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name") == "submit_analysis"]
    return calls[0].get("input") if len(calls) == 1 else None


def search_urls(responses):
    urls = set()
    for r in responses:
        for block in r["content"]:
            if isinstance(block, dict) and block.get("type") == "web_search_tool_result" \
                    and isinstance(block.get("content"), list):
                urls.update(x.get("url") for x in block["content"] if isinstance(x, dict))
    return urls


def usage(responses):
    total = dict(input_tokens=0, output_tokens=0, web_search_requests=0)
    for r in responses:
        u = r.get("usage") or {}
        for k in ("input_tokens", "output_tokens"):
            total[k] += u.get(k) or 0
        total["web_search_requests"] += (u.get("server_tool_use") or {}).get("web_search_requests") or 0
    return total
