# Zword GUI 抗更新简体中文汉化工程

基于词典驱动 + 系统 CJK 字体自动回退的 `sai2fast/zword` 桌面端（`zword-gui.exe`）长期可维护汉化方案。

## 目录结构

- `tools/l10n_patch.py`：核心补丁工具（Rust 词法级字符串替换 + 占位符校验 + Windows/macOS/Linux 系统 CJK 字体回退注入）
- `l10n/zh_cn.json`：简体中文翻译词典（按 `原文 -> 译文` 键值维护）
- `.github/workflows/build-zh-windows.yml`：GitHub Actions 云端自动编译工作流（无需本地安装 Rust）

## 零本地编译环境：GitHub Actions 一键出包

1. 在 GitHub 新建一个仓库，把本目录（除 `upstream/` 外）推送上去：
   ```powershell
   git init
   git add .github tools l10n README.md .gitignore
   git commit -m "init zword zh-CN localization patch"
   git branch -M main
   git remote add origin https://github.com/<你的用户名>/zword-zh-patch.git
   git push -u origin main
   ```
2. 打开仓库的 **Actions** -> **Build Zword GUI (zh-CN Windows)** -> 点击 **Run workflow**，填入上游版本（默认 `v0.2.4`，以后上游发新版直接填 `v0.2.5` 等）。
3. 等待几分钟编译完成后，从 Artifact 下载 `Zword-Windows-zh-CN-v0.2.4.zip`，取出里面的 `zword-gui.exe` 覆盖替换原预览包里的同名文件即可（保留原目录中的 `zword-mcp.exe` 及许可声明文件）。

## 上游更新后的增量维护（3 步完成）

当 `sai2fast/zword` 发布新版本（例如 `v0.2.5`）时：

```powershell
# 1. 拉取新版上游 GUI 源码
git -C upstream fetch --depth 1 origin tag v0.2.5
git -C upstream checkout FETCH_HEAD

# 2. 导出新版中新增的未翻译英文词条
python tools/l10n_patch.py diff --gui-dir upstream/gui --dict l10n/zh_cn.json --out l10n/untranslated.json

# 3. 把新增词条补进 l10n/zh_cn.json 后校验格式并推送触发云端编译
python tools/l10n_patch.py verify --dict l10n/zh_cn.json
```

## 本地验证与编译（如本机已安装 Rust）

```powershell
python tools/l10n_patch.py verify --dict l10n/zh_cn.json
python tools/l10n_patch.py apply --gui-dir upstream/gui --dict l10n/zh_cn.json
cd upstream/gui
cargo build --release --locked
```
