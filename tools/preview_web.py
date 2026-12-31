"""本地预览网站产物（只读，带 UTF-8 字符集）。
用法：python tools\preview_web.py [目录] [端口]
默认目录 data\web_demo，端口 8081；打开 http://localhost:8081/market-weather-web/
"""
import http.server, os, sys, functools

root = sys.argv[1] if len(sys.argv) > 1 else os.path.join("data", "web_demo")
port = int(sys.argv[2]) if len(sys.argv) > 2 else 8081

class H(http.server.SimpleHTTPRequestHandler):
    extensions_map = {
        **http.server.SimpleHTTPRequestHandler.extensions_map,
        ".md": "text/markdown; charset=utf-8",
        ".txt": "text/plain; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".html": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8",
    }

handler = functools.partial(H, directory=root)
print(f"serving {os.path.abspath(root)} at http://localhost:{port}/market-weather-web/  (Ctrl+C 停止)")
http.server.ThreadingHTTPServer(("localhost", port), handler).serve_forever()
