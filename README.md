# Lecture Copilot (PKU Demo)

**End-to-end automated workflow for turning university lecture recordings into timestamp-anchored, publication-grade LaTeX notes.**

[![License: MIT](https://img.shields.io/badge/License-MIT-teal.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](requirements.txt)
[![ASR: Faster-Whisper large-v3](https://img.shields.io/badge/ASR-Faster--Whisper%20large--v3-1f6e6c.svg)](scripts/extract_lecture.py)
[![Typesetting: XeLaTeX + TikZ](https://img.shields.io/badge/Typesetting-XeLaTeX%20%2B%20TikZ-234b6c.svg)](templates/lecture_note_template.tex)

---

## Overview

Recording-heavy university courses often suffer from three friction points during review:

1. **Tedious manual downloading**: Campus portals frequently expire session tokens and signed media URLs across multi-hour playlists.
2. **Audio-only transcription errors**: Classroom reverb and instructor accents distort technical terminology, while transcripts alone miss blackboard derivations, subscripts, and diagrams.
3. **Unverifiable AI summaries**: Generic LLM summaries strip out rigorous proofs and make it impossible to jump back to the exact minute of the lecture when revising.

**Lecture Copilot** solves all three in an offline-first, three-stage pipeline demonstrated on a full-semester PKU portal setup—fully decoupled so Stage 2 and Stage 3 work on any local video archive from any institution.

---

## Architecture

```mermaid
flowchart LR
    subgraph S1["1. Automated Replay Crawling"]
        A1["Windows DPAPI Encrypted Vault & Session Cache"] --> A2["Course & Chronological Replay Discovery"]
        A2 --> A3["FFmpeg Lossless HLS/VOD Pull + ffprobe Check"]
        A3 --> A4["Auto Re-Login Retry / Sleep Guard / Resume"]
    end

    subgraph S2["2. Local GPU ASR & Keyframe Detection"]
        B1["16 kHz Mono Audio + Slide Hotword Injection"] --> B2["CUDA faster-whisper large-v3 Transcription"]
        B3["Pass 1: MAD Low-Motion Plateau & Sharpness Peak"] --> B4["Pass 2: SSIM Deduplication -> Full-Res Frames"]
        B2 --> B5["emphasis_report.md Signals & Low-Conf Alerts"]
        B4 --> B5
    end

    subgraph S3["3. Timestamp-Aligned Note Synthesis"]
        C1["Transcript x Keyframe Images x Courseware PDF"] --> C2["XeLaTeX + Analytic TikZ Vector Diagrams"]
        C2 --> C3["PyMuPDF Page-by-Page Visual QA"]
        C3 --> C4["Publication-Grade PDF with Timestamp Index"]
    end

    S1 --> S2 --> S3
```

---

## Core Modules

### 1. Automated Crawling (`pku_vault.py`, `pku_replay_workflow.py`, `batch_fetch_course.py`)
- **DPAPI Credential & Cookie Vault**: Encrypts portal credentials and browser cookies at rest via Windows `CryptProtectData` / `CryptUnprotectData` (`~/.pku_vault.dpapi`, `~/.pku_session.dpapi`). Plaintext credentials are never written to disk or echoed to stdout.
- **Two-Phase Batch Orchestration**:
  - **Phase 1 (Download first)**: Pulls all missing `.mp4` replays while session cookies are fresh, automatically refreshing expired sessions via headless Edge and validating each file with `ffprobe`.
  - **Phase 2 (Offline GPU extraction)**: Processes all validated videos sequentially in a single Python process so `faster-whisper` remains warm on GPU across the entire course.
- **Unattended Reliability**: Includes PID lockfile protection (`_batch.lock`), Windows `SetThreadExecutionState` sleep prevention, atomic JSON progress checkpoints (`_batch_status.json`), and incremental runs that skip previously completed episodes.

### 2. Local GPU Transcription & Blackboard Keyframe Extraction (`extract_lecture.py`, `parse_courseware.py`)
- **Domain Hotword Injection**: Parses course slides and notes (`.pdf`, `.pptx`, `.docx`, `.srt`, `.vtt`) via `parse_courseware.py` to inject domain vocabulary directly into Whisper's `initial_prompt`.
- **Emphasis & Low-Confidence Radar**: Generates `emphasis_report.md`, pairing timestamped spoken exam/proof cues and low-`avg_logprob` segments with their nearest extracted keyframe.
- **Two-Pass Smart Keyframe Selection**:
  - **Pass 1 (FFmpeg Grayscale Pipe)**: Scans downsampled `320x180` grayscale frames via `ffmpeg` (avoiding OpenCV Unicode path issues on Windows), identifies low-motion plateaus (`MAD < 0.025`), and picks the sharpest frame (highest Laplacian variance) in each plateau's tail.
  - **Pass 2 (SSIM Deduplication)**: Compares candidate timestamps against the previous kept keyframe (`SSIM < 0.92` or `MAD >= 0.06` threshold) and exports full-resolution `.jpg` frames for visual inspection.

### 3. Timestamp-Aligned Note Generation (`prompts/`, `templates/`)
- **Three-Way Evidence Cross-Check**: Guides AI coding/authoring agents (`prompts/note_author_prompt.md`, `prompts/SKILL.md`) to cross-verify each timestamp window across **(a) transcript text**, **(b) extracted blackboard frames**, and **(c) reference slides** before typesetting proofs.
- **Minimalist Academic LaTeX Template**: Uses `templates/lecture_note_template.tex` (`ctexart`, `tcolorbox`, `tikz`, `hyperref`) with concise inline symbol definitions, parametric TikZ plots, zero bookmark warnings, and a per-chapter timestamp review index table.

---

## Repository Layout

```text
lecture-copilot-pku-demo/
├── README.md
├── LICENSE
├── .gitignore
├── .env.example
├── requirements.txt
├── scripts/
│   ├── pku_vault.py              # Windows DPAPI credential & session cookie encryption
│   ├── pku_replay_workflow.py    # Portal auth, course discovery & single-episode runner
│   ├── batch_fetch_course.py     # Two-phase unattended full-course downloader + extractor
│   ├── extract_lecture.py        # GPU Whisper ASR + two-pass SSIM keyframe pipeline
│   ├── parse_courseware.py       # PDF/PPTX/DOCX/SRT/VTT courseware & hotword parser
│   └── run_batch.ps1             # Detached PowerShell launcher (-Status / -Stop helpers)
├── templates/
│   └── lecture_note_template.tex # XeLaTeX + TikZ academic lecture note template
├── prompts/
│   ├── SKILL.md                  # AI tutor & derivation workflow specification
│   └── note_author_prompt.md     # Subagent prompt for timestamp-aligned LaTeX synthesis
└── docs/
    └── images/                   # Workflow showcase graphics
```

---

## Quick Start

### Prerequisites
- **OS**: Windows 10 / 11 (required for Windows DPAPI in `pku_vault.py` and sleep guard in `batch_fetch_course.py`; `extract_lecture.py` itself is cross-platform)
- **Tools**: Python 3.10+, Microsoft Edge, `ffmpeg` and `ffprobe` on `PATH`, TeX Live or MiKTeX (`xelatex`)
- **Hardware (Recommended)**: NVIDIA GPU with CUDA 12 / cuDNN 9 (automatically falls back to CPU `int8` if CUDA is unavailable)

### Step 1: Clone & Install Dependencies

```powershell
git clone https://github.com/jasperinharlan-hash/lecture-copilot-pku-demo.git
cd lecture-copilot-pku-demo

pip install -r requirements.txt

# Clone the upstream PKU portal parser separately (resolved from ./vendor/PKU-Get by default)
git clone https://github.com/robin0505/PKU-Get.git vendor/PKU-Get
```

*(Optional)* Copy `.env.example` to `.env` or set environment variables (`LECTURE_DOWNLOAD_DIR`, `PKU_GET_DIR`, `LECTURE_COURSEWARE_DIR`, `LECTURE_CUDA_DLL_DIRS`, `CLOUD_SYNC_DIR`).

### Step 2: One-Time Encrypted Login Setup & Discovery

```powershell
# Save portal credentials encrypted under your current Windows user (DPAPI)
python scripts/pku_replay_workflow.py --setup

# List enrolled courses (switches to visible Edge automatically if 2FA/OTP is prompted)
python scripts/pku_replay_workflow.py --list-courses

# Inspect chronological replay list for a target course
python scripts/pku_replay_workflow.py --course "<COURSE_NAME>" --list-replays
```

### Step 3: Download & Extract (Single Lecture or Full-Course Batch)

```powershell
# A. Fetch and preprocess only the latest lecture
python scripts/pku_replay_workflow.py --course "<COURSE_NAME>" --latest --extract

# B. Dry-run full-course batch plan without downloading or transcoding
python scripts/batch_fetch_course.py --course "<COURSE_NAME>" --dry-run

# C. Launch unattended background batch run (safe to resume incrementally anytime)
powershell -ExecutionPolicy Bypass -File scripts/run_batch.ps1 -Course "<COURSE_NAME>"

# Check live progress or stop the background batch job
powershell -ExecutionPolicy Bypass -File scripts/run_batch.ps1 -Course "<COURSE_NAME>" -Status
powershell -ExecutionPolicy Bypass -File scripts/run_batch.ps1 -Course "<COURSE_NAME>" -Stop
```

### Step 4: Generate Timestamp-Anchored LaTeX Notes

Once extraction completes, each episode folder under `replays/<COURSE_NAME>/_lecture_extracted/<EPISODE>/` contains:
- `transcript.txt`, `transcript.srt`, `segments.json` (timestamped transcription)
- `frames/*.jpg` and `frames_index.md` (deduplicated blackboard/slide keyframes)
- `emphasis_report.md` (exam cues, visual derivation cues, low-confidence alerts)

Feed these artifacts together with `prompts/note_author_prompt.md` and `templates/lecture_note_template.tex` to your AI coding agent to synthesize chapter `.tex` notes, compile twice with `xelatex`, and visually verify rendered pages via PyMuPDF.

---

## Adapting to Other Universities or Video Archives

Because **data acquisition** is strictly separated from **preprocessing and note synthesis**:
- **Already have local `.mp4` / `.mkv` recordings?** Skip Stage 1 completely and run Stage 2 directly on any folder:
  ```powershell
  python scripts/extract_lecture.py "path/to/videos_dir" --course econ --courseware "path/to/slides_dir"
  ```
  You can customize domain terminology via `--prompt "<comma-separated domain terms>"` for mathematics, computer science, physics, law, or any technical subject.
- **Different campus portal?** Replace only the session/URL resolver in `scripts/pku_replay_workflow.py` while keeping `batch_fetch_course.py`, `extract_lecture.py`, and all note-generation prompts unchanged.

---

## Privacy, Security & Copyright Notice

1. **Zero Plaintext Secrets**: No credentials, cookies, or personal identifiers are stored in this repository. Local authentication state is encrypted via Windows DPAPI and stays strictly on your machine.
2. **Offline Media Processing**: All video downloads, Whisper ASR inference, and frame extractions execute locally without uploading private course media to third-party transcription services.
3. **Personal Study Use Only**: Comply with your institution's acceptable-use policies and copyright regulations. This repository contains no copyrighted lecture videos, textbook PDFs, or course slides.

---

## Acknowledgments

- [robin0505/PKU-Get](https://github.com/robin0505/PKU-Get) for PKU portal course & replay resolution (cloned separately by users into `vendor/PKU-Get`).
- [SYSTRAN/faster-whisper](https://github.com/SYSTRAN/faster-whisper) for fast local CTranslate2 Whisper inference.
- [PyMuPDF](https://github.com/pymupdf/PyMuPDF), [FFmpeg](https://ffmpeg.org/), [OpenCV](https://opencv.org/), and [scikit-image](https://scikit-image.org/) for document parsing, lossless stream capture, and SSIM frame analysis.
