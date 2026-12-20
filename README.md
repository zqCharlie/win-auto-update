# Windows exe 自动在线更新（无服务器 · Python / PyInstaller）

不需要后端服务器：更新包和一份 `latest.json` 放在任意「静态可读」的位置，exe 自己完成 **检查 → 下载 → SHA256 校验 → 解压 → 退出 → 脚本替换 → 重启**。支持配置**多个数据源**（例如 Gitee 主源 + GitHub 备源），一个源不可用自动用另一个。

## 目录结构

```
win-auto-update/
├── README.md                        # 本说明：托管选择、接入、发布步骤
├── updater/
│   └── app_updater.py               # 客户端更新模块（单文件，拷进你的工程即可）
├── tools/
│   └── make_release.py              # 发布端脚本：产物打更新 zip + 生成 latest.json
├── examples/
│   └── main_with_autoupdate.py      # Tkinter 主程序接入示例
├── docs/
│   └── 技术方案.md                  # 架构、复用、调整、风险与验收清单
└── .gitignore
```

| 路径 | 作用 |
|---|---|
| `updater/app_updater.py` | 客户端模块，拷进你的工程即可用。纯标准库（Python 3.8+），支持 PyInstaller onefile / onedir |
| `tools/make_release.py` | 发布端脚本：把 PyInstaller 产物打成更新 zip，并生成 `latest.json` |
| `examples/main_with_autoupdate.py` | 主程序接入示例（把 `updater/app_updater.py` 拷到你工程后可直接改 APP_VERSION / MANIFEST_URLS 使用） |
| `docs/技术方案.md` | 技术方案：架构设计、复用方式、调整点与验收清单 |

> 接入时把 `updater/app_updater.py` 拷贝到你自己的工程里，代码里的 `from app_updater import AutoUpdater` 保持不变；下文命令里的 `tools/make_release.py` 也按仓库内相对路径书写。

## 一、更新源放哪（任选其一或多个，都不需要服务器）

| 方案 | 成本 | 说明 |
|---|---|---|
| GitHub Releases | 免费 | 把 `latest.json` 和 zip 作为**同一个 Release 的两个附件**。`manifest_url` 固定写 `https://github.com/<user>/<repo>/releases/latest/download/latest.json`；manifest 里的 `url` 是相对地址，会自动解析成同一 Release 的 zip（GitHub 的 `releases/latest/download/<附件名>` 对任意附件都有效）。国内下载可能较慢 |
| Gitee 发行版 | 免费 | 国内快。社区版附件单文件 ≤ 100MB、单仓库附件总量 ≤ 1GB（见 Gitee 帮助中心《使用配额说明》）。附件下载地址格式为 `https://gitee.com/<owner>/<repo>/releases/download/<tag>/<文件名>`（`<tag>` 是创建发行版时的标签，如 `v1.2.0`）；Gitee 没有 GitHub 那种 `latest/download/<附件>` 固定别名，所以把 `latest.json` 提交进仓库（如 `update/latest.json`），客户端用 raw 地址 `https://gitee.com/<owner>/<repo>/raw/<分支>/update/latest.json`，manifest 里 zip 的 `url` 写成 Gitee 附件的**绝对地址**（用 `tools/make_release.py --url-base` 生成） |
| 阿里云 OSS / 腾讯云 COS / 七牛 等 | 按量计费，小工具一般每月几块钱 | 两个文件上传到同一目录，每次发布覆盖 `latest.json`。国内速度最好、可控（可开防盗链/日志） |
| 公司共享盘 / 内网文件服务器 | 0 | 直接把 `latest.json` 的地址写成 UNC 路径，例如 `\\server\share\MyApp\latest.json`。模块原生支持 UNC 和本地路径，适合内网工具 |
| 本地目录 / `file://` | 0 | 用于自测 |

## 二、多数据源：Gitee 主源 + GitHub 备源

客户端传 `manifest_urls`（列表），按顺序兼顾全部源：

- 每次 `check()` 会依次询问**所有**源，取版本号最高的结果——某个镜像同步滞后时，不会盖住另一个源上更新的版本；
- 某个源超时 / 断网 / 404 / 返回格式错误，只记日志并跳过，不影响其它源；
- 全部源都失败：返回 `None`，且不记节流时间，下次启动会再试；
- 成功后会记住提供最新版的源（`state.preferred_source`），下次优先请求它；
- manifest 里的相对 `url` 相对于**提供该 manifest 的源**解析；Gitee 的 manifest 用绝对 `url`。

Gitee 侧的准备和每版发布步骤：

