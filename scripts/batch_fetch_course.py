# -*- coding: utf-8 -*-
"""
batch_fetch_course.py - Unattended, Resumable PKU Course Replay Batch Downloader & Extractor.

Features:
  1. Single-instance PID lock (_batch.lock) with Windows OpenProcess/GetExitCodeProcess alive check.
  2. Windows sleep prevention (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) while running.
  3. Dual stdout + UTF-8 log mirroring (_batch_fetch.log) and atomic JSON status (_batch_status.json).
  4. Two-phase execution:
     - Phase 1: Download all missing/invalid .mp4 replays while portal session is fresh,
                with automatic force-relogin + signed URL refresh on transient failures.
     - Phase 2: Run extract_lecture.process_single_video sequentially in-process so GPU
                faster-whisper large-v3 stays cached across all lectures.
"""

import argparse
import ctypes
import json
import os
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, TextIO

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import extract_lecture  # noqa: E402
import pku_replay_workflow as prw  # noqa: E402

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
STILL_ACTIVE = 259


def _now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _is_pid_alive(pid: int) -> bool:
    """Check whether a Windows process ID is still running."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False

    kernel32 = ctypes.windll.kernel32
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
    if not handle:
        return False
    try:
        exit_code = ctypes.c_ulong(0)
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        return bool(ok and exit_code.value == STILL_ACTIVE)
    finally:
        kernel32.CloseHandle(handle)


def _set_sleep_prevention(enable: bool) -> None:
    if sys.platform != "win32":
        return
    try:
        flags = (ES_CONTINUOUS | ES_SYSTEM_REQUIRED) if enable else ES_CONTINUOUS
        ctypes.windll.kernel32.SetThreadExecutionState(flags)
    except Exception:
        pass


class _TeeStream:
    """Mirror stdout/stderr to a UTF-8 log file with immediate flush."""

    def __init__(self, primary: TextIO, log_fp: TextIO):
        self.primary = primary
        self.log_fp = log_fp
        self.encoding = getattr(primary, "encoding", "utf-8")

    def write(self, data: str) -> int:
        if not data:
            return 0
        try:
            self.primary.write(data)
        except Exception:
            pass
        try:
            self.log_fp.write(data)
            self.log_fp.flush()
        except Exception:
            pass
        return len(data)

    def flush(self) -> None:
        try:
            self.primary.flush()
        except Exception:
            pass
        try:
            self.log_fp.flush()
        except Exception:
            pass

    def isatty(self) -> bool:
        return False


def _atomic_write_json(path: Path, payload: Dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _target_video_path(course_dir: Path, entry: Dict) -> Path:
    raw_name = entry.get("filename") or f"{entry.get('title', 'Replay')} - {entry.get('sub_title', 'video')}.mp4"
    safe_name = prw.sanitize_filename(raw_name)
    if not safe_name.lower().endswith(".mp4"):
        safe_name += ".mp4"
    return course_dir / safe_name


def _is_extraction_complete(out_dir: Path) -> bool:
    required = ("manifest.json", "segments.json", "frames_index.json", "emphasis_report.md")
    return all((out_dir / name).is_file() for name in required)


def _find_matching_replay(replays: List[Dict], orig_entry: Dict) -> Optional[Dict]:
    orig_id = str(orig_entry.get("replay_id") or "")
    orig_fn = orig_entry.get("filename") or ""
    orig_sub = orig_entry.get("sub_title") or ""
    for item in replays:
        if orig_id and str(item.get("replay_id") or "") == orig_id:
            return item
    for item in replays:
        if orig_fn and item.get("filename") == orig_fn:
            return item
    for item in replays:
        if orig_sub and item.get("sub_title") == orig_sub:
            return item
    return None


def _acquire_lock(lock_path: Path) -> None:
    if lock_path.exists():
        try:
            info = json.loads(lock_path.read_text(encoding="utf-8"))
            old_pid = int(info.get("pid", 0))
            if old_pid != os.getpid() and _is_pid_alive(old_pid):
                raise SystemExit(
                    f"[Lock] 已有批量任务正在运行 (PID={old_pid}, started_at={info.get('started_at')})，已退出避免重复执行。"
                )
        except SystemExit:
            raise
        except Exception:
            pass
    _atomic_write_json(
        lock_path,
        {"pid": os.getpid(), "started_at": _now_iso()},
    )


def _release_lock(lock_path: Path) -> None:
    try:
        if lock_path.exists():
            info = json.loads(lock_path.read_text(encoding="utf-8"))
            if int(info.get("pid", 0)) == os.getpid():
                lock_path.unlink(missing_ok=True)
    except Exception:
        pass


def _update_summary_counts(status: Dict) -> None:
    eps = status.get("episodes", [])
    status["total_episodes"] = len(eps)
    status["downloaded_count"] = sum(
        1 for ep in eps if ep.get("download_status") in ("downloaded", "skipped_existing")
    )
    status["extracted_count"] = sum(
        1 for ep in eps if ep.get("extract_status") in ("done", "skipped_existing")
    )
    status["failed_downloads"] = [
        ep["index"] for ep in eps if ep.get("download_status") == "failed"
    ]
    status["failed_extractions"] = [
        ep["index"] for ep in eps if ep.get("extract_status") == "failed"
    ]
    status["updated_at"] = _now_iso()


def _save_status(status_path: Path, status: Dict) -> None:
    _update_summary_counts(status)
    _atomic_write_json(status_path, status)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Unattended batch downloader and extractor for all replays of a PKU course."
    )
    parser.add_argument("--course", default="微观经济学", help="Target course name substring or ID")
    parser.add_argument("--download-dir", default=str(prw.DEFAULT_DOWNLOAD_DIR), help="Root replay directory")
    parser.add_argument("--download-only", action="store_true", help="Only download missing .mp4 files")
    parser.add_argument("--extract-only", action="store_true", help="Only extract already-downloaded .mp4 files")
    parser.add_argument("--dry-run", action="store_true", help="Inspect course list and local progress without downloading/extracting")
    parser.add_argument("--force-extract", action="store_true", help="Re-run extraction even if outputs already exist")
    parser.add_argument("--compute-type", default="auto", help="faster-whisper compute_type (auto, float16, int8_float16, int8)")
    parser.add_argument("--retries", type=int, default=3, help="Download retries per episode (default: 3)")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.download_only and args.extract_only:
        print("[Error] --download-only 与 --extract-only 不能同时指定。", file=sys.stderr)
        return 2

    download_root = Path(args.download_dir)
    course_dir = download_root / prw.sanitize_filename(args.course)
    course_dir.mkdir(parents=True, exist_ok=True)

    lock_path = course_dir / "_batch.lock"
    status_path = course_dir / "_batch_status.json"
    log_path = course_dir / "_batch_fetch.log"

    if not args.dry_run:
        _acquire_lock(lock_path)

    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    log_fp = open(log_path, "a", encoding="utf-8", errors="replace")
    sys.stdout = _TeeStream(orig_stdout, log_fp)
    sys.stderr = _TeeStream(orig_stderr, log_fp)

    mode = "dry_run" if args.dry_run else (
        "download_only" if args.download_only else (
            "extract_only" if args.extract_only else "full_batch"
        )
    )
    status: Dict = {
        "course": args.course,
        "course_dir": str(course_dir),
        "pid": os.getpid(),
        "mode": mode,
        "phase": "init",
        "started_at": _now_iso(),
        "updated_at": _now_iso(),
        "total_episodes": 0,
        "downloaded_count": 0,
        "extracted_count": 0,
        "failed_downloads": [],
        "failed_extractions": [],
        "current_item": None,
        "episodes": [],
    }

    if not args.dry_run:
        _set_sleep_prevention(True)

    try:
        print(f"\n==================== [{_now_iso()}] 批量任务启动 (PID={os.getpid()}, mode={mode}) ====================", flush=True)
        print(f"[Config] course={args.course} | dir={course_dir} | retries={args.retries} | compute_type={args.compute_type}", flush=True)

        episodes_work: List[Dict] = []

        if args.extract_only:
            local_mp4s = sorted(
                p for p in course_dir.glob("*.mp4")
                if p.is_file() and not p.name.endswith(".tmp.mp4") and prw._is_valid_video_file(p)
            )
            for idx, mp4_path in enumerate(local_mp4s, start=1):
                episodes_work.append({
                    "index": idx,
                    "entry": None,
                    "video_path": mp4_path,
                    "record": {
                        "index": idx,
                        "sub_title": mp4_path.stem,
                        "filename": mp4_path.name,
                        "download_status": "skipped_existing",
                        "extract_status": "pending",
                        "video_mb": round(mp4_path.stat().st_size / (1024 * 1024), 2),
                        "segments": None,
                        "frames": None,
                        "elapsed_sec": None,
                        "error": None,
                    },
                })
        else:
            session, courses = prw.get_authenticated_session(headless=True, force_login=False)
            course = prw._match_course(courses, args.course)
            actual_course_dir = download_root / prw.sanitize_filename(course["name"])
            if actual_course_dir != course_dir:
                course_dir = actual_course_dir
                course_dir.mkdir(parents=True, exist_ok=True)
                status["course"] = course["name"]
                status["course_dir"] = str(course_dir)
            replays = prw.fetch_course_replays(session, course)
            print(f"[Catalog] 《{course['name']}》共检测到 {len(replays)} 节回放。", flush=True)

            for idx, entry in enumerate(replays, start=1):
                target = _target_video_path(course_dir, entry)
                episodes_work.append({
                    "index": idx,
                    "entry": entry,
                    "video_path": target,
                    "record": {
                        "index": idx,
                        "sub_title": entry.get("sub_title") or target.stem,
                        "filename": target.name,
                        "download_status": "pending",
                        "extract_status": "pending",
                        "video_mb": None,
                        "segments": None,
                        "frames": None,
                        "elapsed_sec": None,
                        "error": None,
                    },
                })

        status["episodes"] = [w["record"] for w in episodes_work]
        _save_status(status_path, status)

        # --- Phase 1: Download all missing replays while session is fresh ---
        if not args.extract_only:
            status["phase"] = "downloading"
            _save_status(status_path, status)
            for w in episodes_work:
                rec = w["record"]
                target = w["video_path"]
                entry = w["entry"]
                status["current_item"] = f"下载 [{rec['index']}/{len(episodes_work)}] {rec['sub_title']}"
                _save_status(status_path, status)

                if prw._is_valid_video_file(target):
                    rec["download_status"] = "skipped_existing"
                    rec["video_mb"] = round(target.stat().st_size / (1024 * 1024), 2)
                    print(f"[Phase1][{rec['index']:02d}/{len(episodes_work):02d}] 已存在有效视频，跳过: {target.name} ({rec['video_mb']} MB)", flush=True)
                    _save_status(status_path, status)
                    continue

                if args.dry_run:
                    rec["download_status"] = "pending_download"
                    print(f"[Phase1][{rec['index']:02d}/{len(episodes_work):02d}] [DryRun] 待下载: {target.name}", flush=True)
                    _save_status(status_path, status)
                    continue

                last_err: Optional[str] = None
                cur_entry = entry
                for attempt in range(1, max(1, args.retries) + 1):
                    try:
                        if attempt >= 2:
                            print(f"[Phase1][{rec['index']:02d}] 第 {attempt} 次重试，5 秒后强制刷新登录与签名链接...", flush=True)
                            time.sleep(5.0)
                            session, courses = prw.get_authenticated_session(headless=True, force_login=True)
                            course = prw._match_course(courses, args.course)
                            fresh_replays = prw.fetch_course_replays(session, course)
                            matched = _find_matching_replay(fresh_replays, entry)
                            if matched:
                                cur_entry = matched
                            else:
                                print(f"[Phase1][Warn] 刷新后未精确匹配到 {rec['sub_title']}，继续使用原条目重试。", flush=True)

                        out_video = prw.download_replay_video(session, cur_entry, course_dir, redownload=False)
                        w["video_path"] = out_video
                        rec["download_status"] = "downloaded"
                        rec["video_mb"] = round(out_video.stat().st_size / (1024 * 1024), 2)
                        rec["error"] = None
                        last_err = None
                        break
                    except Exception as exc:
                        last_err = f"{type(exc).__name__}: {exc}"
                        print(f"[Phase1][Error][{rec['index']:02d}] 第 {attempt}/{args.retries} 次失败: {last_err}", flush=True)

                if last_err is not None:
                    rec["download_status"] = "failed"
                    rec["error"] = last_err
                _save_status(status_path, status)

        # --- Phase 2: Sequential in-process GPU extraction ---
        if not args.download_only:
            status["phase"] = "extracting"
            _save_status(status_path, status)
            preset, cw_dir = prw.resolve_course_preset(status["course"])
            extract_args = argparse.Namespace(
                course=preset,
                courseware=str(cw_dir) if cw_dir else None,
                prompt="",
                start=None,
                duration=None,
                model="large-v3",
                device="auto",
                compute_type=args.compute_type,
                language="zh",
                beam_size=5,
                condition_on_prev=False,
                frame_interval=2.0,
                frame_threshold=0.06,
                dedup_ssim=0.92,
                min_gap=8.0,
                max_gap=90.0,
                max_frames=0,
                crop_board=None,
                skip_asr=False,
                skip_frames=False,
                keep_audio=False,
                force=args.force_extract,
            )

            for w in episodes_work:
                rec = w["record"]
                video_path = w["video_path"]
                out_dir = course_dir / "_lecture_extracted" / video_path.stem
                status["current_item"] = f"提取 [{rec['index']}/{len(episodes_work)}] {rec['sub_title']}"
                _save_status(status_path, status)

                if not prw._is_valid_video_file(video_path):
                    if args.dry_run and rec["download_status"] == "pending_download":
                        rec["extract_status"] = "pending_extract"
                    else:
                        rec["extract_status"] = "skipped_missing_video"
                    _save_status(status_path, status)
                    continue

                if _is_extraction_complete(out_dir) and not args.force_extract:
                    try:
                        m = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
                        rec["segments"] = m.get("segment_count")
                        rec["frames"] = m.get("frame_count")
                        rec["elapsed_sec"] = m.get("elapsed_sec")
                    except Exception:
                        pass
                    rec["extract_status"] = "skipped_existing"
                    print(f"[Phase2][{rec['index']:02d}/{len(episodes_work):02d}] 已完成提取，跳过: {video_path.name}", flush=True)
                    _save_status(status_path, status)
                    continue

                if args.dry_run:
                    rec["extract_status"] = "pending_extract"
                    print(f"[Phase2][{rec['index']:02d}/{len(episodes_work):02d}] [DryRun] 待提取: {video_path.name}", flush=True)
                    _save_status(status_path, status)
                    continue

                try:
                    print(f"[Phase2][{rec['index']:02d}/{len(episodes_work):02d}] 开始转写+抽帧: {video_path.name} (preset={preset})", flush=True)
                    manifest = extract_lecture.process_single_video(video_path, out_dir, extract_args)
                    rec["extract_status"] = "done"
                    rec["segments"] = manifest.get("segment_count")
                    rec["frames"] = manifest.get("frame_count")
                    rec["elapsed_sec"] = manifest.get("elapsed_sec")
                    rec["error"] = None
                except Exception as exc:
                    err_msg = f"{type(exc).__name__}: {exc}"
                    rec["extract_status"] = "failed"
                    rec["error"] = err_msg
                    print(f"[Phase2][Error][{rec['index']:02d}] 提取失败: {err_msg}", flush=True)
                    traceback.print_exc()
                _save_status(status_path, status)

        status["current_item"] = None
        if args.dry_run:
            status["phase"] = "dry_run"
        elif status["failed_downloads"] or status["failed_extractions"]:
            status["phase"] = "completed_with_errors"
        else:
            status["phase"] = "completed"
        _save_status(status_path, status)

        print(
            f"[Summary] phase={status['phase']} | total={status['total_episodes']} | "
            f"downloaded={status['downloaded_count']} | extracted={status['extracted_count']} | "
            f"failed_dl={status['failed_downloads']} | failed_ext={status['failed_extractions']}",
            flush=True,
        )
        return 0 if not (status["failed_downloads"] or status["failed_extractions"]) else 1

    finally:
        if not args.dry_run:
            _set_sleep_prevention(False)
            _release_lock(lock_path)
        try:
            sys.stdout = orig_stdout
            sys.stderr = orig_stderr
            log_fp.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
