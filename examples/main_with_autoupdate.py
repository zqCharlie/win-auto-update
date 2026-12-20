# -*- coding: utf-8 -*-
"""Tkinter 主程序接入 AutoUpdater 的完整示例（线程安全版）。

使用方式：
  1. 用 `python tools/keygen.py` 生成签名密钥，把打印出的 trusted_keys 填到下面；
  2. 把仓库里的 updater/app_updater.py 拷贝到本文件同目录（或你的工程根目录）；
  3. 修改 APP_NAME / APP_VERSION / MANIFEST_URLS / TRUSTED_KEYS；
  4. 正常用 PyInstaller 打包。打包后的 exe 启动时会在后台检查更新。

线程规则（Tkinter 不是线程安全的）：
  - 工作线程只做网络/文件操作，通过 queue.Queue 投递事件；
  - 所有 Tk 窗口、弹窗、销毁都由主线程轮询队列后处理；
  - install() 返回后主线程退出 mainloop，再由 main() 用 os._exit(0) 立刻退出进程。
"""
import os
import queue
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

# 示例占位符：换成你自己的仓库地址（Gitee 默认分支 master，GitHub 默认分支 main，按实际填写）
MANIFEST_URLS = [
    "https://gitee.com/<owner>/<repo>/raw/master/update/latest.json",
    "https://github.com/<owner>/<repo>/releases/latest/download/latest.json",
]

# 用 `python tools/keygen.py` 生成，把 key_id 和公钥（64 位十六进制）填进来
TRUSTED_KEYS = {"<key_id>": "<64位十六进制Ed25519公钥>"}


def _configured() -> bool:
    return all("<" not in u for u in MANIFEST_URLS) and all("<" not in k and "<" not in v for k, v in TRUSTED_KEYS.items())


class UpdateApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.events: "queue.Queue[tuple]" = queue.Queue()
        self.updating = False
        self.exit_code = 0
        self.updater = None

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("360x140")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        tk.Label(root, text=f"{APP_NAME}  v{APP_VERSION}", font=("", 14)).pack(pady=30)

        if getattr(sys, "frozen", False):  # 仅打包后的 exe 启用更新替换
            if not _configured():
                print("[example] 请先把 MANIFEST_URLS / TRUSTED_KEYS 占位符替换为真实配置。", flush=True)
            else:
                self.start_updater()
        else:
            print("[example] 开发态不启用更新替换；打包成 exe 后启动时会自动后台检查更新。", flush=True)

        self.root.after(100, self.poll_events)

    # ------------------------------------------------------------ 主线程 UI
    def on_close(self) -> None:
        if self.updating:
            messagebox.showinfo("正在更新", "正在下载并准备更新，请稍候，完成前无法关闭窗口。")
            return
        self.root.destroy()

    def start_updater(self) -> None:
        self.updater = AutoUpdater(
            app_name=APP_NAME,
            current_version=APP_VERSION,
            manifest_urls=MANIFEST_URLS,
            trusted_keys=TRUSTED_KEYS,
            log=lambda msg: print(msg, flush=True),
        )
        # 上一次替换的结果（成功清理备份 / 失败提示用户），在首次启动或升级后第一次运行时可见
        result = self.updater.consume_update_result()
        if result and not result.get("ok"):
            messagebox.showwarning(
                "上次更新失败",
                f"更新未完成（{result.get('status')}），已尽量回滚到旧版本。\n"
                f"详情见 {self.updater.log_file}",
            )
        self.updater.cleanup()
        threading.Thread(target=self._check_worker, daemon=True).start()

    def poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "manifest":
                    self.ask_update(payload)
                elif kind == "message":
                    title, text, level = payload
                    self.updating = False  # 失败/取消后恢复窗口关闭能力
                    if level == "error":
                        messagebox.showerror(title, text)
                    elif level == "info":
                        messagebox.showinfo(title, text)
                    else:
                        messagebox.showwarning(title, text)
                elif kind == "done":
                    # 替换脚本已启动：主线程退出 mainloop 后立刻 os._exit(0)
                    self.updating = True
                    self.exit_code = 0
                    self.root.destroy()
                    return
        except queue.Empty:
            pass
        self.root.after(100, self.poll_events)

    def ask_update(self, manifest: dict) -> None:
        text = f"发现新版本 {manifest['version']}（当前 {APP_VERSION}）\n\n{manifest.get('notes', '')}"
        if manifest.get("mandatory"):
            ok = messagebox.askokcancel("强制更新", text + "\n\n此版本为强制更新，将立即下载并重启。")
        else:
            ok = messagebox.askyesno("发现新版本", text + "\n\n现在更新并重启？")
        if not ok:
            if manifest.get("mandatory"):
                self.exit_code = 0
                self.root.destroy()
            return
        self.updating = True
        threading.Thread(target=self._download_worker, daemon=True).start()

    # ------------------------------------------------------------ 工作线程（不碰 Tk）
    def _check_worker(self) -> None:
        assert self.updater is not None
        try:
            manifest = self.updater.check()
        except Exception as exc:  # check() 约定不抛异常，这里再兜底
            print(f"[update] 检查更新异常: {exc}", flush=True)
            return
        if manifest:
            self.events.put(("manifest", manifest))

    def _download_worker(self) -> None:
        assert self.updater is not None
        try:
            def progress(done: int, total: int):
                if total:
                    print(f"下载中 {done}/{total}（{done * 100 // total}%）", flush=True)
                else:
                    print(f"下载中 {done}", flush=True)
                return True  # 返回 False 可取消下载

            self.updater.download_and_install(progress=progress)
        except UpdateCancelled:
            self.events.put(("message", ("已取消", "已取消更新。", "info")))
            return
        except Exception as exc:
            self.events.put(("message", ("更新失败", str(exc), "error")))
            return
        self.events.put(("done", None))


def main() -> None:
    root = tk.Tk()
    app = UpdateApp(root)
    root.mainloop()
    if app.updater is not None and app.exit_code == 0 and app.updating:
        # install() 已启动替换脚本；必须立刻退出进程，脚本才会覆盖文件并重启
        os._exit(0)
    sys.exit(app.exit_code)


if __name__ == "__main__":
    main()