1. 在 Gitee 建公开仓库（例如 `win-auto-update`），把本仓库代码推上去（`git remote add gitee https://gitee.com/<gitee-user>/win-auto-update.git` 后 `git push gitee main`；若 Gitee 仓库默认分支不是 `main`，下面 raw 地址里的分支名要对应改）。
2. 每次发版执行两条命令（zip 由同一份产物生成，sha256 一致）：

```bat
:: GitHub 版 manifest：url 为相对地址，zip 和 latest.json 作为同一个 Release 的两个附件
python tools/make_release.py --app MyApp --version 1.2.0 --src dist\MyApp --out release

:: Gitee 版 manifest：url 为指向 Gitee 发行版附件的绝对地址
python tools/make_release.py --app MyApp --version 1.2.0 --src dist\MyApp --out release_gitee --url-base https://gitee.com/<gitee-user>/win-auto-update/releases/download/v1.2.0
```

3. Gitee 网页「创建发行版」，标签填 `v1.2.0`，上传 zip 作为附件；把 `release_gitee\latest.json` 提交到 Gitee 仓库的 `update\latest.json`。
4. 客户端这样配置（Gitee 放前面，国内优先走 Gitee，失败自动回落 GitHub）：

```python
manifest_urls = [
    "https://gitee.com/<gitee-user>/win-auto-update/raw/master/update/latest.json",
    "https://github.com/zqCharlie/win-auto-update/releases/latest/download/latest.json",
]
```

说明：

- Gitee raw 地址里的分支名按仓库**实际默认分支**填写：本仓库（`zqcharlie9/win-auto-update`）默认分支是 `master`；GitHub 仓库 `zqCharlie/win-auto-update` 默认分支是 `main`。写错分支会 404。
- 更新源可以任意组合（Gitee、GitHub、OSS、共享盘），多配几个只是多几行地址。
- Gitee 版 zip 超过 100MB 传不上去时，把 Gitee 从列表里去掉，或改用 OSS 作为国内源即可。
- Gitee 的 raw 地址若因缓存晚几分钟才更新，不影响：多源取最高版本，GitHub 源会先把新版本报出来。

## 三、发布新版本

在 Windows 上执行（PyInstaller 产物目录或单文件 exe 均可）：

```bat
:: onedir：--src 指向产物目录（目录里只有一个 exe 时可不写 --exe）
python tools/make_release.py --app MyApp --version 1.2.0 --src dist\MyApp --exe MyApp.exe --notes "修复若干问题"

:: onefile：--src 指向单个 exe
python tools/make_release.py --app MyApp --version 1.2.0 --src dist\MyApp.exe --notes "修复若干问题"

:: 强制更新：低于 1.5.0 的客户端一律 mandatory
python tools/make_release.py --app MyApp --version 2.0.0 --src dist\MyApp --min-version 1.5.0
```

输出在 `release\`：`MyApp-1.2.0-win64.zip` + `latest.json`，把**两个文件上传到同一位置**：

- GitHub：`gh release create v1.2.0 release\MyApp-1.2.0-win64.zip release\latest.json --notes "1.2.0"`
- Gitee：见上一节（zip 传发行版附件，`--url-base` 版 `latest.json` 提交到仓库 `update\latest.json`）
- OSS：`ossutil cp -r release\ oss://<bucket>/MyApp/ --update`

## 四、主程序接入

完整可运行示例见 `examples/main_with_autoupdate.py`（把 `updater/app_updater.py` 拷到你工程根目录后即可直接改造使用）。下面是要点版代码：

```python
import sys
import threading
import tkinter as tk
from tkinter import messagebox

from app_updater import AutoUpdater

APP_VERSION = "1.2.0"
MANIFEST_URLS = [
    "https://gitee.com/<gitee-user>/win-auto-update/raw/master/update/latest.json",
    "https://github.com/zqCharlie/win-auto-update/releases/latest/download/latest.json",
]

root = tk.Tk()

updater = AutoUpdater(
    app_name="MyApp",
    current_version=APP_VERSION,
    manifest_urls=MANIFEST_URLS,   # 也可以只传单个 manifest_url="..."
    log=print,                     # 可换成写日志文件
)

def check_in_background():
    updater.cleanup()                 # 清理上一轮更新残留（新版本启动后生效）
    manifest = updater.check()        # 有新版返回 dict，否则 None；不抛异常
    if manifest:
        root.after(0, lambda: ask_update(manifest))

def ask_update(manifest):
    text = f"发现新版本 {manifest['version']}（当前 {APP_VERSION}）\n\n{manifest.get('notes', '')}"
    if manifest.get("mandatory"):
        ok = messagebox.askokcancel("强制更新", text + "\n\n此版本为强制更新，将立即下载并重启。")
    else:
        ok = messagebox.askyesno("发现新版本", text + "\n\n现在更新并重启？")
    if not ok:
        if manifest.get("mandatory"):
            root.destroy(); sys.exit(0)
        return

    def run_update():
        try:
            def progress(done, total):
                print(f"下载中 {done}/{total}")
                return True
            updater.download_and_install(progress=progress)
        except Exception as exc:
            root.after(0, lambda: messagebox.showerror("更新失败", str(exc)))
            return
        root.after(0, lambda: (root.destroy(), sys.exit(0)))   # 关键：主程序必须退出，bat 才能替换并重启

    threading.Thread(target=run_update, daemon=True).start()

threading.Thread(target=check_in_background, daemon=True).start()
root.mainloop()
```

