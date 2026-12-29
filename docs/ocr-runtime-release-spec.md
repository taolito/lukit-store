# Lukit OCR Sidecar 运行时与 PP-OCRv5 模型包发布规范

本文档定义 Lukit 宿主（v0.2.42+）按需下载体系中 `runtimes.json`、`ocr-runtime` Sidecar 可执行包以及 `ocr-model`（PP-OCRv5 / PP-OCRv4 ONNX）模型包的构建、打包、协议与发布标准。

## 1. 设计原则

- **主程序零重型依赖**：Lukit 主安装包不内嵌 ONNX Runtime 或神经网络权重；用户按需在设置页「OCR 与模型」一键下载，所有产物落盘至 `~/.lukit/runtimes/<category>/<id>/<version>/`。
- **强制 SHA-256 校验与原子安装**：每个产物文件必须在 `runtimes.json` 中声明 64 位小写 SHA-256；宿主下载完成后先校验摘要，通过后再执行 Zip-Slip 防护解压并原子切换目录。
- **多源镜像回退**：模型包和二进制包均支持在 `files[].urls` 中按优先级列出多个 HTTPS 镜像（建议国内用户优先 ModelScope / HF-Mirror，兜底 GitHub Releases）。
- **空闲 0 MB 内存**：OCR Sidecar 仅在识别请求触发时按需拉起，连续识别复用热进程，空闲超时（默认 90 秒）后宿主发送 `shutdown` 协议退出进程。

## 2. `ocr-runtime` Sidecar 二进制与通信协议（Protocol v1）

### 2.1 启动参数契约

宿主按如下命令行拉起 Sidecar（Windows 下附加 `CREATE_NO_WINDOW` 标志隐藏黑框，工作目录设为二进制所在目录）：

```bash
lukit-ocr-sidecar.exe --model-dir <MODEL_DIR> --protocol-version 1
```

- `--model-dir`：指向已安装的模型目录（如 `~/.lukit/runtimes/ocr-model/pp-ocrv5-zh-en-mobile/5.0.0/`），Sidecar 从该目录读取 `det.onnx`、`rec.onnx`、`dict.txt` 及可选的 `cls.onnx`、`model.json`。
- `--protocol-version`：当前固定为 `1`。若收到不支持的版本号，应向 `stderr` 输出错误并以非零状态码退出。

### 2.2 NDJSON 通信协议（stdin / stdout）

每条请求与响应均为单行 UTF-8 JSON（`\n` 结尾），`stdout` 严禁混入调试日志（调试日志统一写 `stderr`）。

**识别请求（Host → Sidecar）**：

```json
{
  "id": 1,
  "method": "recognize",
  "params": {
    "imagePath": "C:\\Users\\Alice\\.lukit\\.cache\\ocr-ipc\\req-1234-1.rgba",
    "pixelFormat": "rgba8",
    "width": 800,
    "height": 420,
    "lang": "auto",
    "returnWordBox": true,
    "skipCls": true
  }
}
```

- `imagePath`：原始未压缩 `RGBA8` 像素文件（长度严格为 `width * height * 4` 字节），Sidecar 读取完成后即可推理，临时文件由宿主 RAII 守卫在收到响应后立即删除。
- `skipCls`：为 `true` 时跳过 180° 方向分类模型以节省约 20%~30% 耗时。
- `returnWordBox`：为 `true` 时尽量返回逐词/逐字符近似边界框（`words`）；若仅按行切分，可按字宽比例插值或返回单元素 `words`。

**成功响应（Sidecar → Host）**：

```json
{
  "id": 1,
  "ok": true,
  "result": {
    "text": "Lukit 本地离线 OCR\n第二行文本",
    "language": "zh-en",
    "textAngle": 0.0,
    "width": 800,
    "height": 420,
    "confidence": 0.972,
    "lines": [
      {
        "text": "Lukit 本地离线 OCR",
        "bounds": { "x": 18, "y": 12, "width": 210, "height": 24 },
        "confidence": 0.981,
        "words": [
          { "text": "Lukit", "bounds": { "x": 18, "y": 12, "width": 52, "height": 24 } }
        ]
      }
    ]
  }
}
```

**错误响应（Sidecar → Host）**：

```json
{
  "id": 1,
  "ok": false,
  "error": "failed to load det.onnx: ..."
}
```

**优雅退出指令（Host → Sidecar）**：

