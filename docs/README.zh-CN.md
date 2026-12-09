# ArtX

[English](../README.md) | **简体中文**

ArtX 是一个轻量、可靠、高效，同时适合人类与 AI Agent 使用的命令行工具，用于从 Google Arts & Culture 解析、下载并本地拼接高清艺术品图像。

## 核心架构

ArtX 围绕三个职责清晰、可独立测试的核心阶段构建，阶段之间通过版本化的 `Manifest`（`schema_version = 2`）数据契约解耦：

1. **Resolve（解析）**（`artx.resolve`）：规范化艺术品 URL、裸 Asset ID 与 `g.co/arts` 短链接，校验 Google 域名与重定向目标，以纯函数解析页面 HTML 与瓦片金字塔 XML，选择分辨率层级并输出版本化清单。
2. **Fetch（下载）**（`artx.fetch`）：单一有界并发异步下载引擎（`httpx.AsyncClient`），支持连接池复用、`Retry-After` 与带随机抖动的指数退避、响应体大小上限、AES-128-CBC 瓦片解密、Pillow 完整解码校验（自动修复损坏缓存）、唯一临时文件原子落盘与跨进程缓存锁（`.lock`）。
3. **Stitch（拼接）**（`artx.stitch`）：完全离线运行；拼接前完整检查所有瓦片的存在性与尺寸，结合宿主机内存与 Linux cgroup v1/v2 限制及磁盘剩余空间做资源评估；默认使用 Pillow 拼接（超大图像可选 BigTIFF 或 pyvips），支持 EXIF 与 `.json` sidecar 元数据，并通过原子发布保护已有文件。

详细的旧版审计、依赖治理与性能基准请见 [docs/architecture-v2.md](architecture-v2.md)；面向 AI Agent 的调用规范请见 [SKILL.md](../SKILL.md)。

## 环境要求与安装

- Python **3.12+**
- 默认运行依赖仅 3 个直接包（安装总计 10 个包，约 24.8 MiB）：
  - `httpx`：HTTP/HTTPS 网络请求与连接池管理
  - `pillow`：图像解码、拼接、EXIF 与编码
  - `pycryptodome`：Google Arts 加密瓦片的 AES-128-CBC 解密

```bash
# 使用 uv 安装默认环境
uv sync

# 可选：为超出内存上限的超大图安装 BigTIFF 磁盘拼接后端
uv sync --extra large-images

# 可选：安装 pyvips 流式拼接后端（需系统已安装 libvips）
uv sync --extra vips
```

## 快速开始

### 一键完整下载（`download`）

```bash
# 支持裸 Asset ID、完整 URL 或 g.co/arts 短链
artx download 3QFHLJgXCmQm2Q --size preview -o ./downloads/

# 面向脚本与 AI Agent 的 JSON 输出模式（stdout 仅输出合法 JSON，诊断信息走 stderr）
artx download "https://g.co/arts/Qfd8qwjbwKsC417o8" --max-dimension 4096 -o ./art.jpg --json
```

### 分阶段组合工作流（`resolve` → `fetch` → `stitch`）

```bash
# 1. 解析页面元数据与图像金字塔，生成可持久化的 manifest.json（不下载瓦片）
artx resolve 3QFHLJgXCmQm2Q --size large -o manifest.json

# 2. 按清单有界并发下载瓦片到本地可续传缓存
artx fetch manifest.json --cache-dir ./cache --workers 8 --retries 4

# 3. 完全离线拼接并导出最终图像（支持 jpg / png / webp / tif）
artx stitch ./cache -o ./artwork.png --format png --write-sidecar
```

## 常用参数

- 分辨率选择（互斥）：
  - `--size preview|medium|large|max`（默认 `max`，对应最长边上限 2000 / 5000 / 12000 / 原图最高层）
  - `--max-dimension N`：选择最长边不超过 `N` 像素的最高层级
  - `--level Z`：直接指定 0 起始的金字塔层级 `z`
- 输出与安全策略：
  - `-o, --output PATH`：输出文件路径或目录
  - `--format jpg|png|webp|tif`（默认 `jpg`）
  - `--quality N`：JPEG/WebP 编码质量 `1–100`（默认 `95`）
  - `--conflict skip|overwrite|rename`：目标文件已存在时的处理策略（默认 `skip`）
  - `--backend auto|pillow|bigtiff|pyvips`：拼接后端（默认 `auto`）
  - `--write-exif`（Pillow 支持 JPEG/WebP/TIFF）/ `--write-sidecar`（生成 `<output>.json`）
  - `--workers N`（默认 `16`）、`--retries N`（默认 `4`）、`--timeout S`（默认 `30`）
  - `--proxy URL`：HTTP/HTTPS 代理（绝不写入 `manifest.json`）
  - `--json`：机器可读 JSON 输出；`--verbose`：向 `stderr` 输出进度与诊断信息

## 退出码说明

| 退出码 | 含义 |
| --- | --- |
| `0` | 成功（或在 `--conflict skip` 策略下跳过已存在文件） |
| `2` | CLI 参数或输入无效 |
| `3` | 解析失败、不安全 URL/重定向、不支持的页面或上游协议错误 |
| `4` | 网络下载失败或部分瓦片失败（已完成瓦片保留在缓存中，可重跑续传） |
| `5` | 拼接失败、瓦片损坏/缺失、内存或磁盘不足、可选后端未安装 |
| `6` | 输出冲突、文件系统错误或跨进程缓存锁冲突 |
| `130` | 用户中断（`Ctrl+C`） |

## 开发与测试

```bash
uv sync --dev
uv run ruff check src tests
uv run mypy src/artx

# 运行离线自动化测试（无需联网）
uv run pytest -m "not live"

# 运行真实 Google Arts & Culture 端到端集成测试
uv run pytest -m live
```

## 许可证

MIT License — 详见 [LICENSE](../LICENSE)。