要点：

- `download_and_install()` / `install()` 返回后**主程序必须立刻退出**（`sys.exit(0)` 或 `os._exit(0)`），替换脚本会等本进程 PID 消失后再覆盖文件、重新启动 exe。
- 下载/解压放在后台线程，别卡界面；进度回调返回 `False` 可取消下载。
- 不想自动重启时用 `updater.install(staging, restart=False)`：退出后只替换，用户下次自己打开就是新版。
- 分开调用也可以：`updater.download(progress)` → `updater.extract()` → `updater.install(staging)`。
- `check()` 返回的 manifest 多了 `source` 字段，表示本次结果来自哪个源（排查用）。

## 五、`latest.json` 字段

| 字段 | 必填 | 说明 |
|---|---|---|
| `version` | 是 | 新版本号，与 `current_version` 按数字逐段比较（`1.10.0 > 1.9.9`） |
| `url` | 是 | zip 地址；相对地址相对于「提供该 manifest 的源」解析，Gitee manifest 用绝对地址 |
| `sha256` | 建议 | 下载后强制校验，不匹配则中止并删除临时文件 |
| `size` | 否 | 字节数，用于进度显示（下载时也会读 `Content-Length`） |
| `exe` | 否 | 安装目录内的 exe 文件名，解压后会校验它存在 |
| `notes` | 否 | 更新说明，展示给用户 |
| `mandatory` | 否 | 强制更新标记 |
| `min_version` | 否 | 当前版本低于它时，客户端自动把本次更新视为强制更新 |

## 六、必须注意的坑

1. **Windows 不允许覆盖正在运行的 exe。** 模块的做法：把新版解压到 `%LOCALAPPDATA%\AppUpdater\<应用名>\staging`，再启动同目录下生成的 `apply_update_*.bat`。bat 用 `tasklist` 轮询等主进程 PID 消失（最多约 60 秒），用 `robocopy /E /PURGE` 覆盖安装目录（失败自动重试 10 轮），再 `start` 新 exe，最后自删。
2. **安装目录要在用户可写位置**，例如 `%LOCALAPPDATA%\Programs\MyApp`，否则覆盖文件需要管理员权限。不要装进 `Program Files`。
3. **用户数据不要放安装目录。** `/PURGE` 会删除新版 zip 里不存在的旧文件（清理废弃 DLL 需要）；配置/数据放 `%APPDATA%` 或 `%LOCALAPPDATA%` 下自己的子目录。
4. **发布包结构**：zip 根层级必须直接包含 exe（onedir 是整个产物目录的内容打包；onefile 是单个 exe）。`tools/make_release.py` 已按此打包。
5. **杀毒软件误报**：程序自动替换自身 exe 容易被 Defender / 国产杀软拦截；面向外部用户长期分发建议做代码签名（EV 或 OV 证书）。对内小范围工具可先加信任目录。
6. **缓存**：请求带 `Cache-Control: no-cache`；但对象存储 / CDN 若开了强缓存，需要给 `latest.json` 设短缓存或刷新 CDN。多源配置下，一个源的缓存滞后会被其他源兜底。
7. **防篡改**：`sha256` 能防下载损坏，但 manifest 和 zip 同处一个可信托管时够用；如果更新源本身可能被改，需要给 manifest 加签名校验。现成方案是 `tufup`（基于 TUF、适配 PyInstaller、仓库可放任意静态托管）。
8. **自测**：先在本机 `python -m http.server` 起目录当更新源，或用本地路径/UNC 作为 `manifest_urls` 的其中一项，把 `APP_VERSION` 调小走一遍全流程；也可以故意写错第一个源，验证会自动落到第二个源。下载 / 校验 / 解压逻辑已用模拟数据跑通；**bat 替换与重启这一步只在 Windows 实机才真正执行**，上线前务必在 Windows 上实测一次（含安装了旧版的机器）。