```json
{ "id": 0, "method": "shutdown", "params": {} }
```

收到 `shutdown` 后 Sidecar 应立即释放 ONNX Runtime Session 并以退出码 `0` 退出（宿主最多等待 250ms 后强杀兜底）。

### 2.3 Windows x64 打包目录结构

建议建立独立仓库（如 `taolito/lukit-runtime-ocr`），基于 Rust (`ort` + `image`) 或 C++ (`RapidOCR` / `onnxruntime-cpp`) 构建无外部系统依赖的压缩包：

```text
lukit-runtime-ocr-1.0.0-windows-x86_64.zip
├── lukit-ocr-sidecar.exe        # 对应 runtimes.json 的 entryBinary
├── onnxruntime.dll              # CPU 推理动态库（推荐与 exe 同目录，避免污染 PATH）
└── LICENSE                      # 开源许可证声明
```

- 压缩包根目录直接放置文件（避免额外嵌套未知顶层目录，确保 `install_dir.join(entryBinary)` 直接命中）。
- Windows 构建推荐开启静态 CRT（`+crt-static`）或随包携带所需运行时 DLL，确保在纯净 Windows 10/11 上免装 VC++ Redist 即可运行。

## 3. `ocr-model`（PP-OCRv5 / PP-OCRv4 ONNX）模型包规范

### 3.1 目录结构

模型包与 OS / CPU 架构无关（`platforms: []`, `arches: []`），解压后根目录标准布局如下：

```text
pp-ocrv5-zh-en-mobile-5.0.0.zip
├── det.onnx                     # 文本检测模型（PP-OCRv5_mobile_det / PP-OCRv4_mobile_det）
├── rec.onnx                     # 文本识别模型（PP-OCRv5_mobile_rec / PP-OCRv4_mobile_rec）
├── dict.txt                     # 识别字典（UTF-8，每行一个字符，与 rec.onnx 输出维度严格匹配）
├── cls.onnx                     # 可选：方向分类模型（仅 skipCls=false 时按需加载）
└── model.json                   # 模型元信息（输入尺寸、均值方差、版本与上游来源）
```

`model.json` 推荐字段：

```json
{
  "id": "pp-ocrv5-zh-en-mobile",
  "version": "5.0.0",
  "family": "PP-OCRv5-mobile",
  "det": "det.onnx",
  "rec": "rec.onnx",
  "cls": "cls.onnx",
  "dict": "dict.txt",
  "recImgHeight": 48,
  "languages": ["zh-Hans", "zh-Hant", "en"]
}
```

### 3.2 推荐模型命名与托管策略

| 模型包 ID | 定位 | 预估体积 | 推荐镜像顺序 |
| :--- | :--- | :--- | :--- |
| `pp-ocrv5-zh-en-mobile` | 默认推荐（中英混排高精度） | ~14 MB | ModelScope → HF-Mirror → GitHub Release |
| `pp-ocrv4-zh-en-mobile` | 极速轻量备选 | ~11 MB | ModelScope → HF-Mirror → GitHub Release |
| `pp-ocrv5-multilang` | 日/韩/拉丁多语种扩展 | ~16 MB | ModelScope → HF-Mirror → GitHub Release |

## 4. 发布与更新 `runtimes.json` 标准步骤

1. **生成产物校验摘要**：使用仓库内置脚本计算压缩包的精确 `sha256` 与 `sizeBytes`：
   ```bash
   python3 scripts/validate-runtimes.py --hash-file /path/to/lukit-runtime-ocr-1.0.0-windows-x86_64.zip
   ```
2. **上传产物至镜像源**：将压缩包上传至 GitHub Releases 及可选国内镜像（ModelScope / HF-Mirror / 对象存储 CDN），确保所有镜像字节完全一致（相同 SHA-256）。
3. **更新 `runtimes.json`**：参考 `schemas/runtimes.example.json`，将新版本条目写入根目录 `runtimes.json` 并更新 `updatedAt`。
4. **本地严格校验**：
   ```bash
   python3 scripts/validate-runtimes.py runtimes.json --check-urls
   ```
5. **合并至 `main`**：PR 阶段由 `validate-pr.yml` 自动校验；合入 `main` 后 `deploy-pages.yml` 自动将 `runtimes.json` 同步发布至 GitHub Pages，Lukit 客户端（Pages / jsDelivr / Raw 三源竞速）即可在设置页「OCR 与模型」中一键拉取安装。
