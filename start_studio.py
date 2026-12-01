"""
一键启动本地 Web 工作台并自动打开默认浏览器。

用法：
python start_studio.py
"""

import socket
import threading
import time
import webbrowser

import uvicorn


def find_free_port(start_port: int = 8765) -> int:
    for port in range(start_port, start_port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(("127.0.0.1", port)) != 0:
                return port
    return start_port


def main() -> None:
    port = find_free_port(8765)
    url = f"http://127.0.0.1:{port}"
    print(f"🚀 正在启动公众号小绿书自动化工作台：{url}")

    def open_browser() -> None:
        time.sleep(1.5)
        webbrowser.open(url)

    threading.Thread(target=open_browser, daemon=True).start()
    uvicorn.run("web_app:app", host="127.0.0.1", port=port, reload=False)


if __name__ == "__main__":
    main()
