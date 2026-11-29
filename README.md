# Lecture Copilot (PKU Demo)

> **从教学网录播到出版级 LaTeX 讲义的全自动 AI 学习工作流（北京大学实战范例）**  
> **自动化爬取 × 本地 GPU 精准转译与板书关键帧识别 × 按精确时间戳三路提取制笔记**

[![License: MIT](https://img.shields.io/badge/License-MIT-teal.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](requirements.txt)
[![Local GPU Whisper](https://img.shields.io/badge/ASR-Faster--Whisper%20large--v3-1f6e6c.svg)](scripts/extract_lecture.py)
[![XeLaTeX + TikZ](https://img.shields.io/badge/Typesetting-XeLaTeX%20%2B%20TikZ-234b6c.svg)](templates/lecture_note_template.tex)

---

## 核心解决什么问题？

大学硬核专业课（数理经济学、高数、线代、计量等）复习时常见的三个痛点：
1. **录播难沉淀**：教学网回放鉴权复杂、登录态容易过期，一节一节手动下载极耗时间；
2. **纯语音转文字必翻车**：教室混响与老师口音会导致专业术语错听（如把“吉芬商品”听成“积分商品”），而且**只听录音根本看不见黑板推导和关键下标**；
3. **AI 水笔记无法回溯验证**：普通 AI 总结丢掉严谨证明和课堂勘误，复习卡壳时还得拖着两小时视频进度条到处找原话。

本项目以 **北京大学《微观经济学》2026 秋全学期 22 节录播（约 44 小时）** 为实战范例，打通端到端三步闭环：**通宵无人值守跑完全学期拉流与 GPU 提取（8h53m，0 失败）**，随后按时间戳三路交叉对齐编译为 **12 册、135 页带解析 TikZ 矢量图和回看时间戳索引表的 LaTeX 讲义**。

---

## 效果总览与工作流实拍

| 总览：三大核心模块 | 核心一：全自动无人值守爬取 |
| :---: | :---: |
| <img src="docs/images/01_overview.png" width="380" alt="三大核心模块总览"/> | <img src="docs/images/02_crawler.png" width="380" alt="核心一：自动化爬取"/> |
| **核心二：精准转译 & 黑板关键帧识别** | **核心三：时间戳精准提取与制笔记** |
| <img src="docs/images/03_asr_keyframes.png" width="380" alt="核心二：精准录音转译与关键帧识别"/> | <img src="docs/images/04_timestamp_notes.png" width="380" alt="核心三：时间戳精准提取与自动制笔记"/> |

---

## 系统架构（三步闭环）

```mermaid
flowchart LR
    subgraph S1["① 自动化爬取（scripts/batch_fetch_course.py）"]
        A1["Windows DPAPI 加密会话/凭据"] --> A2["课程与回放清单发现 + 时间排序"]
        A2 --> A3["FFmpeg HLS/VOD 无损拉流 + ffprobe 校验"]
        A3 --> A4["断线重登续签 / 防休眠 / 断点增量"]
    end

    subgraph S2["② 本地 GPU 转译 & 关键帧识别（scripts/extract_lecture.py）"]
        B1["16kHz 单声道音频 + 课件动态热词注入"] --> B2["CUDA faster-whisper large-v3 转写"]
        B3["Pass 1: MAD 低运动平台与锐度峰值扫描"] --> B4["Pass 2: SSIM 去重导出高清黑板/PPT 帧"]
        B2 --> B5["emphasis_report.md 考点与低置信预警"]
        B4 --> B5
    end

    subgraph S3["③ 时间戳三路提取与成书（prompts/ + templates/）"]
        C1["逐字稿 × 黑板关键帧 × 课件 PDF 交叉核验"] --> C2["XeLaTeX 排版 + 解析级 TikZ 矢量重绘"]
        C2 --> C3["PyMuPDF 导图逐页视觉查错"]
        C3 --> C4["带秒级时间戳索引的出版级 PDF"]
    end

    S1 --> S2 --> S3
```

---

## 三大核心模块技术细节

### 1. 自动化爬取（`pku_vault.py` · `pku_replay_workflow.py` · `batch_fetch_course.py`）
- **本地加密凭据与会话复用**：通过 Windows `CryptProtectData` / `CryptUnprotectData`（DPAPI）将学号/密码及 Cookie 加密存储在用户主目录（`~/.pku_vault.dpapi`、`~/.pku_session.dpapi`），**绝不明文落盘或输出到终端**。
- **两阶段解耦 + 断线自愈**：Phase 1 趁登录态新鲜一口气拉完所有缺失 `.mp4`（遇到会话或签名过期自动间隔 5 秒强制无头重登并刷新 `playVideo.action` 签名）；Phase 2 在本地离线跑显卡提取。
- **工程防呆**：单实例 PID 锁（`_batch.lock`）、`SetThreadExecutionState` 阻止运行期系统休眠、`_batch_status.json` 原子状态写入、`ffprobe` 完整性校验、以及增量运行自动跳过已下载/已提取课节。

### 2. 精准录音转译 & 识别关键帧（`extract_lecture.py`）
- **课程领域热词注入**：通过 `parse_courseware.py` 从课件（`.pdf` / `.pptx` / `.docx`）提取高频专业术语，与内置学科词表共同注入 `Whisper large-v3` `initial_prompt`，并用 `OpenCC` 统一转为简体中文。
- **考点信号与低置信雷达**：自动匹配口头强调词（如“重点 / 考点 / 考试 / 记住 / 非常重要”）与画面线索，关联最近关键帧生成 `emphasis_report.md`。
- **双遍板书关键帧提取**：
  - **Pass 1**：用 FFmpeg 管道将视频流降采样为 `320x180` 灰度帧（绕开 OpenCV 对 Windows 中文路径的兼容坑），通过帧间 MAD（`0.025` 平台阈值）锁定黑板停顿稳定区，并在切换前最后 3 帧中选取拉普拉斯方差（清晰度）最高的一帧；
  - **Pass 2**：用结构相似度 `SSIM`（默认阈值 `0.92`）合并重复帧，仅对真正发生内容变化的时刻回源抽出全分辨率 `.jpg` 关键帧。

### 3. 按精确时间戳提取内容并制作笔记（`prompts/` · `templates/`）
- **三路证据交叉核验**：AI 编写时必须同时对照 **该时间段逐字稿 + 同刻真实黑板关键帧图片 + 对应课件原页**，避免语音错听导致的幻觉，并完整保留老师指出的教材推导漏洞与黑板细节。
- **出版级排版与视觉自检**：基于 `templates/lecture_note_template.tex` 生成极简学术讲义，使用解析参数化 TikZ 绘制曲线，双遍 `XeLaTeX` 编译确保 **0 报错、0 书签警告**，并用 `PyMuPDF` 导出页面 PNG 目视核查零重叠。

---

## 目录结构

```text
lecture-copilot-pku-demo/
├── README.md
├── LICENSE
├── .gitignore
├── .env.example
├── requirements.txt
├── scripts/
│   ├── pku_vault.py              # Windows DPAPI 加密凭据与会话缓存
│   ├── pku_replay_workflow.py    # 教学网认证、课程发现、单节抓取与提取入口
│   ├── batch_fetch_course.py     # 全学期无人值守两阶段批量抓取+提取调度器
│   ├── extract_lecture.py        # GPU Whisper 转写 + 双遍 SSIM 关键帧提取
│   ├── parse_courseware.py       # PDF/PPTX/DOCX/SRT/VTT 课件与热词解析
│   └── run_batch.ps1             # 一键后台启动 / -Status 查进度 / -Stop 停止
├── templates/
│   └── lecture_note_template.tex # XeLaTeX + TikZ 课堂笔记标准模板
├── prompts/
│   ├── SKILL.md                  # AI 助教与三路交叉校对核心规范
│   └── note_author_prompt.md     # 并发成书子智能体标准提示词
└── docs/
    └── images/                   # 四张工作流架构与实测展示图
```

---

## 快速上手（Quick Start）

### 环境准备
- **操作系统**：Windows 10 / 11（`pku_vault.py` 与 `SetThreadExecutionState` 针对 Windows DPAPI 设计；仅使用 `extract_lecture.py` 时可跨平台运行）
- **基础依赖**：Python 3.10+、Microsoft Edge（用于 IAAA 初次或二次验证登录）、`ffmpeg` & `ffprobe` 已加入 `PATH`、TeX Live / MiKTeX（含 `xelatex` 与 `ctex` 宏包）
- **GPU 加速（强烈推荐）**：NVIDIA 显卡 + CUDA 12 / cuDNN 9（如无独立显卡，脚本会自动回退至 CPU `int8` 模式）

### 第 1 步：克隆本仓库与依赖解析器
```powershell
git clone https://github.com/jasperinharlan-hash/lecture-copilot-pku-demo.git
cd lecture-copilot-pku-demo

pip install -r requirements.txt

# 克隆上游北大教学网解析库至 vendor/PKU-Get（默认自动检索路径）
git clone https://github.com/robin0505/PKU-Get.git vendor/PKU-Get
```
*(可选)* 复制 `.env.example` 为 `.env` 或设置环境变量覆盖默认保存目录（默认保存在 `./replays`）。

### 第 2 步：一次性加密配置账号与查看课程
```powershell
# 弹窗保存凭据至本机 Windows DPAPI（后续无需再输密码）
python scripts/pku_replay_workflow.py --setup

# 列出当前学期课程（默认无头模式；若触发二次验证会自动切出 Edge 窗口等待输入）
python scripts/pku_replay_workflow.py --list-courses

# 列出指定课程的所有回放与时间顺序
python scripts/pku_replay_workflow.py --course "微观经济学" --list-replays
```

### 第 3 步：抓取与 GPU 预处理（单节 / 整学期批量）
```powershell
# A. 仅抓取并预处理最新一节课
python scripts/pku_replay_workflow.py --course "微观经济学" --latest --extract

# B. 整学期批量全自动空跑预览（不下载，先确认将跳过与待抓取的节次）
python scripts/batch_fetch_course.py --course "微观经济学" --dry-run

# C. 后台无人值守跑完全学期批量下载 + GPU 提取（支持随时断点续传）
powershell -ExecutionPolicy Bypass -File scripts/run_batch.ps1 -Course "微观经济学"

# 查看实时进度 / 停止任务
powershell -ExecutionPolicy Bypass -File scripts/run_batch.ps1 -Course "微观经济学" -Status
powershell -ExecutionPolicy Bypass -File scripts/run_batch.ps1 -Course "微观经济学" -Stop
```

### 第 4 步：按时间戳制作出版级笔记
预处理完成后，每节课在 `replays/<课程名>/_lecture_extracted/<课次名>/` 下都会生成：
- `transcript.txt` / `transcript.srt` / `segments.json`（带精确时间戳的简体逐字稿）
- `frames/*.jpg` 与 `frames_index.md`（智能去重后的关键板书/PPT 帧及时间索引）
- `emphasis_report.md`（老师口头重点、画图线索与低置信度预警）

将上述产物与 `prompts/note_author_prompt.md`、`templates/lecture_note_template.tex` 交给你的 AI Agent（如 Claude Code / Antigravity / Codex 等），即可按章生成并双遍编译 `.pdf` 讲义。

---

## 跨校 / 其他课程如何迁移？

本仓库刻意将**数据获取层**与**预处理/成书层**完全解耦：
- **非北大高校 / 本地已有课程视频**：直接跳过 Step 1，将任意来源的 `.mp4/.mkv` 放入目录后运行：
  ```powershell
  python scripts/extract_lecture.py "path/to/videos_dir" --course econ --courseware "path/to/slides_dir"
  ```
  `extract_lecture.py` 原生支持高数、线代、概率统计、宏微观经济学、货币银行学等热词预设，也可通过 `--prompt "自定义术语"` 扩展至计算机、物理、法学等任意学科。
- **更换网校爬虫**：只需替换或改写 `scripts/pku_replay_workflow.py` 中的认证与拉流入口，Step 2 调度器与 Step 3 笔记管线无需任何改动。

---

## 隐私、安全与学术版权说明

1. **凭据零明文风险**：本项目不附带、不收集任何学号、密码或 Cookie；所有认证信息由用户在本机通过 Windows DPAPI 加密后仅保存在本地用户目录（`~/.pku_vault.dpapi`）。
2. **数据完全本地闭环**：视频拉流、Whisper 转写与关键帧提取全部在本地硬件完成，不会将未授权课程音视频上传至第三方云端转写服务。
3. **仅限个人学习备份**：使用自动抓取脚本请严格遵守所在高校教学平台规范与版权法规，切勿对外传播受版权保护的课程原视频、原版教材或讲义文件。本项目仓库亦严格不包含任何课程原视频、原版课件或私人讲义。

---

## 致谢（Acknowledgments）

- [robin0505/PKU-Get](https://github.com/robin0505/PKU-Get)：提供北京大学教学网课程与回放基础解析能力（需由使用者按需自行克隆至 `vendor/PKU-Get`）。
- [SYSTRAN/faster-whisper](https://github.com/SYSTRAN/faster-whisper)：提供高速 CTranslate2 推理引擎支持本地 GPU `large-v3` 转写。
- [PyMuPDF](https://github.com/pymupdf/PyMuPDF)、[FFmpeg](https://ffmpeg.org/)、[OpenCV](https://opencv.org/) 与 [scikit-image](https://scikit-image.org/)：支撑课件解析、流媒体拉流及双遍 SSIM 关键帧识别。
