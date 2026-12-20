# -*- coding: utf-8 -*-
"""Tkinter 主程序接入 AutoUpdater 的完整示例。

使用方式：
  1. 把仓库里的 updater/app_updater.py 拷贝到本文件同目录（或你的工程根目录）；
  2. 按需修改 APP_NAME / APP_VERSION / MANIFEST_URLS；
  3. 正常用 PyInstaller 打包。打包后的 exe 启动时会在后台检查更新。

说明：
  - 开发态（未打包）不启用更新替换：此时 sys.executable 是 python.exe，不能替换自身。
  - 直接在本仓库目录里运行本文件时，下面的 except 分支会把 updater/ 加入 sys.path，
    方便不拷贝文件就能看到界面；把 app_updater.py 拷到同目录后则走正常 import。
"""
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

try:
    from app_updater import AutoUpdater, UpdateCancelled
except ModuleNotFoundError:  # 直接在仓库里运行时，从 updater/ 导入
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "updater"))
    from app_updater import AutoUpdater, UpdateCancelled

APP_NAME = "MyApp"
APP_VERSION = "1.2.0"

# Gitee 放前面（国内优先走 Gitee，失败自动回落 GitHub 备源）
MANIFEST_URLS = [
    "https://gitee.com/zqcharlie9/win-auto-update/raw/master/update/latest.json",
    "https://github.com/zqCharlie/win-auto-update/releases/latest/download/latest.json",
]


def ask_update(root: tk.Tk, updater: AutoUpdater, manifest: dict) -> None:
    """弹窗让用户确认更新；确认后在后台线程下载并安装。"""
    text = (
        f"发现新版本 {manifest['version']}（当前 {APP_VERSION}）\n\n"
        f"{manifest.get('notes', '')}"
    )
    if manifest.get("mandatory"):
        ok = messagebox.askokcancel(
            "强制更新", text + "\n\n此版本为强制更新，将立即下载并重启。"
        )
    else:
        ok = messagebox.askyesno("发现新版本", text + "\n\n现在更新并重启？")

    if not ok:
        if manifest.get("mandatory"):
            root.destroy()
            sys.exit(0)
        return

    def run_update() -> None:
        try:
            def progress(done: int, total: int):
                if total:
                    print(f"下载中 {done}/{total}（{done * 100 // total}%）", flush=True)
                else:
                    print(f"下载中 {done}", flush=True)
                return True  # 返回 False 可取消下载

            updater.download_and_install(progress=progress)
        except UpdateCancelled:
            root.after(0, lambda: messagebox.showinfo("已取消", "已取消更新。"))
            return
        except Exception as exc:  # UpdateError 或其他异常
            root.after(0, lambda: messagebox.showerror("更新失败", str(exc)))
            return
        # 关键：install 返回后主程序必须立刻退出，替换脚本才能覆盖文件并重启
        root.after(0, lambda: (root.destroy(), sys.exit(0)))

    threading.Thread(target=run_update, daemon=True).start()


def check_in_background(root: tk.Tk, updater: AutoUpdater) -> None:
    updater.cleanup()               # 清理上一轮更新残留（新版本启动后生效）
    manifest = updater.check()      # 有新版本返回 dict，否则 None；不抛异常
    if manifest:
        root.after(0, lambda: ask_update(root, updater, manifest))


def main() -> None:
    root = tk.Tk()
    root.title(f"{APP_NAME} {APP_VERSION}")
    root.geometry("360x140")
    tk.Label(root, text=f"{APP_NAME}  v{APP_VERSION}", font=("", 14)).pack(pady=30)

    if getattr(sys, "frozen", False):  # 仅打包后的 exe 启用更新
        updater = AutoUpdater(
            app_name=APP_NAME,
            current_version=APP_VERSION,
            manifest_urls=MANIFEST_URLS,
            log=lambda msg: print(msg, flush=True),  # 可换成写日志文件
        )
        threading.Thread(
            target=check_in_background, args=(root, updater), daemon=True
        ).start()
    else:
        print("[example] 开发态不启用更新替换；打包成 exe 后启动时会自动后台检查更新。", flush=True)

    root.mainloop()


if __name__ == "__main__":
    main()