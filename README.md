# lukit-store

[Lukit](https://github.com/taolito/lukit) 官方插件商店元数据聚合与静态 CDN 分发仓库。

本仓库**不存放插件源码，也不负责构建或托管插件压缩包**，仅通过 `registry.json` 登记各独立插件的 GitHub 仓库地址，由 GitHub Actions 定期拉取各插件的最新 GitHub Release 元数据、校验包内 `manifest.json` 与 `SHA-256`、优化图标与预览图为分级 WebP、汇总历史全版本总下载量，并自动生成两级索引（`store.min.json` + `details/<id>.json`）发布至 GitHub Pages 供 Lukit 客户端高速拉取。

## 目录结构

```text
lukit-store/
├── registry.json                     # 人工维护的插件注册表（提交 PR 时唯一需要修改的文件）
├── store.json                        # 自动生成的列表页轻量清单（可读版）
├── store.min.json                    # 自动生成的列表页轻量清单（无缩进压缩版，推荐客户端使用）
├── runtimes.json                     # 按需下载的本地运行时与模型清单（OCR Sidecar / PP-OCRv5 等）
├── .sync-state.json                  # 内部同步缓存状态（assetId / mediaCache，不进入公开清单）
├── details/
│   └── <plugin-id>.json              # 按插件拆分的详情元数据（点击详情页按需懒加载）
├── assets/
│   ├── icons/                        # 仅当源仓库图标路径 404 时自动提取的兜底图标（光栅图 <=128px WebP）
│   └── media/<plugin-id>/            # 自动压缩的预览图 WebP（shot-N.webp <=1440px / shot-N-thumb.webp <=640px）
├── pages/
│   └── index.html                    # GitHub Pages 静态源概览页
├── docs/
│   └── ocr-runtime-release-spec.md   # OCR Sidecar 二进制与 PP-OCRv5 模型包发布规范
├── schemas/
│   ├── registry.schema.json          # registry.json 的 JSON Schema 校验定义
│   ├── runtimes.schema.json          # runtimes.json 的 JSON Schema 校验定义
│   └── runtimes.example.json         # runtimes.json 完整填写示例
├── scripts/
│   ├── sync-store.py                 # 元数据聚合、两级拆分与 WebP 媒体优化脚本
│   └── validate-runtimes.py          # runtimes.json 校验与本地产物 SHA-256 计算脚本
├── tests/
│   └── test_sync_store.py            # 单元测试
└── .github/
    ├── PULL_REQUEST_TEMPLATE.md      # 插件收录 PR 检查清单
    └── workflows/
        ├── sync-store.yml            # 每 6 小时定时同步 + 变更推送/手动触发同步并联动发布 Pages
        ├── deploy-pages.yml          # GitHub Pages 静态 CDN 自动部署
        └── validate-pr.yml           # PR 变更 registry.json 时执行严格远程校验
```

## 工作机制与性能优化

1. **两级索引拆分（清单瘦身 + 按需加载）**：
   - `store.json` / `store.min.json`（`schemaVersion: 3`）仅保留列表页首屏所需轻量字段（`id`、`name`、`version`、`description`、`author`、`category`、`iconUrl`、`downloads`、`listedAt`、`publishedAt`、`size`、`cmds`、`downloadUrl`、`sha256`、`permissions`、`detailPath`、`detailUrl`）以及顶层独立维护的 `featured` 精选推荐列表，并剥离 `assetId`/`assetUpdatedAt` 至 `.sync-state.json`。
   - 每个插件的重型介绍与媒体列表（`detailDescription`、`highlights`、`screenshots`、`screenshotThumbs`）按插件拆分至紧凑 JSON `details/<id>.json`，客户端进入详情页时按需加载。
2. **自定义图标纯 URL 路径（不写 Base64）**：
   - 优先使用 `registry.json` 的 `iconUrl`，其次提取 `manifest.json` 的 `iconUrl` / `icon`。对于相对路径先用 HTTP `HEAD` 探测源仓库 `raw.githubusercontent.com/{repo}/{tag}/{icon}`，可达则直接引用；404 时兜底提取至 `assets/icons/<id>.<ext>`（光栅图自动缩至 ≤128×128 WebP）。
3. **预览图自动分级 WebP 压缩**：
   - Actions 同步新版本时使用 Pillow 将预览图压缩为 **详情画廊缩略图**（`shot-N-thumb.webp`，宽 ≤640px）和 **灯箱大图**（`shot-N.webp`，宽 ≤1440px），并通过 `.sync-state.json` 的 `mediaCache` 缓存源 URL，未变更时不重复下载转码。
4. **全历史版本总下载量统计与防刷缓存**：
   - 汇总插件仓库所有已发布 Release 中匹配 `.zip` 资产的 `download_count` 写入 `downloads`；资产未变时直接复用 `.sync-state.json` 缓存，仅刷新下载量与 Stars，不重复下载 `.zip`。
5. **多线路静态 CDN 分发（GitHub Pages + jsDelivr + Raw）**：
   - 启用仓库 **Settings → Pages → Source: GitHub Actions** 后，每次同步自动部署静态站点至 `https://taolito.github.io/lukit-store/`，客户端可在以下等效镜像间按最快节点竞速或回退：
     - GitHub Pages：`https://taolito.github.io/lukit-store/store.min.json`
     - jsDelivr CDN：`https://cdn.jsdelivr.net/gh/taolito/lukit-store@main/store.min.json`
     - GitHub Raw：`https://raw.githubusercontent.com/taolito/lukit-store/main/store.min.json`

## 如何提交你的插件

在 `registry.json` 的 `plugins` 数组中添加一条记录并提交 PR（若 `manifest.json` 已声明图标、预览图、亮点与详细介绍，只需填写 `id`、`repo` 和 `category`）：

```json
{
  "id": "clipboard",
  "repo": "taolito/lukit-plugin-clipboard",
  "category": "productivity"
}
```

亦支持**单仓多插件模式**（多条记录共享同一个 `repo`，通过 `path`、`tagPrefix` 与 `assetPattern` 隔离版本、媒体与 `listedAt`，并可选用 `legacyDownloads` 叠加迁仓前历史下载量）：

```json
{
  "id": "calculator",
  "repo": "taolito/lukit-plugins",
  "path": "plugins/calculator",
  "tagPrefix": "calculator-v",
  "assetPattern": "calculator-v*.zip",
  "category": "productivity",
  "legacyDownloads": 10
}
```

### 精选推荐与上架时间配置

- **精选推荐（`featured`）**：在 `registry.json` 顶层维护 `"featured": ["clipboard", "translate", ...]`，客户端顶部「精选推荐」横幅将严格按此顺序展示（亦兼容在单条插件记录中设置 `"featured": true`）。
- **首次上架时间（`listedAt`）**：用于客户端默认综合排序（上架时间冷启动加权 + 对数下载量）与「最新上架」排序。未在 `registry.json` 中显式填写时，同步脚本会自动提取该插件仓库最早的正式 Release 时间并持久化至 `.sync-state.json`，后续发布新版本不会覆盖首次上架时间。

## 本地运行与测试

```bash
# 运行单元测试
python3 -m unittest discover -s tests -v

# 仅校验 registry.json 与远程插件包（不修改本地文件）
GITHUB_TOKEN=ghp_xxx python3 scripts/sync-store.py --validate-only --strict

# 执行一次完整同步（如需 WebP 压缩请先安装 Pillow: pip install Pillow）
GITHUB_TOKEN=ghp_xxx python3 scripts/sync-store.py
```

## 运行时与本地模型清单（`runtimes.json`）

Lukit v0.2.42+ 支持在设置页「OCR 与模型」中按需下载独立隔离的 OCR Sidecar 运行时与 PP-OCRv5 / PP-OCRv4 ONNX 模型包：

- 清单地址（三源等效竞速）：`https://taolito.github.io/lukit-store/runtimes.json` / `jsDelivr` / `GitHub Raw`
- 完整协议与打包发布规范见 [`docs/ocr-runtime-release-spec.md`](docs/ocr-runtime-release-spec.md)
- 本地校验与摘要生成：
  ```bash
  python3 scripts/validate-runtimes.py runtimes.json
  python3 scripts/validate-runtimes.py --hash-file /path/to/archive.zip
  ```
