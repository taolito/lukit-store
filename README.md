# lukit-store

[Lukit](https://github.com/taolito/lukit) 官方插件商店元数据聚合仓库。

本仓库**不存放插件源码，也不负责构建或托管插件压缩包**，仅通过 `registry.json` 登记各独立插件的 GitHub 仓库地址，由 GitHub Actions 定期拉取各插件的最新 GitHub Release 元数据、校验包内 `manifest.json` 与 `SHA-256`、提取自定义图标 / 功能预览图 / 核心亮点 / 富文本介绍、汇总历史全版本总下载量，并自动生成根目录下的 `store.json` 供 Lukit 客户端拉取。

## 目录结构

```text
lukit-store/
├── registry.json                     # 人工维护的插件注册表（提交 PR 时唯一需要修改的文件）
├── store.json                        # GitHub Actions 自动生成的聚合清单（供 Lukit 拉取）
├── schemas/
│   └── registry.schema.json          # registry.json 的 JSON Schema 校验定义
├── scripts/
│   └── sync-store.py                 # 纯 Python 3 标准库元数据聚合与下载量统计脚本
├── tests/
│   └── test_sync_store.py            # 聚合、媒体解析、安全校验与缓存单元测试
└── .github/
    ├── PULL_REQUEST_TEMPLATE.md      # 插件收录 PR 检查清单
    └── workflows/
        ├── sync-store.yml            # 每 6 小时定时同步 + 变更推送/手动触发同步
        └── validate-pr.yml           # PR 变更 registry.json 时执行严格远程校验
```

## 工作机制

1. **元数据聚合与最新正式版追踪**：`scripts/sync-store.py` 遍历 `registry.json` 中的每个插件仓库，通过 GitHub Releases API 拉取其全部已发布 Release（跳过 Draft；默认跳过 Pre-release），定位最新版本的 `.zip` 资产作为 `downloadUrl`。
2. **全历史版本总下载量统计**：汇总该插件仓库**所有已发布 Release** 中匹配 `.zip` 资产的 `download_count`，写入 `downloads`（与 Lukit 客户端下载量展示直接对接），同时记录最新版的 `latestReleaseDownloads` 以及整个商店的 `totalDownloads`。
3. **自定义图标、预览图与亮点自动提取**：
   - **自定义图标（`iconUrl`）**：优先读取 `registry.json` 的 `iconUrl`，其次读取 `.zip` 内 `manifest.json` 的 `iconUrl` / `icon`。若为包内相对路径且体积 ≤ 64 KB（支持 `.svg`/`.png`/`.webp`/`.jpg`/`.gif`/`.ico`），自动编码为 `data:image/...;base64,...` 内联至 `store.json`（无需依赖仓库根目录结构）；超限或位于仓库目录时自动转为 `raw.githubusercontent.com/{repo}/{tag}/...`。
   - **功能预览图（`screenshots`）**：优先读取 `registry.json` 的 `screenshots`，其次读取 `manifest.json` 的 `screenshots` / `previews`（最多 10 张）。支持 `https://` 直链或仓库相对路径（自动按当前 Release Tag 转为 `raw.githubusercontent.com` 稳定链接），供 Lukit 详情页横向画廊与灯箱放大展示。
   - **核心亮点与富文本介绍（`highlights`、`detailDescription`）**：优先使用 `registry.json` 覆盖值，其次提取 `manifest.json` 同名字段，`detailDescription` 完整保留多行 Markdown（标题、列表、加粗、行内代码）。
4. **增量缓存防下载量虚增**：定时任务每 6 小时运行时，若某插件最新 Release 资产的 `assetId`、`assetUpdatedAt` 与 `downloadUrl` 与上次 `store.json` 一致，则**直接复用已校验的 `sha256` 与 `manifest.json` 元数据，不再重复下载 `.zip`**，仅刷新下载量、Stars 以及 `registry.json` 覆盖字段。
5. **与 Lukit 客户端一致的安全校验**：发现新版本时下载 `.zip` 计算真实 `SHA-256`，执行 Zip Slip 路径穿越防护、单文件 ≤ 20 MB、解压总计 ≤ 50 MB、条目 ≤ 500 校验，以及 `manifest.json` 根目录/单层目录解析与 `manifest.id` 一致性校验；所有媒体链接均拒绝 `http://`、`javascript:`、`file:` 与路径穿越。
6. **零噪声提交**：若本次同步未产生插件元数据或下载量变化，不改动 `updatedAt`，也不生成多余 commit。

## 如何提交你的插件

### 1. 在你自己的插件仓库发布 Release

Lukit 插件由开发者在各自独立的 GitHub 仓库中维护和打包发布。建议在插件仓库添加如下发布工作流（推送 `v*` 标签时自动打包 `.zip` 并发布 Release）：

```yaml
name: Release Lukit Plugin
on:
  push:
    tags: ["v*"]
permissions:
  contents: write
jobs:
  release:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: Package plugin zip
        run: zip -r my-plugin-${{ github.ref_name }}.zip manifest.json icon.png index.html main.js styles.css
      - uses: softprops/action-gh-release@v2
        with:
          files: my-plugin-*.zip
```

> 插件 `manifest.json` 规范与 SDK 用法请参考 [Lukit 插件开发文档](https://github.com/taolito/lukit/blob/main/docs/plugin-development.md)。

### 2. 向本仓库提交 PR 注册插件

Fork 本仓库，在 `registry.json` 的 `plugins` 数组中添加一条记录并提交 PR（若 `manifest.json` 已声明图标、预览图、亮点与详细介绍，只需填写 `id`、`repo` 和 `category` 即可）：

```json
{
  "id": "clipboard-pro",
  "repo": "taolito/lukit-plugin-clipboard",
  "category": "productivity",
  "assetPattern": "*.zip",
  "iconUrl": "assets/icon.png",
  "screenshots": [
    "docs/preview-main.png",
    "docs/preview-dock.png"
  ],
  "highlights": [
    "支持文本、图片历史自动记录与搜索",
    "支持独立边缘窗口钉住与一键保窗粘贴"
  ],
  "detailDescription": "## 功能特性\n\n- 按快捷键随时呼出历史剪贴板\n- 支持 **钉住窗口** 并直接粘贴到当前输入框"
}
```

字段说明：

| 字段 | 必填 | 说明 |
| :--- | :---: | :--- |
| `id` | 是 | 插件唯一 ID，必须与 `.zip` 内 `manifest.json` 的 `id` 一致 |
| `repo` | 是 | 插件 GitHub 仓库（`owner/repo`） |
| `category` | 否 | 分类：`dev`（开发效率）、`productivity`（效率工具）、`design`（视觉设计） |
| `assetPattern` | 否 | Release 中插件包的通配符，默认 `*.zip` |
| `includePrerelease` | 否 | 是否允许同步 Pre-release，默认 `false` |
| `iconUrl` | 否 | 自定义图标（`https://`、Data URL 或仓库相对路径），不填则自动提取 `manifest.icon` / `iconUrl` |
| `screenshots` | 否 | 预览图数组（`https://` 或仓库相对路径，最多 10 张），不填则自动提取 `manifest.screenshots` / `previews` |
| `highlights` | 否 | 核心亮点列表（最多 12 条），不填则自动提取 `manifest.highlights` |
| `detailDescription` | 否 | 详情页富文本介绍（支持轻量 Markdown），不填则自动提取 `manifest.detailDescription` |
| `homepage` | 否 | 自定义主页/文档链接，默认回退至 GitHub 仓库地址 |
| `author` | 否 | 覆盖 `manifest.json` 中的作者名 |

PR 提交后会自动触发 **Validate Plugin Submission PR**，严格拉取并校验你的最新 Release 包与 `manifest.json`；合并进 `main` 后会自动触发同步并更新 `store.json`。

## `store.json` 协议说明

Lukit 客户端内置官方商店地址固定为：

```text
https://raw.githubusercontent.com/taolito/lukit-store/main/store.json
```

生成的 `store.json` 与 Lukit 最新 `StorePluginEntry` 协议完全对齐：

- **客户端展示与安装字段**：`id`、`name`、`version`、`description`、`author`、`downloadUrl`、`sha256`、`permissions`、`category`、`size`、`cmds`、`regexCmds`、`iconUrl`、`downloads`、`screenshots`、`highlights`、`detailDescription`
- **聚合统计与缓存字段**：`repo`、`repoUrl`、`homepage`、`releaseTag`、`releaseUrl`、`publishedAt`、`latestReleaseDownloads`、`stars`、`assetId`、`assetUpdatedAt`

## 本地运行与测试

```bash
# 运行单元测试（纯 Python 3 标准库，无需安装依赖）
python3 -m unittest discover -s tests -v

# 仅校验 registry.json 与远程插件包（不修改 store.json）
GITHUB_TOKEN=ghp_xxx python3 scripts/sync-store.py --validate-only --strict

# 执行一次完整同步并更新 store.json
GITHUB_TOKEN=ghp_xxx python3 scripts/sync-store.py
```
