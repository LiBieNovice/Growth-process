# 上传到 GitHub 的步骤

这个目录是整理好的公开版本，只包含源码、通用示例配置、测试和文档，**不包含任何真实名单、飞书登录态、个人配置或日志**。请按下面的步骤第一次推送到 GitHub。

> 推荐先创建 **Private（私有）** 仓库检查无误后再改为 Public；也可以直接用命令行推送，隐藏目录 `.github/workflows/` 也能一起提交。

## 方式一：命令行（推荐）

### 1. 确认工作目录

打开 PowerShell，进入本目录（包含 `README.md`、`auto_fetch.py` 的文件夹）：

```powershell
cd "你的解压目录\feishu-onboarding-monitor"
Get-ChildItem -Force
```

确认没有 `online_config.json`、`local_config.json`、`config.json`、`browser_profile/`、`logs/`、`state*.json`、`*.xlsx`、`*.csv` 等本机文件（它们本就不在发布包中，`.gitignore` 也会拦截）。

### 2. 在 GitHub 创建空仓库

1. 登录 GitHub，点击右上角 **+ → New repository**。
2. Repository name 填例如 `feishu-onboarding-monitor`。
3. 选择 Public 或 Private。
4. **不要**勾选 Add a README file / .gitignore / license（本目录已提供，避免首次合并冲突）。
5. 点击 **Create repository**，记下页面显示的仓库地址。

### 3. 初始化并提交

```powershell
git init
git branch -M main
git config user.name "你的名字"
git config user.email "你的 GitHub 邮箱"

git add .
git status --short
```

`git status --short` 应只列出 `README.md`、`LICENSE`、`auto_fetch.py`、`local_monitor.py`、`monitor.py`、示例配置、`requirements.txt`、`CHANGELOG.md`、`UPLOAD_TO_GITHUB.md`、`register_task.ps1`、`run*.bat`、`tests/`、`.gitignore`、`.github/workflows/tests.yml` 这些公开文件。

```powershell
git commit -m "feat: initial public release of Feishu onboarding monitor"
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```

如果本机已有 Git 凭证管理器或 SSH，按提示完成 GitHub 登录。也可以使用页面给出的 SSH 地址：

```powershell
git remote set-url origin git@github.com:<你的用户名>/<仓库名>.git
git push -u origin main
```

### 4. 推送后检查

1. 在 GitHub 仓库页面确认根目录有 `README.md`，下方自动渲染出项目说明。
2. 打开 **Actions** 标签页，等待或手动触发 `tests` 工作流（Python 3.12），确认测试通过（如果仓库设置要求批准首次工作流，按页面提示批准）。
3. 用仓库的 **Code → Download ZIP** 下载一份，核对压缩包内不含 `browser_profile/`、`state*.json`、`online_config.json`、`local_config.json`、`logs/`、`*.xlsx`。
4. 如果之前误提交过敏感文件，不要只做一次删除提交：需清理 Git 历史，并立即退出飞书登录态/重置相关密钥。

## 方式二：通过网页上传文件

1. 在 GitHub 创建空仓库（同上，不勾选初始化文件）。
2. 在仓库页面点击 **Add file → Upload files**。
3. 把本目录中的所有文件和文件夹拖入上传区域：`tests/`、`.github/`、`*.py`、`*.json`、`*.ps1`、`*.bat`、`*.md`、`LICENSE`、`requirements.txt`、`.gitignore`。
4. 在下方填写提交说明（例如 `feat: initial public release`），点击 **Commit changes**。
5. 确认 `.github/workflows/tests.yml` 也出现在仓库里；如果浏览器上传时隐藏目录没有带上，可在 GitHub 网页 **Add file → Create new file**，文件名填 `.github/workflows/tests.yml`，粘贴内容后提交。

## 后续更新

修改代码或文档后：

```powershell
git add <修改的文件>
git commit -m "fix: 描述本次改动"
git push
```

每次提交前都运行一次测试和敏感文件检查：

```powershell
python -X utf8 -m unittest discover -s tests -v
git status --short
```

## 常见问题

- **`git push` 提示 `remote origin already exists`**：说明已添加过远程地址，用 `git remote set-url origin <地址>` 替换即可。
- **`git push` 提示需要登录或权限不足**：确认仓库地址中的用户名/仓库名正确，并通过 Git Credential Manager 或 SSH key 完成认证。
- **PowerShell 执行 `git` 提示找不到命令**：安装 Git for Windows，并重新打开终端。
- **不想公开上传说明文件**：`UPLOAD_TO_GITHUB.md` 只是给你的本地指南，可以在第一次提交前删除，不影响程序运行。
- **仓库里出现运行生成的日志/配置**：它们可能是在上传文件夹里直接运行过程序生成的；检查 `.gitignore` 是否生效，执行 `git rm --cached <文件>` 取消跟踪并删除本地真实数据后再提交。
