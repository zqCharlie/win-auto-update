"""Tkinter 主程序接入 AutoUpdater 的完整示例（线程安全版）。

使用方式：
  1. 在仓库根目录执行 `python tools/init_project.py --app 你的应用 --github-repo ...`
     （或已有工程用 `--target`），自动生成项目专属 `autoupdate_config.py` / `autoupdate.json`；
  2. 用 `python tools/keygen.py --out keys/update_private.key` 生成签名密钥；
  3. 本示例优先读取 `autoupdate_config.py`（EXE_NAME / APP_NAME / APP_VERSION / MANIFEST_URLS / TRUSTED_KEYS），
     没有生成配置时才回退到下面的占位符；
  4. 正常用 PyInstaller 打包，并把 updater/app_updater.py 与 autoupdate_config.py 一起打进 exe。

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

_ROOT = Path(__file__).resolve().parents[1]
for _p in (str(_ROOT / "updater"), str(_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

try:
    from app_updater import AutoUpdater, UpdateCancelled
except ModuleNotFoundError:  # 直接在仓库里运行时，从 updater/ 导入
    sys.path.insert(0, str(_ROOT / "updater"))
    from app_updater import AutoUpdater, UpdateCancelled

try:
    import autoupdate_config as _cfg
except ImportError:  # 未执行 init_project.py 时回退到示例占位符
    _cfg = None

if _cfg is not None:
    APP_NAME = _cfg.APP_NAME
    EXE_NAME = getattr(_cfg, "EXE_NAME", f"{APP_NAME}.exe")
    APP_VERSION = _cfg.APP_VERSION
    MANIFEST_URLS = list(_cfg.MANIFEST_URLS)
    TRUSTED_KEYS = dict(_cfg.TRUSTED_KEYS)
    STATE_CHANNEL = getattr(_cfg, "STATE_CHANNEL", "stable")
    BACKUP_KEEP_COUNT = getattr(_cfg, "BACKUP_KEEP_COUNT", 3)
    UPDATE_POLICY = getattr(_cfg, "UPDATE_POLICY", "balanced")
else:
    APP_NAME = "YourApp"
    EXE_NAME = "YourApp.exe"
    APP_VERSION = "1.0.0"
    # 示例占位符：先运行 python tools/init_project.py 生成真实配置
    MANIFEST_URLS = [
        "https://gitee.com/<owner>/<repo>/raw/main/update/latest.json",
        "https://github.com/<owner>/<repo>/releases/latest/download/latest.json",
    ]
    TRUSTED_KEYS = {"<key_id>": "<64位十六进制Ed25519公钥>"}
    STATE_CHANNEL = "stable"
    BACKUP_KEEP_COUNT = 3
    UPDATE_POLICY = "balanced"

CHECK_INTERVAL_MS = 6 * 3600 * 1000  # 每 6 小时自动复查一次（避免跨天长期只检查一次）


def _configured() -> bool:
    return all("<" not in u for u in MANIFEST_URLS) and all("<" not in k and "<" not in v for k, v in TRUSTED_KEYS.items())


class UpdateApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.events: queue.Queue[tuple] = queue.Queue()
        self.updating = False
        self.exit_code = 0
        self.updater = None

        root.title(f"{APP_NAME} {APP_VERSION}")
        root.geometry("420x180")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        tk.Label(root, text=f"{APP_NAME}  v{APP_VERSION}", font=("", 14)).pack(pady=(22, 4))
        self.status_var = tk.StringVar(value="正在检查更新…")
        tk.Label(root, textvariable=self.status_var).pack(pady=6)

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
            exe_name=EXE_NAME,
            manifest_urls=MANIFEST_URLS,
            trusted_keys=TRUSTED_KEYS,
            channel=STATE_CHANNEL,
            backup_keep_count=BACKUP_KEEP_COUNT,
            policy=UPDATE_POLICY,
            log=lambda msg: print(msg, flush=True),
        )
        # 上一次替换的结果（成功保留最近备份并清理旧备份 / 失败提示用户），在首次启动或升级后第一次运行时可见
        result = self.updater.consume_update_result()
        if result and not result.get("ok"):
            status = result.get("status", "unknown")
            log_hint = result.get("log") or self.updater.log_file
            if status == "rollback_failed":
                messagebox.showerror(
                    "更新回滚失败（已暂停自动更新）",
                    "更新失败且回滚到旧版本也失败，安装目录状态未知。\n"
                    "已持久化暂停后续自动更新（install_halt），不会自动启动 exe。\n"
                    "请人工检查恢复安装目录后调用 AutoUpdater(...).clear_install_halt() 再重试。\n"
                    f"详情见 {log_hint}",
                )
            elif status == "rolled_back":
                messagebox.showwarning(
                    "上次更新失败，已回滚",
                    "更新未完成，已回滚到旧版本。\n"
                    f"备份目录：{result.get('backup', self.updater.backup_dir)}\n详情见 {log_hint}",
                )
            elif status == "wait_timeout":
                messagebox.showinfo(
                    "已取消上次更新",
                    "旧进程在规定时间内未退出，替换脚本已安全中止，未改动安装目录。\n"
                    f"详情见 {log_hint}",
                )
            else:
                messagebox.showwarning(
                    "上次更新失败",
                    f"更新未完成（{status}），已尽量回滚到旧版本。\n详情见 {log_hint}",
                )
        self.updater.cleanup()
        self._start_check()
        self.root.after(CHECK_INTERVAL_MS, self._periodic_check)

    def _periodic_check(self) -> None:
        if self.updater is not None and not self.updating:
            self._start_check()
        self.root.after(CHECK_INTERVAL_MS, self._periodic_check)

    def _start_check(self) -> None:
        self.status_var.set("正在检查更新…")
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
                    self.status_var.set(title)
                    if level == "error":
                        messagebox.showerror(title, text)
                    elif level == "info":
                        messagebox.showinfo(title, text)
                    else:
                        messagebox.showwarning(title, text)
                elif kind == "status":
                    self.status_var.set(str(payload))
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
            self.events.put(("status", f"发现新版本 {manifest.get('version')}"))
            self.events.put(("manifest", manifest))
            return
        # check() 仅返回 dict|None，用结构化状态区分“已是最新 / 全部源失败 / 抗回滚拒绝 / 退避/节流”
        st = self.updater.get_last_check_status()
        status = st.get("status", "unknown")
        labels = {
            "up_to_date": "已是最新版本",
            "failed": "检查更新失败（所有更新源不可用，稍后自动重试）",
            "rollback_blocked": "已拒绝疑似回滚的更新（安全策略）",
            "backoff": "上次检查失败，处于退避等待中",
            "throttled": "距上次检查时间较短，已跳过",
            "install_not_effective": "上次安装未生效，已暂停自动更新，请重新安装应用",
            "not_checked": "尚未检查",
        }
        self.events.put(("status", labels.get(status, f"未发现更新（{status}）")))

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