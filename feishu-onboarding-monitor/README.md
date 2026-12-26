# 飞书入职名单自动提醒（本地版）

一个在**自己电脑上**运行的小工具：每天自动读取飞书在线表格里的入职名单，在提醒弹窗里告诉你**明天谁入职**、**本周入职人数和具体日期**，也可以选择推送到飞书群自定义机器人。

- **不用申请飞书管理员权限**：自动导出模式直接复用你本机的飞书网页登录态，像人一样打开在线文档并导出 Excel。
- **数据留在本机**：名单解析、去重状态、日志都在本地，不上传第三方服务器。
- **每天一条清晰的提醒**：桌面弹窗标题直接显示「本周入职 N 人」，正文按日期列出名单。
- **没有飞书账号也能先试**：内置模拟数据与离线单元测试，配置前可以先看效果。

> 适合谁：每天需要关注新人入场/入职安排的 HR、项目经理、团队负责人，以及不想为一个小提醒去申请企业应用权限的个人用户。
>
> 本项目面向 Windows 10/11 桌面环境开发与验证。

---

## 目录

- [功能特性](#功能特性)
- [工作原理](#工作原理)
- [三种数据来源](#三种数据来源)
- [环境要求](#环境要求)
- [安装](#安装)
- [快速开始：自动导出模式（推荐，无需管理员）](#快速开始自动导出模式推荐无需管理员)
- [提醒规则与手动触发](#提醒规则与手动触发)
- [配置说明](#配置说明)
- [方式二：手动导出 Excel 的本地模式](#方式二手动导出-excel-的本地模式)
- [定时运行（Windows 计划任务）](#定时运行windows-计划任务)
- [飞书群机器人推送](#飞书群机器人推送)
- [方式三：飞书开放平台 API 模式（可选）](#方式三飞书开放平台-api-模式可选)
- [隐私与安全：上传 GitHub 前必读](#隐私与安全上传-github-前必读)
- [常见问题排查](#常见问题排查)
- [测试](#测试)
- [项目结构](#项目结构)
- [参与贡献](#参与贡献)
- [License](#license)

---

## 功能特性

| 功能 | 说明 |
| --- | --- |
| 自动导出飞书在线表格 | 用 Playwright 驱动本机 Edge，打开在线表格，通过页面菜单导出 `.xlsx` |
| 本地解析 Excel / CSV | 自动定位表头、识别多种日期格式（含 Excel 序列号）、按状态过滤 |
| 明日入职提醒 | 入职日期为明天的人员，每人每个日期只提醒一次 |
| 本周入职摘要 | 统计本周（周一至周日，可配置）全部入职人员，按日期分组展示名单 |
| 弹窗显示人数 | 弹窗标题显示「本周入职 N 人」，正文按 `MM-DD（周X）` 分组 |
| 每日提醒 / 手动补发 | 默认每天提醒一次本周摘要；`--force-weekly` 可随时再次弹窗 |
| 桌面通知 | 优先 Windows Toast；无包标识环境自动回退到 WScript 弹窗（约 15 秒自动关闭） |
| 飞书群机器人 | 可选，支持自定义机器人加签密钥；也支持环境变量提供密钥 |
| 运行日志 | 导出、提醒、失败原因全部写入 `logs/`，方便排查 |
| 自动定时 | 附带 `register_task.ps1`，一键注册当前用户的每日计划任务 |
| 零管理员权限 | 自动模式只需普通用户权限和本机已安装的 Edge |

---

## 工作原理

```text
飞书在线表格
   │
   ├─ auto 模式：Playwright + 本机 Edge 登录态 ──> 导出 .xlsx 到 Downloads
   ├─ local 模式：手动从飞书导出 .xlsx / CSV ────> 放进本地目录
   └─ api 模式： 企业自建应用 + 开放平台接口 ─────> 直接读取记录
                         │
                         ▼
           local_monitor.py / monitor.py
             解析列、日期、状态，与 state*.json 对比
                         │
                         ▼
        桌面弹窗（Windows Toast / WScript） 和/或 飞书群机器人
                         │
                         ▼
                  写入 logs/ 运行日志
```

- **去重状态**保存在 `state.local.json`（本地/自动模式）或 `state.json`（API 模式），只记录哈希键和日期，不保存手机号明文。
- **自动导出**的浏览器登录态单独保存在项目内的 `browser_profile/` 目录，不会读取或修改你日常使用的浏览器资料。它等同于你的飞书登录凭证，**绝对不要上传**。

---

## 三种数据来源

| 模式 | 适合场景 | 是否需要飞书管理员 | 需要配置 | 提醒口径 |
| --- | --- | --- | --- | --- |
| `auto` 自动导出（推荐） | 只有在线文档页面访问权限，不想申请应用 | 否 | `online_config.json` + `local_config.json` | 明天入职 + 本周摘要 |
| `local` 本地文件 | 系统能访问的导出目录，或已有每日导出文件 | 否 | `local_config.json` | 明天入职 + 本周摘要 |
| `api` 开放平台 | 企业允许创建自建应用，想要最稳定的接口 | 通常需要应用创建/审批权限 | `config.json` | 新增记录 + 当天/未来 N 天入职 |

三种模式可以同时使用，也可以只部署其中一种。**大多数个人用户直接从 `auto` 模式开始即可。**

---

## 环境要求

- Windows 10 / 11
- Python 3.10 及以上（开发和实测环境为 Python 3.15.3）
- 自动导出模式需要本机安装 Microsoft Edge（默认使用系统 `msedge` 通道）；其他模式不需要浏览器
- 能访问 `*.feishu.cn` 的网络环境
- 普通用户权限即可，不需要管理员

---

## 安装

```powershell
git clone <你的仓库地址> feishu-onboarding-monitor
cd feishu-onboarding-monitor
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

如果 PowerShell 不允许激活虚拟环境，可先执行 `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned`，或者不激活、直接用 `.\.venv\Scripts\python.exe` 运行下文命令。

> **不想用虚拟环境？** 也可以 `pip install --user -r requirements.txt`，仍然不需要管理员权限。
>
> 自动导出模式默认使用本机 Edge（`browser_channel: "msedge"`），不需要运行 `playwright install`。如果你的机器没有 Edge，可安装 Edge，或执行 `python -m playwright install chromium` 后把 `browser_channel` 改为 `"chromium"`。

---

## 快速开始：自动导出模式（推荐，无需管理员）

### 1. 准备配置文件

```powershell
Copy-Item online_config.example.json online_config.json
Copy-Item local_config.example.json local_config.json
```

编辑 `online_config.json`，至少填写在线文档链接：

```json
{
  "doc_url": "https://your-tenant.feishu.cn/wiki/XXXXXXXX",
  "sheet_name": "",
  "download_dir": "",
  "download_filename": "入职名单_auto.xlsx",
  "local_config": "local_config.json"
}
```

- `doc_url` 填浏览器地址栏里飞书在线表格 / 知识库（wiki）页面的完整链接即可。
- `download_dir` 留空时保存到当前用户的 `Downloads` 目录。
- 路径中的反斜杠必须写成 `\\`，或者直接使用正斜杠 `C:/Users/you/Downloads`、`~/Downloads`。**只写一个 `\` 会导致 JSON 解析失败（`Invalid \escape`）。**

编辑 `local_config.json`，让 `columns` 里的列名和你的表格表头**完全一致**：

```json
{
  "file_pattern": "入职名单*.xlsx",
  "sheet_name": "",
  "columns": {
    "name": "姓名",
    "date": "预计入场日期",
    "status": "人选状态",
    "position": "岗位名称",
    "department": "",
    "employee_id": "",
    "phone": "联系电话"
  }
}
```

- `file_pattern` 要和自动导出的 `download_filename` 匹配；默认 `入职名单*.xlsx` 能匹配 `入职名单_auto.xlsx`。
- `sheet_name` 指定读取工作簿里的哪张工作表；留空则读取第一张可见工作表。导出文件里包含多张表时，请填目标工作表的名称。
- 没有的列留空字符串即可；`department`、`employee_id`、`phone` 都是可选的，只用于区分同名人员和生成哈希键。
- 日期列支持 `2026-12-25`、`2026/12/25`、`20261225`、Excel 日期序列号、时间戳以及省略年份的 `12/25`（按当年推断）。日期为空的记录（例如 `offer中`）不会触发提醒。

> 提示：列名映射不对时，程序会直接报错并列出实际表头，照着改成你表格里的真实列名即可。

### 2. 首次登录（只需一次）

```powershell
python -X utf8 auto_fetch.py --config online_config.json --login
```

会弹出一个带界面的 Edge 窗口，这是本项目独立的浏览器配置目录。请在这个窗口里完成飞书登录（扫码或账号密码）。检测到文档加载完成后窗口会自动关闭，登录态保存在 `browser_profile/`。

也可以一步完成「写入链接 + 登录」：

```powershell
python -X utf8 auto_fetch.py --setup --url "https://your-tenant.feishu.cn/wiki/XXXXXXXX"
```

### 3. 预览（不发送提醒、不写状态）

```powershell
python -X utf8 auto_fetch.py --config online_config.json --dry-run --show-rows --verbose
```

你会看到：打开页面 → 点击左上角菜单完成导出 → 读出人员列表 → 打印明天的入职人数、本周入职人数和分组名单。此时**不会弹窗、不会推送、不会写状态文件**。

想亲眼看浏览器操作过程，加 `--headed`：

```powershell
python -X utf8 auto_fetch.py --config online_config.json --dry-run --show-rows --headed --verbose
```

脚本走的菜单路径是（飞书在线表格左上角）：

```text
菜单 → 表格 → 下载为 → 本地 Excel 表格(.xlsx)
```

导出完成后会先把文件保存到项目临时目录并校验是合法的 `.xlsx`，再复制到 `download_dir` 下的 `download_filename`，然后调用 `local_monitor.py --config local_config.json` 发送提醒。

### 4. 正式运行一次

```powershell
python -X utf8 auto_fetch.py --config online_config.json --verbose
```

桌面会弹出提醒；同一天内重复运行不会重复发送本周摘要和已经发过的明日提醒。

### 5. 注册每天自动运行

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode auto -RunAt 08:30
```

- 任务名：`FeishuOnboardingMonitorAuto`
- 默认时间：每天 `08:30`，可用 `-RunAt "09:00"` 修改
- 以当前用户身份、普通权限运行，不要求管理员
- 立即试跑：`powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode auto -RunNow`
- 查看状态：`powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode auto -Status`
- 删除任务：`powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode auto -Unregister`

> 计划任务使用「仅在用户登录时运行」（Interactive）身份：电脑需开机且该用户已登录桌面，弹窗才能显示；如果到点时未登录，设置了「错过计划后尽快启动」，会在下次登录后补跑一次。运行时请保持网络可用，且不要锁屏/休眠到无法运行。**请确保任务运行前已经通过 `--login` 登录过。**

### 自动导出模式什么时候需要重新登录

飞书登录态过期、修改密码、或页面提示重新登录时，运行 `python -X utf8 auto_fetch.py --config online_config.json --login` 重新登录一次即可。

---

## 提醒规则与手动触发

### 默认提醒逻辑

以每个自然日为一次运行：

1. **明日入职提醒**：入职日期等于明天的合格人员。每个人每个入职日期只提醒一次（`advance_notified`），哪怕明天入职的人昨天已经提醒过，也不会重复发。
2. **本周入职摘要**：统计本周 `week_start` 到 `week_end` 之间的全部合格人员（包括本周已经入职、今天入职、未来几天入职的），按日期分组显示，标题和正文都给出人数。**每天提醒一次**（`weekly_digest_date` 记录最近发送日期）。
3. 默认 `notify_when_no_onboarding: true`：即使本周 0 人也发送一条「本周入职：共 0 人」的摘要，让你确认脚本活着；设为 `false` 后无人时保持安静。
4. 规则计算只依赖入职日期和状态过滤，**不会把每一条新增记录单独当作提醒**（如需新增记录提醒，请使用 API 模式）。

典型的弹窗效果：

```text
入职提醒 12-23｜本周入职 3 人

【入职提醒】2026-12-23 周三

📅 本周入职（2026-12-21 ~ 2026-12-27）：共 3 人
  【12-23】
    • 张三 ｜ 后端工程师 ｜ 已入场
  【12-25】
    • 李四 ｜ 产品经理 ｜ 待入场
    • 王五 ｜ UI 设计师 ｜ 待入场
```

有明天入职的人时，文本最前面还会出现：

```text
⏰ 明日入职（2026-12-24，提前 1 天）：1 人
  • 张三 ｜ 后端工程师 ｜ 已入场
```

### 手动立即弹窗 / 补发本周摘要

想不等到明天、现在立刻再看一次本周入职人数和具体日期：

```powershell
python -X utf8 local_monitor.py --config local_config.json --force-weekly --verbose
```

- 会忽略「今天已发送过本周摘要」的标记，立即补发一次；**不会重发明日入职提醒**。
- 先预览再发：加 `--dry-run`，不会弹窗也不会改状态。
- `--force-weekly` 要求 `rules.weekly_digest` 为 `true`，否则会提示配置错误。
- 自动模式刚更新过在线表格时，可以先只导出最新文件再手动补发：
  ```powershell
  python -X utf8 auto_fetch.py --config online_config.json --export-only --verbose
  python -X utf8 local_monitor.py --config local_config.json --force-weekly --verbose
  ```

其他常用参数（`local_monitor.py`）：

| 参数 | 作用 |
| --- | --- |
| `--config PATH` | 指定本地配置文件，默认脚本目录下 `local_config.json` |
| `--file PATH` | 本次临时指定名单文件（`.xlsx` / `.csv`），覆盖配置中的目录匹配 |
| `--dry-run` | 只打印预览：不发送通知、不写状态文件 |
| `--show-rows` | 打印解析到的所有人员记录，核对表头与日期 |
| `--as-of YYYY-MM-DD` | 以指定日期作为「今天」，用于测试/补跑（状态文件仍会按该日期记录） |
| `--force-weekly` | 忽略今日已发送标记，立即补发本周摘要 |
| `--test-notify` | 向已配置的通知通道发一条测试通知 |
| `--verbose` | 输出更详细的日志 |

---

## 配置说明

### `local_config.json`（本地解析与提醒）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `local_file` | `""` | 非空时固定读取这个文件；留空则从 `local_dir` 里按 `file_pattern` 找最新匹配文件 |
| `local_dir` | `"~/Downloads"` | 名单文件所在目录，支持 `~` 和正斜杠路径 |
| `file_pattern` | `"入职名单*.xlsx"` | 文件名通配符；自动跳过 `~$` 开头的 Office 锁文件；支持 `.xlsx` / `.csv` |
| `sheet_name` | `""` | 要读取的工作表名；留空取第一张可见工作表 |
| `columns.name` | `"姓名"` | 姓名列，表头必须在数据前部能被找到 |
| `columns.date` | `"预计入场日期"` | 入职日期列，必须存在（否则报错并列出实际表头） |
| `columns.status` | `"人选状态"` | 人选状态列，可选 |
| `columns.position` | `"岗位名称"` | 岗位列，可选，用于展示 |
| `columns.department` / `employee_id` / `phone` | `""` / `""` / `"联系电话"` | 可选；参与生成记录哈希，手机号不会写入状态文件或提醒正文 |
| `rules.remind_day_before` | `true` | 是否发送「明日入职」提醒 |
| `rules.weekly_digest` | `true` | 是否发送本周入职摘要（每天一次） |
| `rules.week_start` | `"monday"` | 一周的起始日：`monday` 或 `sunday` |
| `rules.include_statuses` | `[]` | 只统计这些人选状态，例如 `["待入场", "已入场"]`；空数组表示不按状态过滤 |
| `rules.notify_when_no_onboarding` | `true` | 本周无人时是否仍发送「本周入职 0 人」摘要 |
| `notify.desktop` | `true` | 是否使用桌面弹窗 |
| `notify.feishu_webhook` | `""` | 飞书群自定义机器人地址，留空不启用 |
| `notify.feishu_secret` | `""` | 自定义机器人加签密钥，可选 |
| `state_file` | `"state.local.json"` | 去重状态文件路径 |
| `log_file` | `"logs/local_monitor.log"` | 日志路径 |

### `online_config.json`（只用于自动导出浏览器流程）

| 字段 | 默认值 | 说明 |
| --- | --- | --- |
| `doc_url` | 必填 | 飞书在线表格 / wiki 页面链接 |
| `sheet_name` | `""` | 仅用于页面就绪判断的提示；留空时依赖页面通用元素判断，推荐留空 |
| `download_dir` | `""` → `~/Downloads` | 导出文件保存目录 |
| `download_filename` | `"入职名单_auto.xlsx"` | 导出文件名；应能被 `local_config.json` 的 `file_pattern` 匹配 |
| `local_config` | `"local_config.json"` | 导出成功后交给哪个本地配置解析和提醒 |
| `profile_dir` | `"browser_profile"` | 独立浏览器资料目录（登录态），不要提交 |
| `browser_channel` | `"msedge"` | Playwright 浏览器通道：`msedge` / `chrome` / `chromium` 等 |
| `browser_executable` | `""` | 可选，手动指定浏览器可执行文件路径 |
| `headless` | `true` | 日常自动运行用无界面模式；首次 `--login` 或 `--headed` 会显示窗口 |
| `login_timeout_seconds` | `300` | `--login` 交互登录等待上限 |
| `page_ready_timeout_seconds` | `90` | 无界面运行时等待文档加载的上限 |
| `download_timeout_seconds` | `120` | 等待下载的总超时；期间没等到下载会自动重试菜单流程 |
| `local_monitor_timeout_seconds` | `180` | 子进程 `local_monitor.py` 超时 |
| `allow_local_test_url` | `false` | 仅本地模拟页面测试时设为 `true`，生产请保持 `false` |
| `menu` | 见示例文件 | 各菜单项文字正则，飞书改版导致找不到按钮时在这里调整 |

`auto_fetch.py` 常用参数：

| 参数 | 作用 |
| --- | --- |
| `--setup --url URL` | 写入 `doc_url` 并进入首次登录流程 |
| `--login` | 打开有界面浏览器完成登录/刷新登录态 |
| `--dry-run` | 导出文件并调用 `local_monitor.py --dry-run`，不弹窗、不写状态 |
| `--show-rows` | 把子进程显示人员记录的输出写入控制台/日志 |
| `--as-of YYYY-MM-DD` | 以指定日期预览/计算提醒 |
| `--export-only` | 只导出，不调用提醒 |
| `--headed` | 显示浏览器窗口，便于观察自动化过程 |
| `--download-timeout N` | 覆盖下载等待总超时（秒） |
| `--config PATH` / `--verbose` | 指定配置 / 详细日志 |

---

## 方式二：手动导出 Excel 的本地模式

如果自动操作浏览器不适合你的环境，或者你每天已经手动下载名单，可以只用本地模式。

1. 打开飞书在线表格，依次点击 `菜单 → 表格 → 下载为 → 本地 Excel 表格(.xlsx)`，保存到固定目录（例如 `Downloads`）。
2. 复制并编辑 `local_config.json`（可参考[快速开始第 1 步](#1-准备配置文件)）。如果文件名不是 `入职名单*.xlsx`，修改 `file_pattern`；如果文件名固定，也可以直接填 `local_file`。
3. 预览：

   ```powershell
   python -X utf8 local_monitor.py --config local_config.json --show-rows --dry-run
   ```

4. 正式运行：

   ```powershell
   python -X utf8 local_monitor.py --config local_config.json --verbose
   ```

5. 注册每日任务（默认任务名 `FeishuOnboardingMonitor`、09:00）：

   ```powershell
   powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode local -RunAt 09:00
   ```

本地模式每次取目录中**最新修改**的匹配文件。后缀支持 `.xlsx` 和 `.csv`（CSV 自动识别 UTF-8/带 BOM/UTF-16/GB18030 编码和常见分隔符）。

---

## 定时运行（Windows 计划任务）

`register_task.ps1` 的参数：

| 参数 | 说明 |
| --- | --- |
| `-Mode auto \| local \| api` | 选择模式；默认 `local`。`auto` 默认任务名 `FeishuOnboardingMonitorAuto`、08:30、额外 `--verbose`、超时 15 分钟；`local`/`api` 默认任务名 `FeishuOnboardingMonitor`、09:00、超时 10 分钟 |
| `-RunAt HH:mm` | 每天运行时间，例如 `08:30` |
| `-TaskName NAME` | 自定义任务名；自定义后请用同一 `-TaskName` 查询/删除 |
| `-ConfigPath PATH` | 自定义配置文件路径；默认使用脚本目录下对应模式的配置文件 |
| `-PythonExe PATH` | 指定 `python.exe`；默认从 PATH 查找并解析成真实解释器路径，任务中优先使用同目录的 `pythonw.exe` 避免黑窗口 |
| `-ExtraArgs "..."` | 额外命令行参数；`auto` 模式默认 `--verbose` |
| `-Status` / `-RunNow` / `-Unregister` | 查看状态 / 立即试跑 / 删除任务 |

脚本使用当前用户身份、普通权限、交互式登录运行，并设置：错过计划后尽快启动、允许使用电池时运行、不因切换到电池而停止、同一任务不并发。注册失败时会给出在图形界面手动创建任务的提示（程序填 `pythonw.exe`，参数填 `"<目录>\auto_fetch.py" --config "<目录>\online_config.json" --verbose`）。

- 自动模式：`-Mode auto`，任务名 `FeishuOnboardingMonitorAuto`
- 本地模式：`-Mode local`，任务名 `FeishuOnboardingMonitor`
- API 模式：`-Mode api`，任务名 `FeishuOnboardingMonitor`

> 如果你的环境不允许脚本访问任务计划程序（例如受限容器、非交互会话、公司策略），请在普通 Windows 桌面 PowerShell 中运行，或按提示在「任务计划程序」图形界面中手动创建。也不要用系统管理员账号替其他用户注册后误以为它会在你的桌面弹窗。

---

## 飞书群机器人推送

桌面弹窗之外，还可以把提醒发到飞书群：

1. 在目标群聊设置中添加「自定义机器人」，复制 Webhook 地址。
2. 编辑 `local_config.json` 的 `notify` 字段：

   ```json
   "notify": {
     "desktop": true,
     "feishu_webhook": "https://open.feishu.cn/open-apis/bot/v2/hook/你的hook标识",
     "feishu_secret": "你的加签密钥（没开启加签就留空）"
   }
   ```

3. 不想把密钥写进文件，可以使用环境变量（优先级更高）：`FEISHU_WEBHOOK`、`FEISHU_WEBHOOK_SECRET`。
4. 先测试：`python -X utf8 local_monitor.py --config local_config.json --test-notify`。

发送的消息正文与桌面弹窗一致。如果所有启用通道都失败，本次运行会以非零退出码结束，并且**不会把这次提醒记为已发送**，下次运行会补发。

---

## 方式三：飞书开放平台 API 模式（可选）

适合能创建企业自建应用、希望直接通过接口读取而不依赖浏览器页面的团队。它使用独立的 `monitor.py` 与 `config.json`，提醒口径是：**发现新增记录**、**今天/未来 N 天入职**。

1. 在飞书开放平台创建企业自建应用，获取 `app_id`、`app_secret`。
2. 为应用开通并发布读取云文档/电子表格/多维表格/知识库（按你的文档类型）所需的权限，并把目标文档共享给应用（具体权限名称和审批要求以飞书开放平台当前文档和企业策略为准）。
3. 复制 `config.example.json` 为 `config.json`，填写 `doc_url`、`app_id`、`app_secret` 以及列名映射 `columns`。
4. 用 `monitor.py` 预览/运行：

   ```powershell
   python -X utf8 monitor.py --config config.json --show-rows --dry-run
   python -X utf8 monitor.py --config config.json --init       # 只建立基线，不发送提醒
   python -X utf8 monitor.py --config config.json --verbose    # 正式运行
   ```

`config.json` 主要字段：

| 字段 | 说明 |
| --- | --- |
| `doc_url` | 飞书电子表格 / 多维表格 / 文档 / wiki 链接 |
| `app_id` / `app_secret` | 企业自建应用凭证（也可用环境变量 `FEISHU_APP_ID` / `FEISHU_APP_SECRET`） |
| `columns` | `name`、`date`、`department`、`position`、`employee_id`，默认 `姓名` / `入职日期` / `部门` / `岗位` / `工号` |
| `rules.notify_new_rows` | 表格里出现此前没见过的记录时提醒 |
| `rules.notify_onboarding_today` | 入职日期为今天（或未来 `upcoming_days` 天内）时提醒 |
| `rules.upcoming_days` | 提前几天提醒；`0` 表示仅入职当天 |
| `rules.first_run_silent` | 首次运行只建立基线，不把历史记录当新增刷屏 |
| `notify` | `desktop` / `feishu_webhook` / `feishu_secret` |
| `state_file` / `log_file` / `sheet_max_rows` | 状态文件、日志、电子表格最多读取行数 |

常用参数：`--dry-run`、`--init`、`--show-rows`、`--test-notify`、`--as-of YYYY-MM-DD`、`--mock-file mock_data.json`、`--verbose`。无凭证时可先用模拟数据体验：`python -X utf8 monitor.py --config config.example.json --mock-file mock_data.json --dry-run --show-rows`。

注册每日任务：`powershell -NoProfile -ExecutionPolicy Bypass -File .\register_task.ps1 -Mode api -RunAt 09:00`。

> API 模式依赖飞书开放平台接口与权限配置，代码内已实现电子表格、多维表格、docx 表格与 wiki 节点解析，但不同租户的权限策略不同；若接口返回权限错误，请以飞书开放平台文档和错误码为准。

---

## 隐私与安全：上传 GitHub 前必读

这个工具会接触**真实员工名单**，请务必遵守以下约定：

1. **不要提交任何真实数据或凭证**。`.gitignore` 已忽略：
   - `config.json`、`local_config.json`、`online_config.json`（含文档链接、路径、可能含应用/机器人密钥）
   - `browser_profile/`（含飞书 Cookie，等同账号登录权限）
   - `state*.json`、`logs/`
   - `*.xlsx`、`*.csv`（原始导出通常含手机号等个人信息）
   - `.run_tmp/`、`.test_tmp/` 等临时目录与 `vendor/`
2. **日志里有真名**：`logs/local_monitor.log` 会记录完整提醒正文（姓名、岗位、状态）以便弹窗被截断时回看；失败截图也可能包含页面内容。排障时请打码后再公开。
3. **工具本身的隐私处理**：本地模式状态文件只保存 `loc-` 开头的哈希键和日期，手机号不写入状态文件、不进入提醒正文；但原始 Excel/CSV 是你自己保存的，请妥善保管。
4. **上传前自检**（在仓库根目录执行）：

   ```powershell
   git status --short
   git ls-files
   ```

   确认上述敏感文件都不在待提交列表或已跟踪文件里。如果曾经误提交，后续删除文件并不能清除 Git 历史，需要改写历史或作废旧凭证/退出浏览器登录态。
5. 本项目不会把名单发送到任何第三方服务；只有你主动配置的飞书群机器人会收到提醒内容。

---

## 常见问题排查

| 现象 | 处理 |
| --- | --- |
| JSON 报错 `Invalid \escape` | Windows 路径反斜杠写成了单 `\`；改成 `C:/Users/...` 或 `C:\\Users\\...`，`~/Downloads` 也可 |
| 提示 `飞书登录态已失效或尚未登录` | 运行 `python -X utf8 auto_fetch.py --config online_config.json --login` 重新登录；手动操作页面后仍无效时删除 `browser_profile/` 再登录（等于退出登录态，需重新扫码） |
| 找不到菜单 / 等浏览器下载超时 | 飞书页面可能改版或加载慢。用 `--headed --verbose` 观察，日志会列出看到过的按钮文字，失败时在 `logs/` 留下截图；按实际界面调整 `online_config.json` 的 `menu` 正则（`main_menu`、`sheet_menu`、`download_as`、`excel` 等）。脚本在总超时内会自动重试菜单流程 |
| 导出成功但没提醒 / 读到了旧文件 | 检查 `download_dir`、`download_filename` 与 `file_pattern` 是否匹配；用 `python -X utf8 local_monitor.py --config local_config.json --show-rows --dry-run` 看解析结果；也可用 `--file 具体路径` 指定文件 |
| 报错找不到日期列 / 找不到姓名列 | `columns.name`、`columns.date` 与表头不一致，或 `sheet_name` 不是目标工作表。错误信息会列出实际表头，照着修改 |
| 今天没弹窗 / 没有重复弹 | 默认同一提醒每天只发一次，且只发「明天入职」和「本周摘要」。用 `--force-weekly` 立即补发本周摘要；如确实要从头重发，可关闭程序后备份并删除 `state.local.json`（会丢失去重历史，谨慎操作） |
| 弹窗一闪而过或没看到 | Toast 不可用时会回退到 WScript 弹窗，约 15 秒后自动关闭；请查看 `logs/local_monitor.log` 中的提醒正文。无交互桌面会话无法显示弹窗，可改用飞书群机器人 |
| 提示没有启用任何通知通道 | `local_config.json` 中设置 `"desktop": true`，或填写 `feishu_webhook`。注意 JSON 布尔值是小写 `true`/`false`，不要加引号或拼成 `Flase` |
| 计划任务没有按预期运行 | 先运行 `register_task.ps1 -Mode auto -Status` 查看状态，再用 `-RunNow` 试跑并看 `logs/auto_fetch.log` 与 `logs/local_monitor.log`。确认任务名与模式对应、电脑在运行时间点已登录该用户、浏览器登录态有效 |
| Python 计划任务返回异常退出码 120 | 这是无控制台的 `pythonw` 启动子进程时标准输出句柄无效导致的；项目已将子进程输出重定向并通过日志记录，请使用本仓库版本 |
| 依赖安装失败（`No module named playwright` 等） | 确认已用运行脚本的同一个 Python 执行 `pip install -r requirements.txt`；虚拟环境请用 `.\.venv\Scripts\python.exe -m pip ...` |

更多运行信息见 `logs/auto_fetch.log`、`logs/local_monitor.log`、`logs/monitor.log`。

---

## 测试

仓库内置 59 项离线单元测试（40 项 API 模式 + 19 项本地/提醒模式），不访问真实飞书、不发送真实通知、不修改你的真实状态文件：

```powershell
python -X utf8 -m unittest discover -s tests -v
```

测试覆盖：列名映射、日期格式、CSV/XLSX 解析、最新文件选择、提醒计算、状态去重、`--force-weekly` 重复发送、弹窗标题/正文人数与日期、空周处理、通知通道失败、配置校验、mock 飞书接口等。

说明：浏览器自动导出流程（`auto_fetch.py` 与真实飞书页面交互）依赖飞书页面 UI，无法在离线单元测试中覆盖；它已在开发环境中对真实在线表格完成端到端验证，但飞书改版后菜单文字可能需要按上文调整正则。

---

## 项目结构

```text
feishu-onboarding-monitor/
├─ auto_fetch.py                 # 自动导出模式：Playwright 操作浏览器导出后调用本地提醒
├─ local_monitor.py              # 本地/自动模式：解析 Excel/CSV、计算提醒、桌面/飞书通知
├─ monitor.py                    # API 模式：飞书开放平台读取与通知（也被 local_monitor 复用通知）
├─ register_task.ps1             # 注册/管理 Windows 每日计划任务（auto/local/api）
├─ run.bat                       # 手动运行 API 模式的批处理入口
├─ run_auto.bat                  # 手动运行自动导出模式的批处理入口
├─ run_local.bat                 # 手动运行本地/自动提醒解析的批处理入口
├─ online_config.example.json    # 自动导出配置示例
├─ local_config.example.json     # 本地解析配置示例
├─ config.example.json           # API 模式配置示例
├─ mock_data.json                # API 模式的离线模拟数据
├─ requirements.txt              # Python 依赖
├─ tests/
│  ├─ test_monitor.py            # API 模式单元测试
│  └─ test_local_monitor.py      # 本地解析与提醒单元测试
├─ .github/workflows/tests.yml   # GitHub Actions 自动跑测试
├─ CHANGELOG.md                  # 版本记录
├─ UPLOAD_TO_GITHUB.md           # 初次上传 GitHub 的步骤清单
└─ .gitignore                    # 防止凭证、登录态与真实名单被提交
```

运行时才会生成（已被 `.gitignore` 忽略）：`online_config.json`、`local_config.json`、`config.json`、`browser_profile/`、`state.local.json`、`state.json`、`logs/`、`.run_tmp/` 以及导出/下载的 `.xlsx`。

---

## 参与贡献

欢迎提 Issue 或 Pull Request：飞书页面菜单文字变化、不同导出版本的表头差异、日期格式兼容、其他桌面通知通道等都很有价值。提交前请：

1. 运行 `python -X utf8 -m unittest discover -s tests -v` 并确保通过；
2. 不包含真实名单、截图中的真实姓名/手机号、真实文档链接或凭证；
3. 修改提醒文案时同步更新测试与 README 示例。

---

## License

[MIT](LICENSE)
