# Growth-process · IT 运维效率工具集

面向企业桌面运维 / IT 支持日常场景的两个自动化工具：把原本靠人工翻飞书表格、手工维护 Excel 台账和改名图片目录的工作，做成可落地、可追溯、带预览与回滚的本地工具与 Web 应用。

> 两个项目均由本人梳理业务需求与验收标准后独立完成开发、部署与迭代；仓库不含任何真实资产数据、员工名单、企业密钥或管理员密码。

---

## 项目一览

| 项目 | 解决什么问题 | 技术栈 |
| --- | --- | --- |
| [飞书入职名单自动提醒](feishu-onboarding-monitor/) | 每天自动汇总飞书在线表格中的入职名单，弹窗提醒「明天谁入职 / 本周入职几人」，免去人工登录网页逐条翻查 | Python、Playwright、Excel/CSV 解析、Windows 计划任务、飞书群机器人、单元测试 |
| [物序 · 资产管理台](asset-hub/) | 替代手工资产台账：资产入库/领用/导出、二维码批量改名、目录批量改名与撤销、定时自动方案、完整操作日志 | Python Flask、SQLite、Waitress、OpenCV、zxing-cpp、openpyxl、CSRF/CSP |

---

## 1. 飞书入职名单自动提醒

**背景**：新员工入职需提前备好电脑与账号，但入职名单分散在飞书在线表格里，每天人工登录翻查既慢又容易漏。

**做了什么**
- 用 Playwright 驱动本机 Edge 自动导出飞书在线表格，复用已有登录态，**无需申请飞书管理员权限**；
- 本地解析 Excel / CSV，自动识别表头与多种日期格式，按状态过滤、按人按日期去重；
- 桌面弹窗提醒「明日入职人员 + 本周入职人数与日期」，可选推送至飞书群自定义机器人；
- 支持 Windows 计划任务定时运行（`register_task.ps1`），内置离线模拟数据与单元测试；
- 名单解析与去重状态全部留在本机，不上传第三方服务。

详见：[feishu-onboarding-monitor/README.md](feishu-onboarding-monitor/README.md)

---

## 2. 物序 · 资产管理台

**背景**：资产登记原靠飞书在线表格手工统计，设备标签图片和目录靠人工逐个改名，统计慢、易出错、难追溯。

**做了什么**
- **账号与安全**：首次访问创建管理员、密码哈希存储、HttpOnly / SameSite=Lax Cookie、写操作 CSRF 校验、CSP 安全响应头；
- **资产台账**：多条件筛选、分页、新增/编辑/删除、按当前筛选结果导出 CSV（UTF-8 BOM，防公式注入）；
- **Excel 导入**：支持《名下资产》与「个人设备登记表」两种原始表，`replace` 原子替换 / `merge` 增量更新，显示识别到的 SN 列与编号来源；
- **二维码改名**：上传图片 → 识别二维码 → 匹配台账 → 逐张预览 → 确认执行 → 下载改名 ZIP 与 CSV 报告；
- **本地目录改名**：按台账自定义匹配列与命名模板，支持「复制到新目录」与「原地改名」，先预览后执行，原地改名可一键撤销；
- **自动改名方案**：保存规则并定时执行，严格整批保护，遇冲突/异常自动停止并回滚；
- **操作日志**：按日期归档，记录导入、预览、执行、撤销、方案运行与登录变更，支持筛选与导出。

### 界面预览

| 数据概览 | 资产台账 | 操作日志 |
| --- | --- | --- |
| ![数据概览](asset-hub/docs/screenshots/dashboard.png) | ![资产台账](asset-hub/docs/screenshots/assets.png) | ![操作日志](asset-hub/docs/screenshots/logs.png) |

| Excel 导入 | 二维码改名预览 | 定时自动方案 |
| --- | --- | --- |
| ![Excel 导入](asset-hub/docs/screenshots/import.png) | ![改名预览](asset-hub/docs/screenshots/rename_preview.png) | ![自动方案](asset-hub/docs/screenshots/auto_plan_task.png) |

详见：[asset-hub/README.md](asset-hub/README.md)（含本机一键启动、目录结构与功能说明）

---

## 目录结构

```
Growth-process/
├── feishu-onboarding-monitor/   # 飞书入职名单自动提醒（Python + Windows 计划任务）
└── asset-hub/                   # 物序资产管理台（Flask + SQLite Web 应用）
```

## 隐私与安全说明

- 配置文件均使用 `*.example.json` / `.env.example` 模板，真实密钥与账号不入库；
- 密钥优先从环境变量读取；
- 默认数据目录为空台账，首次运行后由使用者自行导入，仓库不包含真实资产数据或个人隐私信息。
