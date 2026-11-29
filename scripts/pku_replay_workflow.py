# -*- coding: utf-8 -*-
"""
pku_replay_workflow.py - Fully Automated PKU Replay Download + Extraction Workflow.

Combines:
  1. Windows DPAPI encrypted vault & session cookie cache (pku_vault.py).
  2. PKU-Get (vendor/PKU-Get or PKU_GET_DIR) authentication, course discovery, and replay URL resolution.
  3. Edge persistent profile with 120s OTP grace window.
  4. Chained local ASR + smart keyframe extraction via extract_lecture.py.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import parse_qs, unquote, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

# Ensure UTF-8 output on Windows consoles
if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPTS_DIR = Path(__file__).resolve().parent
SKILL_ROOT = SCRIPTS_DIR.parent
_pku_env = os.environ.get("PKU_GET_DIR", "").strip()
if _pku_env:
    PKU_GET_DIR = Path(_pku_env)
elif (SKILL_ROOT / "vendor" / "PKU-Get").exists():
    PKU_GET_DIR = SKILL_ROOT / "vendor" / "PKU-Get"
else:
    PKU_GET_DIR = SKILL_ROOT.parent / "PKU-Get"
DEFAULT_DOWNLOAD_DIR = Path(os.environ.get("LECTURE_DOWNLOAD_DIR", str(SKILL_ROOT / "replays")))
EDGE_PROFILE_DIR = DEFAULT_DOWNLOAD_DIR / "_edge_profile"
COURSEWARE_ROOT = Path(os.environ.get("LECTURE_COURSEWARE_DIR", str(SKILL_ROOT / "courseware")))

# Bypass local proxy (e.g. Clash Verge 127.0.0.1:7897) for PKU campus domains
_existing_np = [x.strip() for x in os.environ.get("NO_PROXY", "").split(",") if x.strip()]
for _dom in (".pku.edu.cn", "pku.edu.cn", "localhost", "127.0.0.1"):
    if _dom not in _existing_np:
        _existing_np.append(_dom)
os.environ["NO_PROXY"] = ",".join(_existing_np)
os.environ["no_proxy"] = os.environ["NO_PROXY"]

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
if PKU_GET_DIR.exists() and str(PKU_GET_DIR) not in sys.path:
    sys.path.insert(0, str(PKU_GET_DIR))

from pku_vault import (  # noqa: E402
    load_credentials,
    load_session_cookies,
    run_gui_setup,
    save_session_cookies,
)
try:
    from pku_downloader.auth import LoginError, PKUAuth  # noqa: E402
except ModuleNotFoundError as exc:
    raise SystemExit(
        f"Missing upstream dependency 'pku_downloader' ({exc}). "
        "Clone https://github.com/robin0505/PKU-Get.git into ./vendor/PKU-Get or set PKU_GET_DIR."
    ) from exc
from pku_downloader.replay import (  # noqa: E402
    _decode_jwt_payload,
    _extract_best_vod_url,
    capture_replays_via_selenium,
    capture_replays_via_streammedia_session,
    extract_jwt_from_play_url,
    resolve_replay_url_via_api,
    resolve_streammedia_download_url,
)

BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)

COURSE_PRESET_MAP: List[Tuple[Tuple[str, ...], str, Path]] = [
    (("微观", "micro"), "micro", COURSEWARE_ROOT / "微观经济学"),
    (("宏观", "macro"), "macro", COURSEWARE_ROOT / "宏观经济学"),
    (("货币", "money", "banking"), "money", COURSEWARE_ROOT / "货币银行学"),
    (("概率", "统计", "prob"), "prob", COURSEWARE_ROOT / "概率统计"),
    (("线性代数", "线代", "代数", "linalg"), "linalg", COURSEWARE_ROOT / "线性代数"),
]


def resolve_course_preset(course_name: str) -> Tuple[str, Optional[Path]]:
    """Map Chinese course name to extract_lecture.py preset and courseware dir."""
    lower = course_name.lower()
    for keywords, preset, cw_dir in COURSE_PRESET_MAP:
        if any(k in lower for k in keywords):
            return preset, (cw_dir if cw_dir.exists() else None)
    return "econ", None


def sanitize_filename(name: str) -> str:
    """Sanitize filename/folder characters illegal on Windows."""
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.rstrip(". ") or "unnamed"


def _build_session_from_cookies(cookies: List[Dict], user_agent: str = BROWSER_UA) -> requests.Session:
    """Create requests.Session populated with saved cookie dicts."""
    session = requests.Session()
    session.headers.update({"User-Agent": user_agent, "Accept-Language": "zh-CN,zh;q=0.9"})
    for c in cookies:
        if "name" in c and "value" in c:
            session.cookies.set(
                name=c["name"],
                value=c["value"],
                domain=c.get("domain"),
                path=c.get("path", "/"),
                secure=bool(c.get("secure", False)),
                expires=c.get("expiry"),
            )
    return session


def _create_edge_driver(headless: bool = False):
    """Launch Microsoft Edge with persistent profile and anti-automation flags."""
    from selenium import webdriver
    from selenium.webdriver.edge.options import Options

    EDGE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    opts = Options()
    opts.add_argument(f"--user-data-dir={EDGE_PROFILE_DIR}")
    opts.add_argument("--no-proxy-server")
    opts.add_argument("--proxy-server=direct://")
    opts.add_argument("--proxy-bypass-list=*")
    opts.set_capability("proxy", {"proxyType": "direct"})
    opts.add_argument("--disable-blink-features=AutomationControlled")
    opts.add_argument("--no-first-run")
    opts.add_argument("--no-default-browser-check")
    opts.add_experimental_option("excludeSwitches", ["enable-automation"])
    opts.add_experimental_option("useAutomationExtension", False)
    if headless:
        opts.add_argument("--headless=new")
        opts.add_argument("--window-size=1440,900")
    driver = webdriver.Edge(options=opts)
    try:
        driver.execute_cdp_cmd(
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined})"},
        )
    except Exception:
        pass
    return driver


def _collect_driver_cookies(driver) -> List[Dict]:
    """Collect cookies from course.pku.edu.cn and iaaa.pku.edu.cn (TGC)."""
    collected: List[Dict] = []
    seen = set()

    def _grab():
        for c in driver.get_cookies():
            key = (c.get("name"), c.get("domain"), c.get("path"))
            if "name" in c and "value" in c and key not in seen:
                seen.add(key)
                collected.append({
                    "name": c["name"],
                    "value": c["value"],
                    "domain": c.get("domain"),
                    "path": c.get("path", "/"),
                    "secure": bool(c.get("secure", False)),
                    "expiry": c.get("expiry"),
                })

    _grab()
    try:
        driver.get("https://iaaa.pku.edu.cn")
        time.sleep(0.5)
        _grab()
    except Exception:
        pass
    return collected


def _extract_courses_from_driver_html(driver) -> List[Dict]:
    """Fallback BeautifulSoup course extraction directly from current portal DOM."""
    soup = BeautifulSoup(driver.page_source, "html.parser")
    courses: List[Dict] = []
    seen = set()
    for a in soup.select("ul.portletList-img.courseListing li a"):
        href = a.get("href", "")
        raw = a.get_text(strip=True)
        m_id = re.search(r"id=PkId\{key=([^,}]+)", href)
        if not m_id:
            continue
        cid = m_id.group(1)
        colon_pos = max(raw.rfind(":"), raw.rfind("："))
        start = colon_pos + 1 if colon_pos != -1 else 0
        paren_pos = raw.find("(", start)
        end = paren_pos if paren_pos != -1 else len(raw)
        name = raw[start:end].strip() or cid
        if cid not in seen:
            seen.add(cid)
            courses.append({"name": name, "id": cid, "url": urljoin(driver.current_url, href)})
    return courses


def _detect_otp_prompt(driver) -> bool:
    """Detect whether IAAA is currently prompting for OTP / 2FA verification."""
    from selenium.webdriver.common.by import By

    for elem_id in ("sms_code", "otp_code", "msg_code"):
        try:
            el = driver.find_element(By.ID, elem_id)
            if el.is_displayed():
                return True
        except Exception:
            pass
    try:
        body_text = driver.find_element(By.TAG_NAME, "body").text or ""
        if any(k in body_text for k in ("动态口令", "手机令牌", "短信验证码", "验证码", "OTP")):
            # Avoid false positive on generic "captcha" placeholder if hidden
            if "请输入" in body_text or "获取验证码" in body_text or "动态口令" in body_text:
                return True
    except Exception:
        pass
    return False


def _perform_browser_login(
    username: str,
    password: str,
    headless: bool = False,
) -> Tuple[requests.Session, List[Dict]]:
    """Log into PKU Blackboard via Edge with persistent profile and 120s OTP window."""
    from selenium.webdriver.common.by import By
    from selenium.webdriver.support import expected_conditions as EC
    from selenium.webdriver.support.ui import WebDriverWait

    driver = _create_edge_driver(headless=headless)
    try:
        print(f"[Auth] 正在启动 Edge 登录教学网（{'无头' if headless else '可视'}模式）...", flush=True)
        driver.get(PKUAuth.LOGIN_URL)
        WebDriverWait(driver, 20).until(EC.presence_of_element_located((By.TAG_NAME, "body")))
        time.sleep(1.0)

        already_home = (
            PKUAuth.HOME_URL_MARKER in (driver.current_url or "")
            or bool(driver.find_elements(By.CSS_SELECTOR, "ul.portletList-img.courseListing"))
        )

        if not already_home:
            if PKUAuth.IAAA_DOMAIN not in (driver.current_url or ""):
                try:
                    campus_link = WebDriverWait(driver, 15).until(
                        EC.element_to_be_clickable((By.LINK_TEXT, "校园卡用户"))
                    )
                except Exception:
                    campus_link = WebDriverWait(driver, 10).until(
                        EC.element_to_be_clickable((By.PARTIAL_LINK_TEXT, "校园卡"))
                    )
                try:
                    campus_link.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", campus_link)

                WebDriverWait(driver, 20).until(lambda d: PKUAuth.IAAA_DOMAIN in (d.current_url or ""))

            # Wait briefly in case persistent profile SSO redirects straight through
            if PKUAuth.IAAA_DOMAIN in (driver.current_url or ""):
                user_field = WebDriverWait(driver, 20).until(
                    EC.visibility_of_element_located((By.ID, "user_name"))
                )
                pass_field = WebDriverWait(driver, 10).until(
                    EC.visibility_of_element_located((By.ID, "password"))
                )
                login_btn = WebDriverWait(driver, 10).until(
                    EC.element_to_be_clickable((By.ID, "logon_button"))
                )
                user_field.clear()
                user_field.send_keys(username)
                time.sleep(0.2)
                pass_field.clear()
                pass_field.send_keys(password)
                time.sleep(0.3)
                try:
                    login_btn.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", login_btn)

            # OTP-safe wait loop up to 120s
            deadline = time.time() + 120.0
            otp_announced = False
            while time.time() < deadline:
                cur_url = driver.current_url or ""
                if PKUAuth.HOME_URL_MARKER in cur_url or (
                    "course.pku.edu.cn" in cur_url
                    and bool(driver.find_elements(By.CSS_SELECTOR, "ul.portletList-img.courseListing"))
                ):
                    break

                # Check explicit wrong password / fatal error
                try:
                    msg_elem = driver.find_element(By.ID, "msg")
                    if msg_elem and msg_elem.is_displayed():
                        clean_err = re.sub(r"<[^>]+>", "", msg_elem.get_attribute("innerHTML") or "").strip()
                        if clean_err and "正在登录" not in clean_err and "Logging" not in clean_err:
                            if any(k in clean_err for k in ("用户名或密码", "密码错误", "账号未激活")):
                                raise LoginError(clean_err)
                except LoginError:
                    raise
                except Exception:
                    pass

                if not otp_announced and PKUAuth.IAAA_DOMAIN in cur_url and _detect_otp_prompt(driver):
                    if headless:
                        print("[Auth] 无头模式检测到二次验证，自动切换为可视 Edge 窗口供你输入验证码...", flush=True)
                        driver.quit()
                        driver = None
                        return _perform_browser_login(username, password, headless=False)
                    print(
                        "[Auth] 检测到 IAAA 二次验证，请在弹出的 Edge 窗口中完成验证码输入（最多等待 120 秒）...",
                        flush=True,
                    )
                    otp_announced = True

                time.sleep(0.5)
            else:
                raise TimeoutError("登录教学网超时（120 秒内未跳转至课程主页）。")

        # Grab courses from DOM first as backup, then collect cookies + session
        dom_courses = _extract_courses_from_driver_html(driver)
        try:
            ua = driver.execute_script("return navigator.userAgent;") or BROWSER_UA
        except Exception:
            ua = BROWSER_UA
        cookies = _collect_driver_cookies(driver)
        save_session_cookies(cookies)
        session = _build_session_from_cookies(cookies, user_agent=ua)
        courses = PKUAuth.fetch_course_list_via_session(session) or dom_courses
        print(f"[Auth] 登录成功并已加密缓存 Session，共获取 {len(courses)} 门课程。", flush=True)
        return session, courses
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass


def get_authenticated_session(
    headless: bool = False,
    force_login: bool = False,
) -> Tuple[requests.Session, List[Dict]]:
    """Reuse DPAPI session cookies if valid; otherwise auto-login from DPAPI vault."""
    if not force_login:
        cookies = load_session_cookies()
        if cookies:
            session = _build_session_from_cookies(cookies)
            courses = PKUAuth.fetch_course_list_via_session(session)
            if courses:
                print(
                    f"[Auth] 复用本地加密 Session 成功，获取 {len(courses)} 门课程（无需打开浏览器）。",
                    flush=True,
                )
                return session, courses
            print("[Auth] 本地缓存 Session 已过期，准备自动重新登录...", flush=True)

    creds = load_credentials()
    if creds is None:
        print("[Auth] 尚未配置本地加密密码本，正在弹出一次性配置窗口...", flush=True)
        if not run_gui_setup():
            raise SystemExit("未完成加密凭据配置，已退出。")
        creds = load_credentials()
        if creds is None:
            raise SystemExit("无法读取加密凭据，已退出。")

    username, password = creds
    return _perform_browser_login(username, password, headless=headless)


def _match_course(courses: List[Dict], query: str) -> Dict:
    """Match a course by exact/substring name or ID."""
    q = query.strip().lower()
    for c in courses:
        if c["id"].lower() == q or c["name"].lower() == q:
            return c
    matches = [c for c in courses if q in c["name"].lower() or q in c["id"].lower()]
    if not matches:
        avail = "\n  - ".join(f"{c['name']} (ID: {c['id']})" for c in courses)
        raise ValueError(f"未找到匹配 '{query}' 的课程。当前可选课程：\n  - {avail}")
    if len(matches) > 1:
        print(f"[Course] 匹配到 {len(matches)} 门课程，优先选择: {matches[0]['name']}", flush=True)
    return matches[0]


def _extract_sort_key(entry: Dict) -> Tuple[int, str]:
    """Extract chronological sort key from replay metadata."""
    text = f"{entry.get('sub_title', '')} {entry.get('filename', '')}"
    m_ymd = re.search(r"(20\d{2})[-_/年.]?(\d{1,2})[-_/月.]?(\d{1,2})", text)
    if m_ymd:
        y, m, d = int(m_ymd.group(1)), int(m_ymd.group(2)), int(m_ymd.group(3))
        m_hm = re.search(r"(\d{1,2})[:点时](\d{2})", text)
        hh = int(m_hm.group(1)) if m_hm else 0
        mm = int(m_hm.group(2)) if m_hm else 0
        return (y * 100000000 + m * 1000000 + d * 10000 + hh * 100 + mm, text)

    m_md = re.search(r"(\d{1,2})[-_/月.](\d{1,2})", text)
    if m_md:
        m, d = int(m_md.group(1)), int(m_md.group(2))
        return (m * 100 + d, text)

    m_lec = re.search(r"第\s*(\d+)\s*[讲课节]", text)
    if m_lec:
        return (int(m_lec.group(1)), text)

    return (0, text)


def sort_replays_chronologically(replays: List[Dict]) -> List[Dict]:
    """Sort replays oldest -> newest while keeping original order for ties."""
    if not replays:
        return []
    indexed = list(enumerate(replays))
    indexed.sort(key=lambda item: (_extract_sort_key(item[1]), item[0]))
    return [item[1] for item in indexed]


def fetch_course_replays(session: requests.Session, course: Dict) -> List[Dict]:
    """Fetch and deduplicate replay list via Blackboard streammedia pages."""
    print(f"[Replay] 正在抓取《{course['name']}》回放列表...", flush=True)
    entries = capture_replays_via_streammedia_session(session, course["url"], course["name"])
    if not entries:
        return []

    deduped: List[Dict] = []
    seen_ids = set()
    for e in entries:
        rid = str(e.get("replay_id") or e.get("download_url") or "")
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        deduped.append(e)

    return sort_replays_chronologically(deduped)


def _resolve_via_yjapise_iframe(session: requests.Session, play_url: str) -> Optional[str]:
    """Resolve signed yjapise iframe -> onlineroomse player auth_data -> direct HLS/VOD URL."""
    try:
        resp = session.get(play_url, timeout=20, allow_redirects=True)
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")
        iframe = next(
            (f for f in soup.find_all("iframe") if "yjapise" in (f.get("src") or "")),
            None,
        )
        if not iframe:
            return None
        iframe_src = iframe["src"]

        r2 = session.get(
            iframe_src,
            headers={"Referer": play_url},
            timeout=20,
            allow_redirects=False,
        )
        if r2.status_code not in (301, 302, 303, 307, 308):
            print(
                f"[Replay][Warn] yjapise 鉴权未跳转 (HTTP {r2.status_code}): {r2.text[:160]}",
                flush=True,
            )
            return None

        loc = r2.headers.get("Location", "")
        if "onlineroomse.pku.edu.cn/player" not in loc:
            return None

        q = parse_qs(urlparse(loc).query)
        course_id = q.get("course_id", [""])[0]
        sub_id = q.get("sub_id", [""])[0]
        app_id = q.get("app_id", [""])[0]
        auth_data = q.get("auth_data", [""])[0]

        inner_jwt = None
        for ck in session.cookies:
            if ck.name == "_token":
                m = re.search(
                    r"eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+",
                    unquote(ck.value),
                )
                if m:
                    inner_jwt = m.group(0)
                    break

        if not inner_jwt:
            print("[Replay][Warn] yjapise 未返回有效的 _token JWT。", flush=True)
            return None

        params = {
            "all": 1,
            "course_id": course_id,
            "sub_id": sub_id,
            "with_sub_data": 1,
            "with_room_data": 1,
            "show_all": 1,
            "show_delete": 2,
        }
        if app_id:
            params["app_id"] = app_id
        if auth_data:
            params["auth_data"] = auth_data

        hdrs = {
            "Authorization": f"Bearer {inner_jwt}",
            "Referer": loc,
            "Origin": "https://onlineroomse.pku.edu.cn",
            "Accept": "application/json, text/plain, */*",
        }
        ar = session.get(
            "https://onlineroomse.pku.edu.cn/courseapi/v2/schedule/get-sub-info-by-auth-data",
            params=params,
            headers=hdrs,
            timeout=20,
        )
        ar.raise_for_status()
        data = ar.json()
        items = data.get("list") or []
        if not items:
            return None

        sub_c_raw = items[0].get("sub_content", "{}")
        sub_c = json.loads(sub_c_raw) if isinstance(sub_c_raw, str) else (sub_c_raw or {})
        save_playback = sub_c.get("save_playback", {}) if isinstance(sub_c, dict) else {}
        is_m3u8 = str(save_playback.get("is_m3u8", "")).lower() == "yes"
        contents = save_playback.get("contents") or save_playback.get("mpc") or save_playback.get("pgc")

        if isinstance(contents, list) and contents:
            # Handle multi-resolution list if returned
            contents = contents[0].get("url") or contents[0]

        if is_m3u8 and isinstance(contents, str) and contents:
            return contents

        best_vod = _extract_best_vod_url(sub_c, raw_json=sub_c_raw if isinstance(sub_c_raw, str) else "")
        if best_vod:
            return best_vod
        if isinstance(contents, str) and contents:
            return contents
    except Exception as exc:
        print(f"[Replay][Warn] yjapise 解析异常: {exc}", flush=True)
    return None


def _resolve_entry_url(session: requests.Session, entry: Dict) -> str:
    """Resolve playVideo.action URL to a direct media URL (yjapise -> API -> streammedia -> Selenium)."""
    url = entry["download_url"]
    if "playVideo.action" not in url:
        return url

    resolved = _resolve_via_yjapise_iframe(session, url)
    if resolved:
        return resolved

    resolved = resolve_replay_url_via_api(url, session=session)
    if resolved:
        return resolved

    resolved = resolve_streammedia_download_url(session, url)
    if resolved:
        return resolved

    # Selenium fallback using persistent Edge profile + cookies
    token = extract_jwt_from_play_url(url)
    payload = _decode_jwt_payload(token) if token else None
    replay_course_id = str(payload.get("hqyCourseId", "")) if payload else ""
    replay_sub_id = str(entry.get("replay_id", ""))
    print("[Replay] 启用 Edge 浏览器回退解析回放真实地址...", flush=True)
    driver = _create_edge_driver(headless=False)
    try:
        driver.get("https://course.pku.edu.cn")
        for c in session.cookies:
            if "course.pku.edu.cn" in (c.domain or "course.pku.edu.cn"):
                try:
                    driver.add_cookie({"name": c.name, "value": c.value, "path": c.path or "/"})
                except Exception:
                    pass
        _jwt, cap_list = capture_replays_via_selenium(
            driver, replay_course_id=replay_course_id, token=token, play_url=url
        )
        for item in cap_list:
            if replay_sub_id and str(item.get("replay_id", "")) == replay_sub_id:
                return item["download_url"]
        if cap_list:
            return cap_list[0]["download_url"]
    finally:
        try:
            driver.quit()
        except Exception:
            pass

    raise RuntimeError(f"无法解析回放下载地址: {entry.get('sub_title')}")


def _is_valid_video_file(path: Path) -> bool:
    """Verify file exists, > 1 MB, and ffprobe reports valid stream duration."""
    if not path.exists() or path.stat().st_size < 1_000_000:
        return False
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        return res.returncode == 0 and float(res.stdout.strip()) > 1.0
    except Exception:
        return False


def download_replay_video(
    session: requests.Session,
    entry: Dict,
    course_dir: Path,
    redownload: bool = False,
) -> Path:
    """Download a single replay entry to course_dir and validate with ffprobe."""
    course_dir.mkdir(parents=True, exist_ok=True)
    raw_name = entry.get("filename") or f"{entry.get('title', 'Replay')} - {entry.get('sub_title', 'video')}.mp4"
    safe_name = sanitize_filename(raw_name)
    if not safe_name.lower().endswith(".mp4"):
        safe_name += ".mp4"
    target = course_dir / safe_name

    if not redownload and _is_valid_video_file(target):
        print(f"[Download] 已存在完整视频，跳过下载: {target}", flush=True)
        return target

    media_url = _resolve_entry_url(session, entry)
    tmp_path = course_dir / f"{target.stem}.tmp.mp4"
    if tmp_path.exists():
        tmp_path.unlink()

    if ".m3u8" in media_url.lower():
        print(f"[Download] 使用 FFmpeg 拉取 HLS 流 -> {target.name}", flush=True)
        pku_cookies = [
            f"{c.name}={c.value}"
            for c in session.cookies
            if "pku.edu.cn" in (c.domain or "")
        ]
        cookie_hdr = "; ".join(pku_cookies)
        hdrs = (
            "Referer: https://onlineroomse.pku.edu.cn/\r\n"
            "Origin: https://onlineroomse.pku.edu.cn\r\n"
            f"User-Agent: {BROWSER_UA}\r\n"
        )
        if cookie_hdr:
            hdrs += f"Cookie: {cookie_hdr}\r\n"
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-protocol_whitelist", "file,http,https,tcp,tls,crypto",
            "-headers", hdrs,
            "-i", media_url,
            "-c", "copy",
            "-bsf:a", "aac_adtstoasc",
            "-f", "mp4",
            str(tmp_path),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg m3u8 下载失败: {res.stderr.strip()}")
    else:
        print(f"[Download] 正在流式下载 -> {target.name}", flush=True)
        headers = {
            "Referer": "https://course.pku.edu.cn/",
            "User-Agent": BROWSER_UA,
        }
        with session.get(media_url, stream=True, timeout=(20, 120), headers=headers) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                raise RuntimeError("下载返回了 HTML 页面（可能登录态失效，请加 --force-login 重试）。")

            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            last_report = 0
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=1024 * 512):
                    if not chunk:
                        continue
                    f.write(chunk)
                    downloaded += len(chunk)
                    mb = downloaded // (1024 * 1024)
                    if mb >= last_report + 25:
                        last_report = mb
                        if total > 0:
                            pct = downloaded * 100.0 / total
                            print(f"  ... {mb} MB / {total // (1024 * 1024)} MB ({pct:.1f}%)", flush=True)
                        else:
                            print(f"  ... {mb} MB", flush=True)

    if not _is_valid_video_file(tmp_path):
        raise RuntimeError(f"下载文件校验失败（过小或 ffprobe 异常）: {tmp_path}")

    tmp_path.replace(target)
    size_mb = target.stat().st_size / (1024 * 1024)
    print(f"[Download] 完成: {target} ({size_mb:.1f} MB)", flush=True)
    return target


def run_extraction(
    video_path: Path,
    course_name: str,
    start: Optional[str],
    duration: Optional[str],
    compute_type: str,
) -> None:
    """Invoke scripts/extract_lecture.py on the downloaded replay video."""
    preset, cw_dir = resolve_course_preset(course_name)
    extract_script = SCRIPTS_DIR / "extract_lecture.py"
    cmd = [
        sys.executable,
        str(extract_script),
        str(video_path),
        "--course", preset,
        "--compute-type", compute_type,
    ]
    if cw_dir is not None:
        cmd.extend(["--courseware", str(cw_dir)])
    if start:
        cmd.extend(["--start", start])
    if duration:
        cmd.extend(["--duration", duration])

    print(f"[Extract] 启动视频转写与板书抽帧（preset={preset}）...", flush=True)
    res = subprocess.run(cmd)
    if res.returncode != 0:
        raise RuntimeError(f"extract_lecture.py exited with code {res.returncode}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Automated PKU Replay Download & Lecture Extraction Workflow"
    )
    parser.add_argument("--setup", action="store_true", help="Open one-time DPAPI encrypted vault setup popup")
    parser.add_argument("--list-courses", action="store_true", help="List available courses from PKU portal")
    parser.add_argument("--course", help="Target course name substring or course ID")
    parser.add_argument("--list-replays", action="store_true", help="List replays for --course without downloading")
    parser.add_argument("--latest", action="store_true", help="Select the newest replay of --course")
    parser.add_argument("--index", type=int, help="1-based replay index from --list-replays")
    parser.add_argument("--all", action="store_true", help="Download (and optionally extract) all replays of --course")
    parser.add_argument("--download-dir", default=str(DEFAULT_DOWNLOAD_DIR), help="Root dir for downloaded replays")
    parser.add_argument("--extract", action="store_true", help="Run extract_lecture.py right after download")
    parser.add_argument("--start", help="Optional clip start timestamp passed to extract_lecture.py")
    parser.add_argument("--duration", help="Optional clip duration passed to extract_lecture.py")
    parser.add_argument("--compute-type", default="auto", help="Whisper compute type (auto, float16, int8_float16, int8)")
    parser.add_argument("--visible", action="store_true", help="Show Edge browser window during login (default headless)")
    parser.add_argument("--force-login", action="store_true", help="Ignore cached DPAPI session cookies and re-login")
    parser.add_argument("--redownload", action="store_true", help="Re-download video even if valid local file exists")
    return parser.parse_args()


def main() -> None:
    args = parse_args()

    if args.setup:
        ok = run_gui_setup()
        sys.exit(0 if ok else 2)

    session, courses = get_authenticated_session(
        headless=not args.visible,
        force_login=args.force_login,
    )

    if args.list_courses or not args.course:
        print("\n=== 当前学期课程列表 ===")
        for idx, c in enumerate(courses, start=1):
            print(f"  [{idx:02d}] {c['name']}  (ID: {c['id']})")
        if not args.course:
            return

    course = _match_course(courses, args.course)
    replays = fetch_course_replays(session, course)
    if not replays:
        print(f"[Warn] 《{course['name']}》未检测到课堂实录回放。", flush=True)
        return

    print(f"\n=== 《{course['name']}》回放列表（共 {len(replays)} 节，按时间升序） ===")
    for idx, r in enumerate(replays, start=1):
        teacher = f" - {r['lecturer_name']}" if r.get("lecturer_name") else ""
        print(f"  [{idx:02d}] {r.get('sub_title', '回放')}{teacher}  |  {r.get('filename', '')}")

    if args.list_replays:
        return

    selected: List[Dict] = []
    if args.all:
        selected = replays
    elif args.index is not None:
        if not (1 <= args.index <= len(replays)):
            raise ValueError(f"--index 超出范围: {args.index}（有效范围 1..{len(replays)}）")
        selected = [replays[args.index - 1]]
    elif args.latest:
        selected = [replays[-1]]
    else:
        print("\n请指定 --latest、--index N、--all 或 --list-replays。")
        return

    course_dir = Path(args.download_dir) / sanitize_filename(course["name"])
    for item in selected:
        video_path = download_replay_video(session, item, course_dir, redownload=args.redownload)
        if args.extract:
            run_extraction(
                video_path=video_path,
                course_name=course["name"],
                start=args.start,
                duration=args.duration,
                compute_type=args.compute_type,
            )


if __name__ == "__main__":
    main()
