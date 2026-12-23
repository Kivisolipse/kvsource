# Feather 自建自动更新源（含轻量化 Web GUI）

一套基于 **GitHub Actions + GitHub Pages** 的免费、零服务器、全自动更新的 **Feather / AltStore / SideStore** 个人 IPA 应用源，自带轻量化纯前端 Web GUI 管理台。

## 功能特性

- **GitHub Releases 自动追踪**：内置已配置 **MeloX**、**Amgi**、**YTKACE**；每 6 小时自动检查新版，支持正则区分多变体 IPA（如无 Watch 版、iOS 17+ 版），并通过 HTTP Range 请求直接读取远程 IPA 内的 `Info.plist` 精准获取真实版本号与 Bundle ID（无需下载百兆文件）。
- **第三方源可视化精选**：输入任意 AltStore / Feather 源链接，在网页 GUI 中直接搜索并勾选你想要的个别 App，自动定时同步最新版本。
- **自传 / 自定义 IPA**：支持在网页端直接拖拽本地 `.ipa` 文件，纯浏览器本地解析 `Info.plist`（支持二进制 `bplist00` 与 XML plist），配合本仓库 GitHub Releases 或外部直链快速收录。
- **轻量化 Web GUI 管理台**：托管在 GitHub Pages 上，支持源展示、一键导入 Feather、手机扫码导入，以及填入 Fine-grained PAT 后直接可视化增删改 App 并触发 Actions 自动重建。

## 快速上手

### 1. 启用 GitHub Pages（仅需一次）

1. 打开仓库 **Settings → Pages**
2. **Build and deployment → Source** 选择 **GitHub Actions**
3. 前往 **Actions → Update Feather Source & Deploy Pages** 点击 **Run workflow** 运行一次

构建完成后：
- **Feather 源链接**：`https://kivisolipse.github.io/feather-repo/source.json`
- **Web GUI 管理台**：`https://kivisolipse.github.io/feather-repo/`

### 2. 在 Feather 中添加源

- 打开网页管理台，点击 **「在 Feather 中添加」**（或点击 **「扫码导入」** 用 iPhone 相机扫码）
- 或在 Feather 中手动添加源 URL：`https://kivisolipse.github.io/feather-repo/source.json`

### 3. 在网页 GUI 中直接加 App（推荐）

1. 在 GitHub 生成一个仅限本仓库的 [Fine-grained Personal Access Token](https://github.com/settings/personal-access-tokens/new)：
   - **Repository access**：仅选择 `feather-repo`
   - **Permissions**：
     - `Contents`：`Read and write`
     - `Actions`：`Read and write`
2. 打开网页管理台右上角 **「连接 GitHub」** 粘贴 Token（仅保存在当前浏览器 `localStorage`，不经过任何第三方服务器）
3. 切换到 **「管理与添加」** 标签即可轻松添加 GitHub Releases、第三方源 App 或自传 IPA，点击 **「保存到 GitHub 并自动构建」** 即可自动生效。

## 目录结构

```text
├── config.json                        # 源与应用声明式配置（GUI 读写此文件）
├── source.json                        # 自动生成的标准 AltStore / Feather 源 JSON
├── scripts/
│   ├── build_source.py                # 自动抓取、聚合与构建引擎
│   └── inspect_ipa.py                 # 本地/远程 Range 解析 IPA Info.plist 工具
├── docs/                              # GitHub Pages 静态目录（含 GUI 与 source.json）
└── .github/workflows/update-source.yml # 定时每 6 小时更新 + 自动部署 Pages
```

## 本地运行与测试

```bash
# 重新生成 source.json 与 docs/ 镜像
python3 scripts/build_source.py

# 本地预览 Web GUI
python3 -m http.server -d docs 8080
```
