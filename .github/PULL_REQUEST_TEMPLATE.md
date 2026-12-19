## 插件收录申请

- **插件 ID**：`<!-- 与 manifest.json 的 id 完全一致 -->`
- **插件仓库**：`https://github.com/<owner>/<repo>`
- **分类**：`dev` / `productivity` / `design`
- **一句话简介**：

## 提交前自检清单

- [ ] 仅修改了 `registry.json`，未向本仓库提交插件源码或 `.zip` 二进制文件
- [ ] 插件仓库已发布至少一个非 Draft、非 Pre-release 的 GitHub Release，并附带 `.zip` 插件包
- [ ] `.zip` 根目录（或单层子目录）包含合法的 `manifest.json`，且 `manifest.id` 与 `registry.json` 中的 `id` 一致
- [ ] 如配置了 `icon` / `iconUrl` 或 `screenshots` / `previews`，均使用 `https://` 链接或合法的仓库/包内相对路径（优先指向源仓库 URL，若构建目录不一致导致 404 会自动提取至 `assets/icons/`）
- [ ] `.zip` 符合 Lukit 安全约束（无路径穿越、单文件 ≤ 20 MB、解压总计 ≤ 50 MB、条目 ≤ 500）
- [ ] 已在本地 Lukit 客户端通过「插件商店 → 导入本地包」实测可用
