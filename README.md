# 视频理解（变化分选帧）

> 插件 ID：`astrbot_plugin_video_understanding`

让 Bot 真的**看懂**视频。

AstrBot 原生对视频只把一段文字 `[Video Attachment: name x.mp4, path ...]` 塞给模型，
模型其实看不到画面。这个插件在请求模型之前把视频画面抽出来、拼成带时间戳的宫格图，
模型不用调工具就能看到。

和常见的「每隔 N 秒抽一帧」不同，本插件默认按**画面变化**选帧：

- **硬切必留**：镜头切换的那一帧一定进图；
- **缓慢运动积分补帧**：连续的小变化攒够信息量再补一帧，不会每 4 秒机械取一张；
- **静止段只给首尾**：20 秒没变化不会重复出同一张图；
- **去重**：和上一张几乎一样的帧直接丢掉。

出图数量在静止、长视频上通常比等距抽帧少；硬切密集的幻灯片会按切点数出图，
不会为了凑数硬塞同色帧。

> 本插件 fork 自 `astrbot_plugin_media_reader` v1.2.0（作者：QQ Agent 项目组），
> 保留其自动注入、`read_gif` / `read_video` 工具、
> 宫格拼图与降级链路；视频选帧换成了
> [dsh-see-now](https://github.com/SAOS-3624/dsh-see-now) 的变化分选算法（Apache-2.0）。
> 来源与许可见下文「来源与许可」。

## 特性

### 1. 三种选帧模式

| `select_mode` | 行为 | 适合 |
| --- | --- | --- |
| `auto`（默认） | 硬切 + 积分补帧 + 静止兜底 + 空档补位 + 去重 | 大多数视频 |
| `uniform` | 按 `video_sec_per_frame` 等距抽帧（旧行为） | 想固定间隔取样、做对照 |
| `scene` | 只保留硬切点，不做积分补帧、不做静止兜底 | 幻灯片、教程、分镜明确的视频 |

`scene` 对「一镜到底」这类没有硬切的视频可能只出 1 帧；需要覆盖运动过程请用 `auto`。

### 2. 三档精度预设

`quality_tier` 只是一个预设，所有单值都能单独覆盖。

| 档位 | 解码 fps | 打分尺寸 | 最多帧 | 默认宫格 | 单边上限 | 最多图 | 时长上限 | 超时 | 切点阈值 | 切点不应期 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `low`（默认） | 6 | 256×144 | 6 | 3×2 | 1280 | 1 | 5 分钟 | 90s | 16 | 0.5s |
| `medium` | 8 | 320×180 | 12 | 4×3 | 1600 | 1 | 15 分钟 | 180s | 12 | 0.4s |
| `high` | 12 | 480×270 | 24 | 4×3 | 1920 | 2 | 30 分钟 | 240s | 12 | 0.4s |

固定参数：邻帧尖峰倍数 `2.5`、积分补帧 `4 × fps × 3` 分、静止兜底 `20s`、去重阈值 `8`、空档补位最多 1 帧。

### 3. 保留底座的完整链路

- **自动注入**（默认开）：用户发来视频时，在 `OnLLMRequestEvent` 里处理并塞进本次请求；
- **AI 工具**：`read_video` / `read_gif`，可指定路径或链接、可临时加帧；
- **宫格**：带 `t=1.5s` 时间戳，帧多了均衡拆成多张图，不挤成看不清的小格；
- **降级**：没 ffmpeg、超时长、抽帧超时/失败、拼图失败都不会卡住会话；
- **自检**：`/mrstatus`（别名 `媒体状态`）。

### 4. 配置全部是下拉菜单

`_conf_schema.json` 里所有有限取值都是 `"type": "string"` + `"options": [...]`，
AstrBot 面板直接渲染下拉，不需要手打数字。只有 `ffmpeg_path` 是自由文本；
`video_provider_id` 用 AstrBot 的动态 provider 下拉（`_special: "select_provider"`），
列出当前已配置的模型。

### 5. 可选「视频理解模型」

默认留空，跟随当前对话模型，把宫格图直接塞给主模型。配置 `video_provider_id`
后，插件先用选中的 provider 看宫格图生成一段 `<video_analysis>` 分析文字，
再把文字交给主模型回答；主模型因此不需要支持图片。专用模型调用失败、超时或
没返回内容时，自动回退为直接塞图，不阻断本次回答。GIF 不受这个选项影响。

### 6. B 站 / 抖音链接

消息里带 B 站或抖音链接时（`b23.tv`、`bilibili.com`、`v.douyin.com`、`iesdouyin.com`），
插件先借用已安装的「万能解析器」（`astrbot_plugin_parser`）把视频下载到本地，再走同一条
抽帧 / 宫格 / 注入链路：

- 正文里直接发链接（群里要带唤醒前缀，如 `鱼 https://b23.tv/…`；私聊直接发）；
- 引用一条消息后再发链接（引用里的链接也算）；
- QQ 分享卡片同样识别：链接藏在卡片的 Json 字段里（如 `qqdocurl`）也能抽出来；
- 模型用 `read_video` 工具读链接（B 站/抖音页面，或其他 http/https 视频直链）。

同一条消息最多处理 2 个链接。解析器没装、链接不支持、下载超时或链接里没有视频时，
只在说明里写一句原因，不影响正常聊天。`link_timeout` 是解析 + 下载的总预算。

「万能解析器」是可选依赖：不装时其余功能照常，只是链接不会被下载。它自己会先把视频
发到聊天里，插件随后读到同一个缓存文件，因此通常不会下载两次。

## 算法

1. 用 ffmpeg 以 `decode_fps` 解码，缩到打分尺寸（low 256×144 / medium 320×180 / high 480×270），
   `rgb24` 原始帧从 stdout 流式读出，**不落盘**；
2. 每帧缩成 **64×36** 网格，每格取 4 个采样点的 RGB 平均值，再转 HSV；
3. 相邻两帧逐格算分：
   `hueDiff × min(S₁,S₂)/255 + |ΔS| + |ΔV|`，最后除以格数，得到 0–255 的变化分；
4. 判定（延迟一帧，好让「尖峰」能看到后一帧）：
   - **切点**：`score >= cut_abs` 且 `score > 2.5 × max(1, 前一帧, 后一帧)`，
     且距上一刀 ≥ `cut_min_gap`；
   - **积分补帧**：不是切点时把分数累加，累计 ≥ `4 × fps × 3` 且距上一张 ≥ 0.5s，
     补一帧并清零；
   - **静止兜底**：距上一张 ≥ 20s 还没出帧，补一帧（同样过去重）；
   - **去重**：与上一张留下的帧分数 < 8 的 mark/floor 帧丢掉；
   - **尾帧**：结尾和上一张明显不同才补，避免硬切片尾段重复；
   - **空档补位**：预算没用满、整段变化稀疏（至少 3 帧、非静止片、硬切不密集）时，
     在最大时间空档的中点补一帧，避免短场景卡在阈值以下整段没人看；`scene` 模式不补；
5. 选中的时间点再用一次 ffmpeg 按**原分辨率**（受单边上限约束）抽帧，拼宫格；
6. 帧数超过「宫格格数 × 最多图数」时按优先级裁剪：首帧、尾帧、硬切优先，其余均匀保留。

超时长（`video_max_duration_sec`）会退化为逐时间点 seek 的等距抽帧（最多 12 帧），
并在说明里明确写「仅抽帧、未做变化分选帧」，不会假装做过变化分选。

## 配置

在 AstrBot WebUI 的插件配置页里改。数值项都是字符串下拉。**`0` 表示跟随档位**
（宫格/边长三项例外：`0` 分别表示不拆图 / 自动列数 / 不限制边长）；`-1` 只用于
宫格/边长这三项，表示跟随档位。

### 基础

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `enable_gif` | `true` | GIF 阅读总开关 |
| `enable_video` | `true` | 视频阅读总开关 |
| `enable_link_parse` | `true` | B 站/抖音链接解析（依赖万能解析器，没装自动跳过） |
| `link_timeout` | `"90"` | 链接解析 + 下载的总超时（秒），下拉 60/90/120/180/300 |
| `auto_inject` | `true` | 自动注入；关掉后只能靠模型调工具 |
| `raise_image_compress_limit` | `true` | 加载时把 AstrBot 图片压缩上限抬到 2048 |
| `show_labels` | `true` | 宫格上标 `t=1.5s` 时间戳 |
| `ffmpeg_path` | `""` | 手填 ffmpeg 路径，留空自动探测（唯一自由文本） |
| `video_provider_id` | `""` | 视频理解模型；留空跟随当前对话模型（provider 动态下拉） |

### 视频理解模型（可选）

`video_provider_id` 是 AstrBot 的 provider 动态下拉（`_special: "select_provider"`），
不是固定 options，面板会列出当前已配置的 provider 和模型名。留空 = 跟随当前
对话模型，宫格图直接交给主模型。

选中某个 provider 后，链路变成：

```text
视频 → 抽帧/拼宫格 → 选中的视频理解模型看宫格图
     → 生成 <video_analysis> 分析文字 → 主模型据此回答
```

这样主模型即使不支持图片也能回答视频内容。专用模型超时/报错/空回复时，
插件会记录日志并回退为「直接塞图」，不会让本次会话失败。

### 选帧

| 配置项 | 默认 | 可选值 / 说明 |
| --- | --- | --- |
| `quality_tier` | `low` | `low` / `medium` / `high` |
| `select_mode` | `auto` | `auto` / `uniform` / `scene` |
| `decode_fps` | `0` | 0=跟随档位；4/6/8/10/12 |
| `cut_abs` | `0` | 0=跟随档位；8/12/16/20/24 |
| `cut_min_gap_ms` | `0` | 0=跟随档位；300/400/500/600/800 毫秒 |
| `integral_seconds` | `0` | 0=跟随档位；2/3/4/5 秒（积分窗口） |
| `video_max_frames` | `0` | 0=跟随档位；6/9/12/16/20/24/32/48 |
| `max_images` | `0` | 0=跟随档位；1/2/3/4 张 |
| `video_sec_per_frame` | `4` | 仅 `uniform` / 超时长退化时生效；1–10 秒 |

### 宫格与尺寸

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `video_cells_per_grid` | `-1` | -1=跟随档位；0=不拆图；4/6/8/9/12/16/24 |
| `video_grid_columns` | `-1` | -1=跟随档位；0=自动；2–6 列 |
| `image_max_edge` | `-1` | -1=跟随档位；0=不限制；960/1280/1600/1920/2048 |

### 时长与超时

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `video_max_duration_sec` | `0` | 0=跟随档位；300/600/900/1800/3600 秒 |
| `video_timeout_sec` | `0` | 0=跟随档位；90/120/180/240/300 秒 |

### GIF

| 配置项 | 默认 | 说明 |
| --- | --- | --- |
| `gif_max_frames` | `12` | 6/9/12/16/24/32/48 |
| `gif_cells_per_grid` | `9` | 0=不拆图；4/6/9/12/16/24 |
| `gif_grid_columns` | `0` | 0=自动；2–6 列 |

## 安装

### 方式 A：WebUI 上传 zip（推荐）

把插件目录打成 zip，从 AstrBot WebUI「插件 → 安装插件」上传。AstrBot 会读
`requirements.txt` 并自动安装 `imageio-ffmpeg`（约 39 MB，内含 ffmpeg 静态构建）。

### 方式 B：手动拷贝

把 `astrbot_plugin_video_understanding/` 整个目录放进 `data/plugins/`，然后补依赖：

```bash
<AstrBot 的 python> -m pip install -r requirements.txt
```

手动拷贝不会触发 AstrBot 的依赖自动安装；`imageio-ffmpeg` 是懒加载的，不装也能 import，
但视频抽帧会降级。

### 可选：装「万能解析器」

想让插件直接看 B 站/抖音链接，需要另装 `astrbot_plugin_parser`（万能解析器，作者
Zhalslar，从 AstrBot 插件市场安装）。装好后不用改本插件配置；`/mrstatus` 里会显示
`链接解析：开（万能解析器已就绪，超时 90 秒）`。没装时显示 `❌ 没找到万能解析器`，
其余功能不受影响。

### 装完自检

```text
/mrstatus
```

确认 `ffmpeg：` 后面是真实路径，且精度档位/选帧模式符合预期；要用链接解析的，
再看一眼 `链接解析：` 那行是不是「万能解析器已就绪」。

## 本机验收

仓库自带四段基准视频生成脚本和验收脚本，不需要 AstrBot 实例（用 `tests/_stub.py` 打桩）：

```bash
python tests/make_bench.py --out "%TEMP%\video_understanding_bench"
python tests/bench_local.py --dir "%TEMP%\video_understanding_bench" --save
python -m unittest discover -s tests -p "test*.py"
```

`make_bench.py` 生成 15s 五段硬切、20s 静止屏幕、20s 一镜到底、60s 硬切循环四段；
`bench_local.py` 对前三段跑 low / medium / high 三档，再单独测 60s 视频的三档。
回归共 **62 项**，约 0.6s（2026-11-04：`Ran 62 tests in 0.610s / OK`）。

本机（Windows 10，Python 3.10.9，ffmpeg 2023-03-02 build）2026-11-04 三次复跑，
表中为中位数：

| 视频 | 档位 | 耗时 | 出帧 | 结果 |
| --- | --- | --- | --- | --- |
| 15s 五段硬切 | low | 0.78s | `0,3,6,9,12` | 4 个切点全覆盖 |
| 15s 五段硬切 | medium | 0.75s | `0,3,6,9,12` | 同上 |
| 15s 五段硬切 | high | 0.92s | `0,3,6,9,12` | 同上 |
| 20s 一镜到底 | low | 1.87s | 6 帧 | 4 个积分补帧 + 1 个空档补位 |
| 20s 一镜到底 | medium | 1.87s | 6 帧 | 4 个积分补帧 + 1 个空档补位 |
| 20s 一镜到底 | high | 1.98s | 6 帧 | 4 个积分补帧 + 1 个空档补位 |
| 20s 静止屏幕 | low | 0.86s | `0,19.83` | 只给首尾，无重复 |
| 20s 静止屏幕 | medium | 0.91s | `0,19.88` | 同上 |
| 20s 静止屏幕 | high | 0.97s | `0,19.92` | 同上 |
| 60s 硬切循环 | low | 2.08s | 6 帧 | ≤5s |
| 60s 硬切循环 | medium | 2.27s | 12 帧 | — |
| 60s 硬切循环 | high | 2.83s | 20 帧 | — |

以上是同一台机器上三次复跑的中位数，耗时会随磁盘/CPU 负载波动；三次之间最大相差约 0.2s。
`bench_local.py` 还会检查
`uniform` / `scene` / 超时长退化 / 无 ffmpeg 降级 / 选中帧回抽失败降级 / schema 默认值六项。

报告固定写到 `<dir>/bench_report.json`；宫格图只有加 `--save` 时才写到 `<dir>/bench_out/*.png`。
`make_bench.py` 的默认输出是系统临时目录下的 `video_understanding_bench/`；
`bench_local.py` 的 `--dir` 默认值目前写死为 Windows 的 `~/AppData/Local/Temp/video_understanding_bench`，
**Linux / macOS 上必须显式传 `--dir`**，并与 `make_bench.py --out` 指向同一目录。

## 服务器实测

生产环境：阿里云轻量 2C / 1608 MB / Ubuntu 22.04.5，系统 ffmpeg 4.4.2，
AstrBot 4.29.4 + Python 3.12，low 档默认参数，2026-11-04 实测：

| 素材 | 耗时 | 出帧 | 说明 |
| --- | --- | --- | --- |
| 640×360 / 10s H.264 / 205 KB | 0.42–0.67s（中位 0.43s） | 4 帧（硬切 2、积分补帧 1、首尾 1） | 与真实 QQ 消息 `read_video` 同一套处理链路 |
| 1920×1080 / 30fps / 20s | 2.70–3.11s（中位 2.90s） | 6 帧 | 解码是大头，1080p 明显更慢 |

- **并发 1**：同一时刻提交两条 10s 视频，总耗时 0.83s（约为单条 1.94 倍，串行）；
  两条 1080p 并发 7.12s（2.45 倍）。插件内 `Semaphore(1)` 生效，两个请求不会同时解码。
- **内存**：插件进程 RSS 峰值 205 MB（10s 素材）/ 227 MB（1080p 素材）；ffmpeg 子进程
  本身约 55–58 MB。实测期间整机 available 稳定在 580–630 MB，无 OOM、无 swap 增长
  （该机 swap 本底已用约 1.1 GB，与本插件无关）。
- **真机链路**：群里发 `/mrstatus`，返回 `ffmpeg：/usr/bin/ffmpeg`、`自动注入：开`、
  `视频理解模型：跟随当前对话模型`；再用真实 QQ 消息让它 `read_video` 读服务器上的
  640×360 / 10s 样片，返回 4 帧宫格与「硬切 2、积分补帧 1、首尾 1」说明。
- **真机自动注入（2026-11-04 13:51:47）**：群里引用一条视频、@Bot 说「看看这个」，
  日志出现 `视频理解：注入 1 张图、1 段说明（GIF 0 个，视频 1 个）`；模型随即复述了
  画面内容（左侧三块科比、12 秒处淡出），说明宫格图确实进了模型上下文。AstrBot
  MainPID 312496 全程未变（热加载生效，没有重启）。
- **真机 B 站链接（2026-11-04 14:16:45）**：群里 @Bot 发 `https://b23.tv/oDMjP6H`，
  解析器自己的 300 秒防抖跳过了这条，插件直接调它的 `parse_url` 命中缓存
  `BV1Rp4c68EBj-1.mp4`（285 KB），日志为 `链接已解析 … -> …/BV1Rp4c68EBj-1.mp4` 与
  `注入 1 张图、1 段说明（GIF 0 个，视频 1 个，链接 1 个）`；模型回复里复述了
  「左边三块科比、中间一行字、后面淡出变黑」，说明链接视频的宫格也进了上下文。

## 降级策略

| 情况 | 行为 |
| --- | --- |
| 没有 ffmpeg | 视频只回文字说明；GIF 正常（走 Pillow） |
| 视频超过时长上限 | 退化为等距抽帧，注明「仅抽帧、未做变化分选帧」 |
| 解码/打分超时 | 放弃变化分选，退回等距抽帧；再失败只回文字 |
| 选中帧回抽失败 | 退回等距抽帧；仍失败附首帧 |
| 宫格拼图失败 | 退回附首帧 |
| 文件读不出来 / 超过 32 MB | 明确告诉模型「读不出来」 |
| 配置写成脏值 | 自动退回默认值并钳制到合法区间 |
| 链接解析：没装万能解析器 | 跳过链接，说明里注一句「没有找到万能解析器」 |
| 链接解析：平台不支持 / 解析失败 | 只回一句失败原因，正常聊天不受影响 |
| 链接解析：下载超时 | 放弃本轮，下载任务继续跑；下一轮通常能命中缓存 |

## 性能与限制

- 解码是大头。1080p 视频在 2C / 1.6G 的小机器上会明显更慢；解码固定 `-threads 1`，
  插件并发上限为 **1**，避免一条消息里多个视频把 CPU 打满。
- 60s 视频 low 档本机约 2.1s；服务器 1080p / 20s 素材约 2.9s（详见「服务器实测」）。
- 打分用 numpy 时 480 帧约 0.004s，纯 Python 回退约 0.34s；没有 numpy 也能跑，只是慢一点。
- 渐变、闪白、台标闪烁可能被判成切点；`cut_abs` 调高可减少误判。
- 本轮只做画面，不做音频 / ASR。
- 插件通过子进程调用 ffmpeg；如果你的部署环境对子进程有限制，请先确认。

## 来源与许可

本插件包含两个来源：

1. **dsh-see-now**（<https://github.com/SAOS-3624/dsh-see-now>）
   - Copyright 2026 SAOS-3624
   - Apache License 2.0
   - 本插件把 `src/cuts.js` 的 64×36 HSV 网格打分、`src/pipeline.js` 的切点/积分/兜底判定
     移植为 Python，落在 `core/cuts.py` 与 `core/selector.py`。
   - 完整许可证与 NOTICE 见 `third_party/see-now/LICENSE`、`third_party/see-now/NOTICE`。

2. **astrbot_plugin_media_reader v1.2.0**（作者：QQ Agent 项目组）
   - 本插件以其为底座 fork，保留自动注入、工具、宫格、GIF 阅读、降级与 ffmpeg 探测链路。
   - 原分发包内**未附 LICENSE 文件**；本仓库只注明来源，不对底座代码另作授权声明。
   - 如果要二次分发/上架，请先与原作者确认底座代码的授权。

根目录 `NOTICE` 汇总了以上组件。除第三方组件各自的许可证外，本仓库未额外声明许可证。

**授权情况（2026-11-04 更新）**：原始分发包 `astrbot_plugin_media_reader.zip`（v1.2.0）
内没有 LICENSE / NOTICE / 仓库地址 / 联系方式；GitHub、Gitee、插件市场均未检索到
同名公开仓库。逐行比对显示本插件与底座代码约 95% 逐字重合（`core/gif_reader.py`、
`core/grid.py` 为 100%），因此不能视为独立实现。

- 2026-11-04，项目主人确认**已取得原作者对该底座的授权**，因此本插件可以发布、上架；
- 发布时保留根目录 `NOTICE` 与 `third_party/see-now/LICENSE`，并在 README 中继续注明
  底座来源与作者；如原作者后续有任何异议，以原作者意见为准。

## 目录结构

```text
astrbot_plugin_video_understanding/
├── main.py                 插件入口：钩子、工具、指令、配置快照、压缩上限协商
├── core/
│   ├── cuts.py             64×36 HSV 网格 + 相邻帧打分（see-now 移植）
│   ├── selector.py         档位预设、流式解码打分、切点/积分/兜底选帧、预算裁剪
│   ├── video_reader.py     探元信息、等距抽帧、按时间点回抽（select / seek）
│   ├── grid.py             布局算法 + Pillow 拼图
│   ├── media.py            纯计算层：describe_gif / describe_video / compose_grids
│   ├── vision.py           视频理解模型调用：提示词、临时图、清理
│   ├── gif_reader.py       GIF 纯字节解析 + Pillow 抽帧
│   ├── links.py            B 站/抖音链接识别 + 调万能解析器下载
│   └── ffmpeg_path.py      ffmpeg 探测 + 调用 + 元信息解析
├── tests/
│   ├── make_bench.py       生成硬切 / 一镜到底 / 静止 / 60s 基准视频
│   ├── bench_local.py      四段视频 × 三档验收 + 性能报告
│   ├── test_cuts.py        网格/HSV/打分单测
│   ├── test_selector.py    选帧规则单测
│   ├── test_vision.py      视频理解模型调用层单测
│   ├── test_links.py       链接识别 + 解析器调用单测
│   ├── test_config.py      配置表下拉/默认值校验
│   └── _stub.py            脱离 AstrBot 的 import 桩
├── third_party/see-now/    Apache-2.0 LICENSE + NOTICE
├── NOTICE                  第三方组件汇总
├── _conf_schema.json       配置声明（下拉菜单）
├── metadata.yaml           插件元信息
└── requirements.txt        imageio-ffmpeg / pillow
```
