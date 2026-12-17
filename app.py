"""
Agent Chat Hub · 桌面版入口

  * 用系统自带的 WebView2（Edge 内核）显示界面，独立窗口，不需要浏览器
  * 关闭窗口 → 缩到右下角托盘，后台继续运行（「等 Claude 退出后删除」需要它开着）
  * 托盘图标：左键 / 「打开」显示窗口，「退出」彻底关闭
  * 只允许一个实例：再次双击时会唤出已经打开的窗口
"""
import json
import os
import socket
import sys
import threading
import urllib.request

import pystray
import webview
from PIL import Image

import agent_chat_hub as hub

APP_NAME = "Agent Chat Hub"
DEFAULT_PORT = 8765
BASE_DIR = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
ICON_PATH = os.path.join(BASE_DIR, "icon.ico")


def existing_instance(port):
    """端口上已经有本程序在运行？"""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=1.5) as r:
            return json.load(r).get("app") == "agent_chat_hub"
    except Exception:
        return False


def port_free(port):
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def pick_port():
    for p in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        if port_free(p):
            return p
    raise RuntimeError(hub.tr("找不到可用端口", "No free port found"))


def main():
    # 单实例：已经开着就把它唤出来，自己退出
    for p in range(DEFAULT_PORT, DEFAULT_PORT + 20):
        if not port_free(p) and existing_instance(p):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{p}/api/show", timeout=3)
            except Exception:
                pass
            return

    port = pick_port()
    hub.start_server(port)
    threading.Thread(target=hub.INDEX.refresh, daemon=True).start()  # 后台预读记录

    state = {"quitting": False, "hinted": False}
    window = webview.create_window(APP_NAME, f"http://127.0.0.1:{port}/", width=1360, height=860,
                                   min_size=(720, 520), text_select=True)

    def show_window(*_):
        window.show()
        window.restore()

    hub.ON_SHOW = show_window

    def quit_app(icon, _item=None):
        state["quitting"] = True
        icon.stop()
        window.destroy()

    tray = pystray.Icon(
        "agent_chat_hub", Image.open(ICON_PATH), APP_NAME,
        menu=pystray.Menu(
            pystray.MenuItem(lambda _: hub.tr("打开", "Open"), show_window, default=True),  # default：左键单击托盘图标
            pystray.MenuItem(lambda _: hub.tr("退出", "Quit"), quit_app),
        ))

    def on_closing():
        if state["quitting"]:
            return True
        window.hide()  # 关闭 → 缩到托盘
        if not state["hinted"]:
            state["hinted"] = True
            try:
                tray.notify(hub.tr("已缩到右下角托盘，仍在后台运行。右键托盘图标可退出。",
                                    "Still running in the system tray. Right-click the tray icon to quit."), APP_NAME)
            except Exception:
                pass
        return False  # 取消真正的关闭

    window.events.closing += on_closing
    tray.run_detached()
    webview.start(gui="edgechromium", icon=ICON_PATH)
    # 窗口真正销毁（选了「退出」）后到这里
    try:
        tray.stop()
    except Exception:
        pass
    os._exit(0)


if __name__ == "__main__":
    main()
