# -*- coding: utf-8 -*-
"""
extract_lecture.py - Local Lecture Video Preprocessing Pipeline for econ-math-tutor.

Extracts:
  1. Timestamped Simplified Chinese transcript (segments.json, transcript.srt, transcript.txt)
     using faster-whisper on CUDA/CPU with economics/math domain hotwords & OpenCC t2s.
  2. Deduplicated blackboard & slide keyframes (frames/*.jpg, frames_index.json, frames_index.md)
     via two-pass FFmpeg + SSIM/MAD plateau pre-transition selection (safe on Windows Unicode paths).
  3. Exam emphasis, visual cue, and low-confidence review report (emphasis_report.md, manifest.json).
"""

import argparse
import collections
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import cv2
import numpy as np
from skimage.metrics import structural_similarity as compare_ssim

try:
    from opencc import OpenCC
except ImportError:
    OpenCC = None

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".flv", ".webm", ".avi", ".ts", ".m4v"}
SCAN_W = 320
SCAN_H = 180

COURSE_PROMPTS: Dict[str, str] = {
    "micro": (
        "微观经济学, 偏好, 效用最大化, 支出最小化, 边际替代率, MRS, 马歇尔需求, "
        "希克斯需求, 斯勒茨基方程, 拉格朗日乘子, 库恩塔克条件, 包络定理, 罗伊恒等式, "
        "谢泼德引理, 科布-道格拉斯, CES, 纳什均衡, 沃尔拉斯均衡, 消费者剩余"
    ),
    "macro": (
        "宏观经济学, 索洛模型, 拉姆齐模型, OLG, 欧拉方程, 贝尔曼方程, 哈密顿量, "
        "横截条件, IS-LM, AS-AD, 菲利普斯曲线, 泰勒规则, 理性预期, 李嘉图等价, "
        "总供给, 总需求, 货币政策, 财政政策, 稳态"
    ),
    "money": (
        "货币银行学, 货币搜寻理论, 新货币主义, Diamond模型, Kiyotaki-Wright, "
        "Lagos-Wright, Shi-Trejos-Wright, 贝尔曼方程, 纳什议价, 弗里德曼规则, "
        "流动性溢价, 货币中性, 影子银行, 美联储, 稳态均衡"
    ),
    "prob": (
        "概率论与数理统计, 大数定律, 中心极限定理, 极大似然估计, 矩估计, 充分统计量, "
        "置信区间, 假设检验, 贝叶斯公式, 协方差矩阵, 特征函数, 正态分布, 卡方分布, "
        "t分布, F分布, 泊松分布, 无偏性, 一致性"
    ),
    "linalg": (
        "线性代数, 高等代数, 行列式, 矩阵的秩, 线性无关, 线性变换, 特征值, 特征向量, "
        "相似对角化, 若尔当标准型, 正定矩阵, 奇异值分解, 正交投影, 克莱姆法则, 极大线性无关组"
    ),
    "econ": (
        "经济学, 最优化, 一阶条件, FOC, 二阶条件, SOC, 边际效用, 边际成本, "
        "拉格朗日, 均衡, 弹性, 推导, 证明, 假设"
    ),
}

EXAM_SIGNAL_REGEX = re.compile(
    r"(重点|考点|必考|注意|容易错|易错|易混|记住|背下来|考试|期末|期中|往年|去年|"
    r"作业|习题|非常重要|核心|一定要会|自己推|推一遍|反例|特例|陷阱|坑|不要忘|"
    r"千万别|区别在于|本质上|直觉)"
)

VISUAL_CUE_REGEX = re.compile(
    r"(黑板|看这里|画个图|画图|写一下|代入|求导|这个式子|左边|右边|移项|"
    r"曲线|斜率|切线|均衡|矩阵|行列式|推导|证明)"
)

_MODEL_CACHE: Dict[Tuple[str, str, str], object] = {}
_OPENCC_T2S = OpenCC("t2s") if OpenCC is not None else None
_DLL_DIR_HANDLES: List[object] = []
_CUDA_DLLS_CONFIGURED = False


def _configure_cuda_dll_paths() -> List[str]:
    """Register existing CUDA 12 / cuDNN 9 DLL directories on Windows once."""
    global _CUDA_DLLS_CONFIGURED
    if sys.platform != "win32" or _CUDA_DLLS_CONFIGURED:
        return []
    _CUDA_DLLS_CONFIGURED = True

    candidates: List[Path] = []
    env_dirs = os.environ.get("LECTURE_CUDA_DLL_DIRS", "") or os.environ.get("ECON_TUTOR_CUDA_DLL_DIRS", "")
    for item in env_dirs.split(";"):
        item = item.strip()
        if item:
            candidates.append(Path(item))

    candidates.extend([
        Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "cublas" / "bin",
        Path(sys.prefix) / "Lib" / "site-packages" / "nvidia" / "cudnn" / "bin",
        Path(sys.prefix) / "Lib" / "site-packages" / "torch" / "lib",
    ])

    added: List[str] = []
    seen = set()
    current_path_parts = os.environ.get("PATH", "").split(os.pathsep)
    for d in candidates:
        d_str = str(d)
        if d_str in seen or not d.is_dir():
            continue
        seen.add(d_str)
        try:
            handle = os.add_dll_directory(d_str)
            _DLL_DIR_HANDLES.append(handle)
        except OSError:
            pass
        if d_str not in current_path_parts:
            os.environ["PATH"] = d_str + os.pathsep + os.environ.get("PATH", "")
            current_path_parts.insert(0, d_str)
        added.append(d_str)
    return added


