# lukit-store

[Lukit](https://github.com/taolito/lukit) 的去中心化静态插件商店仓库模板。

## 目录结构

```text
lukit-store/
├── store.json                        # 自动生成的插件清单（供 Lukit 拉取）
├── scripts/
│   └── build-store.py                # 打包 plugins/* 为 .zip、计算 SHA-256 并生成 store.json
├── .github/workflows/
│   └── publish-store.yml             # 推送 main 自动打包、上传 Release 并更新 store.json
└── plugins/
    ├── timestamp-tool/               # 示例插件：时间戳与日期互转
    └── base64-codec/                 # 示例插件：Base64 / URL 编解码
```

## 快速上线步骤

1. 在 GitHub 新建公开仓库 `taolito/lukit-store`，并将本模板推送到 `main` 分支：
   ```bash
   git init -b main
   git add .
   git commit -m "init: lukit-store template"
   git remote add origin https://github.com/taolito/lukit-store.git
   git push -u origin main
   ```
2. 推送后 GitHub Actions 会自动运行 **Publish Lukit Store**：
   - 将 `plugins/*` 打包为 `.zip` 并上传至 `store-latest` Release；
   - 自动计算每个 `.zip` 的 `SHA-256` 并更新提交根目录的 `store.json`。
3. 打开 Lukit，进入「插件商店与源管理」，默认内置源 `https://raw.githubusercontent.com/taolito/lukit-store/main/store.json` 即可直接拉取并一键校验安装。

## 本地离线测试

```bash
python3 scripts/build-store.py --base-url "http://127.0.0.1:8000/dist"
python3 -m http.server 8000
```

然后在 Lukit「插件商店 → 商店源」添加 `http://127.0.0.1:8000/store.json` 即可测试。