def parse_timestamp(value: str) -> float:
    """Parse '900', '15:00', or '01:15:30' (optionally with decimals) into seconds."""
    text = str(value).strip()
    if not text:
        raise ValueError("Empty timestamp")
    parts = text.split(":")
    if len(parts) == 1:
        return float(parts[0])
    if len(parts) == 2:
        m, s = parts
        return int(m) * 60 + float(s)
    if len(parts) == 3:
        h, m, s = parts
        return int(h) * 3600 + int(m) * 60 + float(s)
    raise ValueError(f"Unsupported timestamp format: {value}")


def format_ts(seconds: float) -> str:
    """Format seconds as MM:SS (<3600) or HH:MM:SS (>=3600)."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def format_srt_ts(seconds: float) -> str:
    """Format seconds as HH:MM:SS,mmm for SRT subtitles."""
    ms_total = max(0, int(round(seconds * 1000)))
    h, rem = divmod(ms_total, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def format_fname_ts(seconds: float) -> str:
    """Format seconds as filename-safe '00m42s' or '01h05m12s'."""
    total = max(0, int(round(seconds)))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}h{m:02d}m{s:02d}s"
    return f"{m:02d}m{s:02d}s"


def to_simplified(text: str) -> str:
    """Convert text to Simplified Chinese when OpenCC is available."""
    if not text:
        return ""
    if _OPENCC_T2S is not None:
        return _OPENCC_T2S.convert(text)
    return text


def _load_parse_courseware():
    """Import parse_courseware from sibling scripts/parse_courseware.py."""
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from parse_courseware import parse_courseware
    return parse_courseware


def _extract_courseware_terms(courseware_path: str, max_terms: int = 25) -> List[str]:
    """Extract frequent capitalized English terms, math acronyms, and Chinese headings."""
    p = Path(courseware_path)
    if not p.exists():
        print(f"[Warn] Courseware path not found: {courseware_path}", file=sys.stderr)
        return []

    parse_fn = _load_parse_courseware()
    supported_exts = {".pptx", ".pdf", ".docx", ".md", ".txt"}
    files = [p] if p.is_file() else [
        f for f in sorted(p.rglob("*")) if f.is_file() and f.suffix.lower() in supported_exts
    ]

    en_counter: collections.Counter = collections.Counter()
    zh_counter: collections.Counter = collections.Counter()

    for f in files[:20]:
        text = parse_fn(str(f))
        if not text:
            continue
        for tok in re.findall(r"\b[A-Z][A-Za-z0-9\-]{1,15}\b", text):
            if tok not in {"Slide", "Page", "Table", "Data", "PDF", "PPT", "THE", "AND", "FOR"}:
                en_counter[tok] += 1
        for line in text.splitlines():
            clean = line.strip().lstrip("-•#*0123456789.、 ")
            if 2 <= len(clean) <= 12 and re.fullmatch(r"[\u4e00-\u9fff]+", clean):
                zh_counter[clean] += 1
            for zh_tok in re.findall(r"[\u4e00-\u9fff]{2,8}", clean):
                if zh_tok not in {"我们", "这个", "可以", "如果", "因为", "所以", "但是", "问题", "如下"}:
                    zh_counter[zh_tok] += 1

    terms: List[str] = []
    seen = set()
    for tok, _ in en_counter.most_common(12):
        if tok not in seen:
            seen.add(tok)
            terms.append(tok)
    for tok, _ in zh_counter.most_common(20):
        if tok not in seen:
            seen.add(tok)
            terms.append(tok)
        if len(terms) >= max_terms:
            break
    return terms[:max_terms]


def build_initial_prompt(
    course: str = "econ",
    courseware: Optional[str] = None,
    extra_prompt: str = "",
) -> str:
    """Build a ~220-char Simplified Chinese + domain hotword prompt for Whisper."""
    prefix = "以下是高校经济学/数学课程的简体中文课堂讲解，包含公式推导与中英文专业术语："
    base_terms = COURSE_PROMPTS.get(course.lower(), COURSE_PROMPTS["econ"])
    chunks = [prefix, base_terms]

    if courseware:
        cw_terms = _extract_courseware_terms(courseware)
        if cw_terms:
            chunks.append(", ".join(cw_terms))
    if extra_prompt:
        chunks.append(extra_prompt.strip())

    combined = " ".join(c for c in chunks if c)
    # Deduplicate comma-separated terms while preserving order and cap length ~220 chars
    body = combined[len(prefix):].strip()
    seen = set()
    deduped = []
    for item in re.split(r"[,，\s]+", body):
        item = item.strip()
        if item and item not in seen:
            seen.add(item)
            deduped.append(item)

    result = prefix
    for item in deduped:
        candidate = f"{result}{item}，" if result == prefix else f"{result}, {item}"
        if len(candidate) > 220:
            break
        result = candidate
    return result.rstrip("，, ")


def probe_duration(media_path: Path) -> float:
    """Return media duration in seconds using ffprobe."""
    cmd = [
        "ffprobe",
        "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(media_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"ffprobe failed on {media_path}: {res.stderr.strip()}")
    return float(res.stdout.strip())


def extract_audio_wav(
    video_path: Path,
    wav_path: Path,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
) -> None:
    """Extract 16kHz mono PCM WAV from video using FFmpeg."""
    cmd = ["ffmpeg", "-y", "-v", "error"]
    if start_sec is not None and start_sec > 0:
        cmd.extend(["-ss", f"{start_sec:.3f}"])
    cmd.extend(["-i", str(video_path)])
    if duration_sec is not None and duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])
    cmd.extend(["-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(wav_path)])

    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0 or not wav_path.exists():
        raise RuntimeError(f"ffmpeg audio extraction failed: {res.stderr.strip()}")


def resolve_device_and_compute(device: str, compute_type: str) -> Tuple[str, str]:
    """Resolve device ('cuda' or 'cpu') and compute_type."""
    _configure_cuda_dll_paths()
    resolved_device = device
    if resolved_device == "auto":
        try:
            import ctranslate2
            resolved_device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
        except Exception:
            resolved_device = "cpu"

    resolved_compute = compute_type
    if resolved_compute == "auto":
        resolved_compute = "float16" if resolved_device == "cuda" else "int8"

    return resolved_device, resolved_compute


def get_whisper_model(model_size: str, device: str, compute_type: str):
    """Load and cache WhisperModel across batch runs (offline-first)."""
    key = (model_size, device, compute_type)
    if key in _MODEL_CACHE:
        return _MODEL_CACHE[key]

    from faster_whisper import WhisperModel

    try:
        model = WhisperModel(model_size, device=device, compute_type=compute_type, local_files_only=True)
    except Exception as err:
        err_str = str(err).lower()
        if any(k in err_str for k in ("local_files_only", "not found", "cannot find", "no such file", "entry")):
            print(f"[ASR] Local cache miss for {model_size}, downloading/loading online...", flush=True)
            model = WhisperModel(model_size, device=device, compute_type=compute_type, local_files_only=False)
        else:
            raise

    _MODEL_CACHE[key] = model
    return model


def _run_whisper_pass(
    wav_path: Path,
    model_size: str,
    resolved_device: str,
    resolved_compute: str,
    language: str,
    beam_size: int,
    initial_prompt: str,
    condition_on_prev: bool,
    start_offset_sec: float,
) -> List[Dict]:
    """Load cached model and decode WAV segments."""
    print(f"[ASR] Loading model={model_size} device={resolved_device} compute={resolved_compute}...", flush=True)
    model = get_whisper_model(model_size, resolved_device, resolved_compute)

    lang_arg = None if language.lower() == "auto" else language
    segments_iter, info = model.transcribe(
        str(wav_path),
        language=lang_arg,
        beam_size=beam_size,
        initial_prompt=initial_prompt or None,
        vad_filter=True,
        vad_parameters={"min_silence_duration_ms": 700, "speech_pad_ms": 250},
        condition_on_previous_text=condition_on_prev,
        no_speech_threshold=0.6,
    )

    segments: List[Dict] = []
    for idx, seg in enumerate(segments_iter, start=1):
        text = to_simplified(seg.text.strip())
        if not text:
            continue
        segments.append({
            "id": idx,
            "start": round(float(seg.start) + start_offset_sec, 3),
            "end": round(float(seg.end) + start_offset_sec, 3),
            "text": text,
            "avg_logprob": round(float(seg.avg_logprob), 4),
            "no_speech_prob": round(float(seg.no_speech_prob), 4),
        })
    print(
        f"[ASR] Transcribed {len(segments)} segments "
        f"(detected={getattr(info, 'language', lang_arg)}, p={getattr(info, 'language_probability', 0):.2f})",
        flush=True,
    )
    return segments


def transcribe_audio(
    wav_path: Path,
    model_size: str = "large-v3",
    device: str = "auto",
    compute_type: str = "auto",
    language: str = "zh",
    beam_size: int = 5,
    initial_prompt: str = "",
    condition_on_prev: bool = False,
    start_offset_sec: float = 0.0,
) -> Tuple[List[Dict], str, str]:
    """Run faster-whisper ASR on wav_path and return timeline-aligned segments."""
    _configure_cuda_dll_paths()
    resolved_device, resolved_compute = resolve_device_and_compute(device, compute_type)
    try:
        segments = _run_whisper_pass(
            wav_path=wav_path,
            model_size=model_size,
            resolved_device=resolved_device,
            resolved_compute=resolved_compute,
            language=language,
            beam_size=beam_size,
            initial_prompt=initial_prompt,
            condition_on_prev=condition_on_prev,
            start_offset_sec=start_offset_sec,
        )
        return segments, resolved_device, resolved_compute
    except RuntimeError as err:
        err_lower = str(err).lower()
        if device == "auto" and resolved_device == "cuda" and any(
            k in err_lower for k in ("dll", "cublas", "cudnn", "cuda")
        ):
            print(f"[ASR][Warn] CUDA runtime error ({err}), falling back to CPU int8...", flush=True)
            resolved_device, resolved_compute = "cpu", "int8"
            segments = _run_whisper_pass(
                wav_path=wav_path,
                model_size=model_size,
                resolved_device=resolved_device,
                resolved_compute=resolved_compute,
                language=language,
                beam_size=beam_size,
                initial_prompt=initial_prompt,
                condition_on_prev=condition_on_prev,
                start_offset_sec=start_offset_sec,
            )
            return segments, resolved_device, resolved_compute
        raise


def _scan_video_gray_frames(
    video_path: Path,
    interval: float,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
) -> List[Tuple[float, np.ndarray, float]]:
    """Pass 1: decode grayscale 320x180 frames via FFmpeg pipe without OpenCV path issues."""
    start_offset = start_sec if (start_sec is not None and start_sec > 0) else 0.0
    cmd = ["ffmpeg", "-v", "error"]
    if start_offset > 0:
        cmd.extend(["-ss", f"{start_offset:.3f}"])
    cmd.extend(["-i", str(video_path)])
    if duration_sec is not None and duration_sec > 0:
        cmd.extend(["-t", f"{duration_sec:.3f}"])
    cmd.extend([
        "-vf", f"fps=1/{interval:.6f},scale={SCAN_W}:{SCAN_H},format=gray",
        "-f", "rawvideo",
        "-pix_fmt", "gray",
        "pipe:1",
    ])

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    frame_bytes = SCAN_W * SCAN_H
    samples: List[Tuple[float, np.ndarray, float]] = []
    idx = 0

    try:
        assert proc.stdout is not None
        while True:
            buf = proc.stdout.read(frame_bytes)
            if not buf or len(buf) < frame_bytes:
                break
            gray = np.frombuffer(buf, dtype=np.uint8).reshape((SCAN_H, SCAN_W)).copy()
            sharpness = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            t = start_offset + idx * interval
            samples.append((t, gray, sharpness))
            idx += 1
    finally:
        if proc.stdout:
            proc.stdout.close()
        stderr_out = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
        if proc.stderr:
            proc.stderr.close()
        ret = proc.wait()

    if ret != 0 and not samples:
        raise RuntimeError(f"ffmpeg frame scan failed: {stderr_out.strip()}")
    return samples


def _select_candidate_indices(samples: List[Tuple[float, np.ndarray, float]]) -> List[int]:
    """Identify first stable frame and sharpest of last-3 frames in each low-motion plateau."""
    n = len(samples)
    if n == 0:
        return []
    if n == 1:
        return [0]

    adj_diffs = [0.0]
    for i in range(1, n):
        mad = float(np.mean(np.abs(samples[i][1].astype(np.float32) - samples[i - 1][1].astype(np.float32)))) / 255.0
        adj_diffs.append(mad)

    candidates: List[int] = []
    i = 0
    while i < n:
        if adj_diffs[i] < 0.025:
            start = i
            while i + 1 < n and adj_diffs[i + 1] < 0.025:
                i += 1
            end = i
            candidates.append(start)
            tail = list(range(max(start, end - 2), end + 1))
            sharpest_tail = max(tail, key=lambda idx: samples[idx][2])
            if sharpest_tail != start:
                candidates.append(sharpest_tail)
            i += 1
        else:
            candidates.append(i)
            i += 1

    # Deduplicate preserving chronological order
    ordered = []
    seen = set()
    for idx in candidates:
        if idx not in seen:
            seen.add(idx)
            ordered.append(idx)
    return ordered


def _save_fullres_frame(video_path: Path, t_sec: float, out_jpg: Path) -> bool:
    """Pass 2: extract a single full-resolution JPG frame via FFmpeg."""
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{max(0.0, t_sec):.3f}",
        "-i", str(video_path),
        "-frames:v", "1",
        "-q:v", "2",
        str(out_jpg),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    return res.returncode == 0 and out_jpg.exists()


def _save_board_crop(src_jpg: Path, dst_jpg: Path, crop_box: Tuple[float, float, float, float]) -> None:
    """Save contrast-enhanced (CLAHE) cropped blackboard region using PIL + OpenCV buffers."""
    from PIL import Image

    x1, y1, x2, y2 = crop_box
    with Image.open(src_jpg) as img:
        w, h = img.size
        left = max(0, min(w - 1, int(round(x1 * w))))
        top = max(0, min(h - 1, int(round(y1 * h))))
        right = max(left + 1, min(w, int(round(x2 * w))))
        bottom = max(top + 1, min(h, int(round(y2 * h))))
        cropped = img.crop((left, top, right, bottom)).convert("RGB")
        arr = np.array(cropped)

    lab = cv2.cvtColor(arr, cv2.COLOR_RGB2LAB)
    l_chan, a_chan, b_chan = cv2.split(lab)
    clahe = cv2.createCLAHE(clipLimit=2.2, tileGridSize=(8, 8))
    enhanced_l = clahe.apply(l_chan)
    enhanced_rgb = cv2.cvtColor(cv2.merge((enhanced_l, a_chan, b_chan)), cv2.COLOR_LAB2RGB)
    Image.fromarray(enhanced_rgb).save(dst_jpg, quality=95)


def extract_keyframes(
    video_path: Path,
    out_dir: Path,
    duration_total: float,
    start_sec: Optional[float] = None,
    duration_sec: Optional[float] = None,
    interval: float = 2.0,
    frame_threshold: float = 0.06,
    dedup_ssim: float = 0.92,
    min_gap: float = 8.0,
    max_gap: float = 90.0,
    max_frames: int = 0,
    crop_board: Optional[Tuple[float, float, float, float]] = None,
) -> List[Dict]:
    """Two-pass smart keyframe extractor with plateau pre-transition & SSIM deduplication."""
    print("[Frames] Pass 1: scanning video stream...", flush=True)
    samples = _scan_video_gray_frames(video_path, interval=interval, start_sec=start_sec, duration_sec=duration_sec)
    if not samples:
        print("[Frames] No frames decoded.", flush=True)
        return []

    cand_indices = _select_candidate_indices(samples)
    selected: List[Dict] = []
    last_gray: Optional[np.ndarray] = None
    last_t: float = -1e9

    for idx in cand_indices:
        t, gray, sharpness = samples[idx]
        if last_gray is None:
            selected.append({
                "idx": idx,
                "timestamp": round(t, 2),
                "sharpness": round(sharpness, 2),
                "ssim_prev": 0.0,
                "mad_prev": 1.0,
                "novelty": 1.0,
                "reason": "initial",
            })
            last_gray = gray
            last_t = t
            continue

        dt = t - last_t
        mad = float(np.mean(np.abs(gray.astype(np.float32) - last_gray.astype(np.float32)))) / 255.0
        ssim = float(compare_ssim(gray, last_gray, data_range=255))

        reason = None
        if dt >= min_gap and (ssim < dedup_ssim or mad >= frame_threshold):
            reason = "transition"
        elif dt >= max_gap and ssim < 0.97:
            reason = "periodic"

        if reason is not None:
            novelty = max(1.0 - ssim, mad)
            selected.append({
                "idx": idx,
                "timestamp": round(t, 2),
                "sharpness": round(sharpness, 2),
                "ssim_prev": round(ssim, 4),
                "mad_prev": round(mad, 4),
                "novelty": round(novelty, 4),
                "reason": reason,
            })
            last_gray = gray
            last_t = t

    effective_dur = duration_sec if (duration_sec and duration_sec > 0) else duration_total
    cap = max_frames if max_frames > 0 else max(20, int((effective_dur / 3600.0) * 80))
    if len(selected) > cap and cap >= 2:
        first_item = selected[0]
        last_item = selected[-1]
        middle = sorted(selected[1:-1], key=lambda x: x["novelty"], reverse=True)[: cap - 2]
        selected = sorted([first_item] + middle + [last_item], key=lambda x: x["timestamp"])

    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)
    board_dir = out_dir / "frames_board"
    if crop_board is not None:
        board_dir.mkdir(parents=True, exist_ok=True)

    print(f"[Frames] Pass 2: saving {len(selected)} full-resolution keyframes...", flush=True)
    frames_meta: List[Dict] = []
    for item in selected:
        t = item["timestamp"]
        fname = f"frame_{format_fname_ts(t)}.jpg"
        out_jpg = frames_dir / fname
        # Deduplicate filename if <1s apart
        if out_jpg.exists():
            fname = f"frame_{format_fname_ts(t)}_{int(round((t % 1) * 100)):02d}.jpg"
            out_jpg = frames_dir / fname

        ok = _save_fullres_frame(video_path, t, out_jpg)
        if not ok:
            continue

        meta = {
            "file": f"frames/{fname}",
            "timestamp": t,
            "timecode": format_ts(t),
            "sharpness": item["sharpness"],
            "ssim_prev": item["ssim_prev"],
            "mad_prev": item["mad_prev"],
            "reason": item["reason"],
        }
        if crop_board is not None:
            board_jpg = board_dir / fname
            try:
                _save_board_crop(out_jpg, board_jpg, crop_board)
                meta["board_file"] = f"frames_board/{fname}"
            except Exception as exc:
                print(f"[Warn] Board crop failed for {fname}: {exc}", file=sys.stderr)
        frames_meta.append(meta)

    return frames_meta


def write_transcript_outputs(out_dir: Path, segments: List[Dict]) -> None:
    """Write segments.json, transcript.srt, and paragraph-grouped transcript.txt."""
    (out_dir / "segments.json").write_text(
        json.dumps(segments, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    srt_lines: List[str] = []
    for idx, seg in enumerate(segments, start=1):
        srt_lines.append(str(idx))
        srt_lines.append(f"{format_srt_ts(seg['start'])} --> {format_srt_ts(seg['end'])}")
        srt_lines.append(seg["text"])
        srt_lines.append("")
    (out_dir / "transcript.srt").write_text("\n".join(srt_lines), encoding="utf-8")

    # Group into readable paragraphs when pause > 2.5s or cumulative block >= 35s
    paragraphs: List[str] = []
    buf: List[str] = []
    para_start: Optional[float] = None
    prev_end: Optional[float] = None

    for seg in segments:
        if para_start is None:
            para_start = seg["start"]
            prev_end = seg["end"]
            buf = [seg["text"]]
            continue

        pause = seg["start"] - (prev_end if prev_end is not None else seg["start"])
        span = seg["end"] - para_start
        if pause > 2.5 or span >= 35.0:
            paragraphs.append(f"[{format_ts(para_start)}] {' '.join(buf)}")
            para_start = seg["start"]
            buf = [seg["text"]]
        else:
            buf.append(seg["text"])
        prev_end = seg["end"]

    if buf and para_start is not None:
        paragraphs.append(f"[{format_ts(para_start)}] {' '.join(buf)}")

    (out_dir / "transcript.txt").write_text("\n\n".join(paragraphs) + ("\n" if paragraphs else ""), encoding="utf-8")


def _speech_around(segments: List[Dict], t: float, window: float = 15.0) -> str:
    """Concatenate transcript text overlapping [t - window, t + window]."""
    lo, hi = t - window, t + window
    texts = [s["text"] for s in segments if s["end"] >= lo and s["start"] <= hi]
    return " ".join(texts).strip()


def _nearest_frame(frames_meta: List[Dict], t: float) -> Optional[Dict]:
    """Return the keyframe dictionary closest in timestamp to t."""
    if not frames_meta:
        return None
    return min(frames_meta, key=lambda f: abs(f["timestamp"] - t))


def write_frames_index(out_dir: Path, frames_meta: List[Dict], segments: List[Dict]) -> None:
    """Attach nearby speech to each frame and write frames_index.json & frames_index.md."""
    enriched: List[Dict] = []
    md_lines = [
        "# 关键帧索引 (Frames Index)",
        "",
        "| 时间戳 | 帧文件 | 触发原因 | 清晰度 | 相邻变化(SSIM) | 对应课堂讲授内容 (±15s) |",
        "| :--- | :--- | :--- | ---: | ---: | :--- |",
    ]
    for f in frames_meta:
        speech = _speech_around(segments, f["timestamp"], window=15.0)
        item = dict(f)
        item["nearby_speech"] = speech
        enriched.append(item)
        safe_speech = speech.replace("|", "\\|").replace("\n", " ")
        md_lines.append(
            f"| `{f['timecode']}` | `{f['file']}` | {f['reason']} | {f['sharpness']} | "
            f"{f['ssim_prev']} | {safe_speech or '(无语音)'} |"
        )

    (out_dir / "frames_index.json").write_text(
        json.dumps(enriched, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (out_dir / "frames_index.md").write_text("\n".join(md_lines) + "\n", encoding="utf-8")


def write_emphasis_report(out_dir: Path, segments: List[Dict], frames_meta: List[Dict]) -> None:
    """Generate emphasis_report.md highlighting exam signals, visual cues, low-conf spots, and 5-min density."""
    exam_hits: List[str] = []
    visual_hits: List[str] = []
    low_conf: List[Tuple[float, Dict]] = []

    for seg in segments:
        t = seg["start"]
        tc = format_ts(t)
        txt = seg["text"]
        nf = _nearest_frame(frames_meta, t)
        frame_ref = f" → `{nf['file']}` (`{nf['timecode']}`)" if nf else ""

        m_exam = EXAM_SIGNAL_REGEX.findall(txt)
        if m_exam:
            kws = ", ".join(dict.fromkeys(m_exam))
            exam_hits.append(f"- **[{tc}]** *(关键词: {kws})*: {txt}{frame_ref}")

        m_vis = VISUAL_CUE_REGEX.findall(txt)
        if m_vis:
            kws = ", ".join(dict.fromkeys(m_vis))
            visual_hits.append(f"- **[{tc}]** *(画面线索: {kws})*: {txt}{frame_ref}")

        if seg.get("avg_logprob", 0.0) < -0.75 and len(txt) >= 6:
            low_conf.append((seg["avg_logprob"], seg))

    low_conf.sort(key=lambda x: x[0])
    low_conf = low_conf[:25]

    # 5-minute timeline density
    buckets: Dict[int, List[str]] = collections.defaultdict(list)
    for seg in segments:
        b = int(seg["start"] // 300)
        buckets[b].append(seg["text"])

    lines: List[str] = [
        "# 课堂重点、板书线索与人工核对报告 (Emphasis & Review Report)",
        "",
        "## 1. 老师口头强调与潜在考点信号",
        "",
    ]
    lines.extend(exam_hits if exam_hits else ["- *(未匹配到显性考点关键词)*"])
    lines.extend(["", "## 2. 板书推导与画图线索 (已关联最近关键帧)", ""])
    lines.extend(visual_hits if visual_hits else ["- *(未匹配到显性板书/画图提示)*"])
    lines.extend(["", "## 3. 低置信度片段预警 (可能受口音/混响/外语术语影响，建议核对)", ""])

    if low_conf:
        for lp, seg in low_conf:
            tc = format_ts(seg["start"])
            nf = _nearest_frame(frames_meta, seg["start"])
            frame_ref = f" → `{nf['file']}`" if nf else ""
            lines.append(f"- **[{tc}]** *(avg_logprob={lp:.2f})*: {seg['text']}{frame_ref}")
    else:
        lines.append("- *(所有片段置信度均在正常阈值以上，无高风险口音错听预警)*")

    lines.extend(["", "## 4. 每 5 分钟课堂信息密度概览", "", "| 时间段 | 字数 | 内容片段预览 |", "| :--- | ---: | :--- |"])
    for b in sorted(buckets):
        joined = " ".join(buckets[b])
        preview = (joined[:80] + "...") if len(joined) > 80 else joined
        preview = preview.replace("|", "\\|").replace("\n", " ")
        span_label = f"{format_ts(b * 300)} - {format_ts((b + 1) * 300)}"
        lines.append(f"| `{span_label}` | {len(joined)} | {preview} |")

    (out_dir / "emphasis_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _parse_crop_box(spec: Optional[str]) -> Optional[Tuple[float, float, float, float]]:
    if not spec:
        return None
    parts = [float(x.strip()) for x in spec.split(",")]
    if len(parts) != 4:
        raise ValueError("--crop-board must be 'x1,y1,x2,y2' with normalized 0-1 coordinates")
    x1, y1, x2, y2 = parts
    if not (0.0 <= x1 < x2 <= 1.0 and 0.0 <= y1 < y2 <= 1.0):
        raise ValueError("--crop-board coordinates must satisfy 0 <= x1 < x2 <= 1 and 0 <= y1 < y2 <= 1")
    return (x1, y1, x2, y2)


def process_single_video(video_path: Path, out_dir: Path, args: argparse.Namespace) -> Dict:
    """Process one lecture video into transcripts, keyframes, emphasis report, and manifest."""
    t0 = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    duration_total = probe_duration(video_path)
    start_sec = parse_timestamp(args.start) if args.start else None
    duration_sec = parse_timestamp(args.duration) if args.duration else None
    start_offset = start_sec if (start_sec is not None and start_sec > 0) else 0.0

    crop_box = _parse_crop_box(args.crop_board)
    segments_path = out_dir / "segments.json"
    frames_index_path = out_dir / "frames_index.json"

    # --- Step A: ASR ---
    segments: List[Dict] = []
    used_device, used_compute = args.device, args.compute_type
    if not args.skip_asr:
        if segments_path.exists() and not args.force:
            print(f"[Resume] Reusing existing {segments_path}", flush=True)
            segments = json.loads(segments_path.read_text(encoding="utf-8"))
        else:
            prompt = build_initial_prompt(
                course=args.course,
                courseware=args.courseware,
                extra_prompt=args.prompt,
            )
            wav_path = out_dir / "_temp_audio_16k.wav"
            try:
                print(f"[Audio] Extracting 16kHz mono WAV from {video_path.name}...", flush=True)
                extract_audio_wav(video_path, wav_path, start_sec=start_sec, duration_sec=duration_sec)
                segments, used_device, used_compute = transcribe_audio(
                    wav_path=wav_path,
                    model_size=args.model,
                    device=args.device,
                    compute_type=args.compute_type,
                    language=args.language,
                    beam_size=args.beam_size,
                    initial_prompt=prompt,
                    condition_on_prev=args.condition_on_prev,
                    start_offset_sec=start_offset,
                )
                write_transcript_outputs(out_dir, segments)
            finally:
                if not args.keep_audio and wav_path.exists():
                    try:
                        wav_path.unlink()
                    except OSError:
                        pass
    elif segments_path.exists():
        segments = json.loads(segments_path.read_text(encoding="utf-8"))

    # --- Step B: Keyframes ---
    frames_meta: List[Dict] = []
    if not args.skip_frames:
        if frames_index_path.exists() and not args.force:
            print(f"[Resume] Reusing existing {frames_index_path}", flush=True)
            frames_meta = json.loads(frames_index_path.read_text(encoding="utf-8"))
        else:
            frames_meta = extract_keyframes(
                video_path=video_path,
                out_dir=out_dir,
                duration_total=duration_total,
                start_sec=start_sec,
                duration_sec=duration_sec,
                interval=args.frame_interval,
                frame_threshold=args.frame_threshold,
                dedup_ssim=args.dedup_ssim,
                min_gap=args.min_gap,
                max_gap=args.max_gap,
                max_frames=args.max_frames,
                crop_board=crop_box,
            )
            write_frames_index(out_dir, frames_meta, segments)
    elif frames_index_path.exists():
        frames_meta = json.loads(frames_index_path.read_text(encoding="utf-8"))

    # Ensure frames_index & emphasis_report stay synced if either side ran
    if frames_meta and not frames_index_path.exists():
        write_frames_index(out_dir, frames_meta, segments)
    if segments:
        write_emphasis_report(out_dir, segments, frames_meta)

    elapsed = round(time.time() - t0, 2)
    manifest = {
        "source_video": str(video_path.resolve()),
        "output_dir": str(out_dir.resolve()),
        "duration_total_sec": round(duration_total, 2),
        "clip_start_sec": start_offset,
        "clip_duration_sec": duration_sec,
        "model": args.model,
        "device": used_device,
        "compute_type": used_compute,
        "elapsed_sec": elapsed,
        "segment_count": len(segments),
        "frame_count": len(frames_meta),
        "artifacts": {
            "transcript_txt": str((out_dir / "transcript.txt").resolve()),
            "transcript_srt": str((out_dir / "transcript.srt").resolve()),
            "segments_json": str(segments_path.resolve()),
            "frames_index_md": str((out_dir / "frames_index.md").resolve()),
            "frames_index_json": str(frames_index_path.resolve()),
            "emphasis_report_md": str((out_dir / "emphasis_report.md").resolve()),
        },
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(
        f"[Done] {video_path.name} -> {out_dir} "
        f"({len(segments)} segments, {len(frames_meta)} keyframes in {elapsed}s)",
        flush=True,
    )
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Local Lecture Video Preprocessor (ASR + Smart Keyframes + Emphasis Report)"
    )
    parser.add_argument("input", help="Path to a lecture video file or directory of videos")
    parser.add_argument("--output", "-o", help="Output directory (defaults to <parent>/_lecture_extracted/<stem>)")
    parser.add_argument("--course", default="econ", choices=sorted(COURSE_PROMPTS.keys()), help="Domain hotword preset")
    parser.add_argument("--courseware", help="Optional slide/note file or directory for dynamic hotwords")
    parser.add_argument("--prompt", default="", help="Additional custom terms for Whisper initial_prompt")
    parser.add_argument("--start", help="Optional clip start timestamp (seconds, MM:SS, or HH:MM:SS)")
    parser.add_argument("--duration", help="Optional clip duration (seconds, MM:SS, or HH:MM:SS)")
    parser.add_argument("--model", default="large-v3", help="faster-whisper model name or path")
    parser.add_argument("--device", default="auto", choices=["auto", "cuda", "cpu"])
    parser.add_argument("--compute-type", default="auto", help="auto, float16, int8_float16, int8, float32")
    parser.add_argument("--language", default="zh", help="Language code or 'auto'")
    parser.add_argument("--beam-size", type=int, default=5)
    parser.add_argument("--condition-on-prev", action="store_true", help="Enable condition_on_previous_text")
    parser.add_argument("--frame-interval", type=float, default=2.0, help="Pass-1 sampling interval in seconds")
    parser.add_argument("--frame-threshold", type=float, default=0.06, help="MAD threshold to trigger new keyframe")
    parser.add_argument("--dedup-ssim", type=float, default=0.92, help="SSIM below this triggers new keyframe")
    parser.add_argument("--min-gap", type=float, default=8.0, help="Minimum seconds between transition keyframes")
    parser.add_argument("--max-gap", type=float, default=90.0, help="Max seconds before periodic snapshot if changed")
    parser.add_argument("--max-frames", type=int, default=0, help="Max keyframes cap (0 = auto by duration)")
    parser.add_argument("--crop-board", help="Optional normalized crop 'x1,y1,x2,y2' for CLAHE board enhancement")
    parser.add_argument("--skip-asr", action="store_true", help="Skip speech recognition")
    parser.add_argument("--skip-frames", action="store_true", help="Skip keyframe extraction")
    parser.add_argument("--keep-audio", action="store_true", help="Keep temporary 16kHz WAV file")
    parser.add_argument("--force", action="store_true", help="Overwrite existing segments.json / frames_index.json")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    in_path = Path(args.input)
    if not in_path.exists():
        print(f"[Error] Input path not found: {in_path}", file=sys.stderr)
        sys.exit(1)

    if in_path.is_file():
        out_dir = Path(args.output) if args.output else (in_path.parent / "_lecture_extracted" / in_path.stem)
        process_single_video(in_path, out_dir, args)
    elif in_path.is_dir():
        videos = [
            f for f in sorted(in_path.rglob("*"))
            if f.is_file() and f.suffix.lower() in VIDEO_EXTENSIONS and "_lecture_extracted" not in f.parts
        ]
        if not videos:
            print(f"[Error] No video files found under {in_path}", file=sys.stderr)
            sys.exit(1)
        base_out = Path(args.output) if args.output else (in_path / "_lecture_extracted")
        print(f"[Batch] Found {len(videos)} video(s) under {in_path}", flush=True)
        for idx, vid in enumerate(videos, start=1):
            print(f"\n=== [{idx}/{len(videos)}] {vid.name} ===", flush=True)
            rel_stem = vid.relative_to(in_path).with_suffix("")
            out_dir = base_out / rel_stem
            process_single_video(vid, out_dir, args)
    else:
        print(f"[Error] Unsupported input: {in_path}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
