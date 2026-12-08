from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup

import config
from collector.ai_enricher import _extract_json_array, _find_opencode_bin
from collector.attachments import (
    MAX_FILE_BYTES,
    _score_attachment_for_reading,
    collect_and_read_attachments,
    extract_attachment_links,
    extract_text_from_bytes,
)
from collector.base import (
    classify_distance_zone,
    clean_text,
    extract_readable_text,
    is_in_target_area,
    make_http_client,
    normalize_deadline,
    parse_monthly_salary_krw,
    polite_sleep,
    stable_hash,
)

LIST_URL = "https://job.alio.go.kr/recruit.do"
CLEANEYE_LIST_URL = "https://job.cleaneye.go.kr/user/selectYpRecruitment.do"
CLEANEYE_DETAIL_URL = "https://job.cleaneye.go.kr/user/ypCareersData.do"
CLEANEYE_CODE_URL = "https://job.cleaneye.go.kr/common/selectAdminCode.do"
CLEANEYE_DOWNLOAD_URL = "https://job.cleaneye.go.kr/file/FileDownload.do"


def _build_year_windows(years: int = 5) -> List[Tuple[int, str, str]]:
    """최근 N년을 연도 단위(최신순)로 분할한 (year, s_date, e_date) 목록 반환."""
    today = date.today()
    start_year = today.year - max(1, years) + 1
    windows: List[Tuple[int, str, str]] = []
    for yr in range(today.year, start_year - 1, -1):
        y_start = date(yr, 1, 1)
        y_end = min(date(yr, 12, 31), today)
        if y_start <= today:
            windows.append((yr, y_start.strftime("%Y.%m.%d"), y_end.strftime("%Y.%m.%d")))
    return windows


def _is_list_intern_candidate(title: str, emp_raw: str, from_work_type_filter: bool = True) -> bool:
    """목록 단계에서 청년/체험형 인턴 후보 선별."""
    t = title or ""
    e = emp_raw or ""
    combined = f"{t} {e}"
    # 순수 채용형/채용연계형 인턴은 제외 (체험형과 병기되거나 '외 N' 통합채용은 통과)
    if ("채용형" in e or "채용형 인턴" in t or "채용연계" in t) and "체험형" not in combined and "외" not in e:
        return False
    if from_work_type_filter:
        # 잡알리오 work_type=R1060(청년인턴 체험형)으로 조회된 경우 통합채용('비정규직 외 1')도 포함
        return ("인턴" in combined) or ("체험형" in combined) or ("외" in e)
    if "인턴" not in combined and "체험형" not in combined:
        return False
    return True


def _parse_year_month(posted_raw: str, deadline: str) -> Tuple[int, int]:
    for s in (posted_raw, deadline):
        m = re.search(r"(20\d{2})[.\-/](\d{1,2})", s or "")
        if m:
            yr, mo = int(m.group(1)), int(m.group(2))
            if 2020 <= yr <= 2035 and 1 <= mo <= 12:
                return yr, mo
    today = date.today()
    return today.year, today.month


def _load_archive_cache() -> Dict[str, dict]:
    if config.INTERN_ARCHIVE_CACHE_PATH.exists():
        try:
            return json.loads(config.INTERN_ARCHIVE_CACHE_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_archive_cache(cache: Dict[str, dict]) -> None:
    try:
        config.INTERN_ARCHIVE_CACHE_PATH.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:
        pass


def _index_cache_by_idx(cache: Dict[str, dict]) -> Dict[str, dict]:
    by_idx: Dict[str, dict] = {}
    for k, v in cache.items():
        if isinstance(v, dict) and k.startswith("v1_"):
            parts = k.split("_", 2)
            if len(parts) >= 3 and parts[1]:
                by_idx[parts[1]] = v
    return by_idx


def _has_restricted_signal(title: str, raw_text: str, att_names: str = "") -> bool:
    """상세 본문(우대내용 가점 섹션 제외) + 제목 + 첨부파일명에 장애인 제한경쟁/별도전형 신호가 있는지 확인.
    (단순 '한국장애인고용공단' 기관명이나 '우대조건/우대내용'의 5~10% 가점 문구만 있는 일반 공고를 고속 제외)
    """
    body = (raw_text or "")[:6500]
    # ALIO 상세 페이지의 '우대조건' / '우대내용' 섹션(일반 가점 보일러플레이트)만 임시 제거
    body_no_pref = re.sub(r"우대조건[\s\S]{0,160}?(?=채용기간|등록일|응시자격)", " ", body)
    body_no_pref = re.sub(r"우대내용[\s\S]{0,1800}?(?=전형절차|전형방법|제출서류|접수방법|\[첨부|$)", " ", body_no_pref)

    sample = f"{title or ''}\n{att_names or ''}\n{body_no_pref}"
    # 기관명 보일러플레이트 제거
    cleaned = re.sub(r"한국장애인고용공단|장애인고용공단", " ", sample)
    return bool(re.search(r"장애|사회\s*형평|제한\s*경쟁", cleaned))


def _fetch_detail_batch(
    cands: List[dict],
    log_fn: Callable[[str], None] = print,
    max_workers: int = 2,
) -> List[dict]:
    """선별된 후보들의 상세 페이지(job.alio.go.kr)를 먼저 읽고, 장애인 제한경쟁 신호가 있는 공고만 첨부 공고문 다운로드."""
    if not cands:
        return []

    tls = threading.local()
    created_clients: List = []
    clients_lock = threading.Lock()

    def _get_client():
        c = getattr(tls, "client", None)
        if c is None:
            c = make_http_client()
            tls.client = c
            with clients_lock:
                created_clients.append(c)
        return c

    def _fetch_one(cand: dict) -> Optional[dict]:
        detail_text = (
            f"기관명: {cand['company']}\n제목: {cand['title']}\n"
            f"근무지: {cand['location_raw']}\n고용형태: {cand['emp_raw']}\n"
            f"등록일: {cand['posted_raw']}\n마감일: {cand['deadline_raw']}"
        )
        attachments: List[dict] = []
        att_read = False
        has_signal = False
        try:
            client = _get_client()
            polite_sleep(0.18)
            dr = client.get(cand["url"])
            if dr.status_code == 200:
                detail_text = extract_readable_text(dr.text, max_chars=5200)
                attachments = extract_attachment_links(dr.text, cand["url"])
                att_names = " ".join(a.get("name", "") for a in attachments)
                has_signal = _has_restricted_signal(cand["title"], detail_text, att_names)

                # 장애인 제한경쟁/별도전형 신호가 있는 후보에 대해서만 첨부 공고문 다운로드 (속도·서버부하 75% 절감)
                if has_signal and attachments:
                    polite_sleep(0.35)
                    att_links, att_txt = collect_and_read_attachments(
                        client, dr.text, cand["url"], max_read=2, max_total_chars=4200
                    )
                    if att_links:
                        attachments = att_links
                    if att_txt:
                        detail_text = f"{detail_text[:3400]}\n\n{att_txt}"
                        att_read = True
        except Exception:
            has_signal = _has_restricted_signal(cand["title"], detail_text)

        # 전국 재택 검색으로 유입된 경우, 실제 재택/원격 또는 수도권 공고인지 확인
        if not cand.get("from_metro_filter"):
            if not is_in_target_area(cand["location_raw"], cand["title"], detail_text):
                return None
            if not any(k in f"{cand['title']} {detail_text}" for k in ("장애", "사회형평")):
                return None

        out = dict(cand)
        out["raw_text"] = detail_text
        out["attachments"] = attachments
        out["attachment_read"] = att_read
        out["has_restricted_signal"] = has_signal
        return out

    fetched: List[dict] = []
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_fetch_one, c) for c in cands]
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res is not None:
                        fetched.append(res)
                except Exception:
                    pass
    finally:
        for c in created_clients:
            try:
                c.close()
            except Exception:
                pass
    return fetched


def collect_alio_intern_list(
    years: int = 5,
    max_pages_per_query: int = 25,
    log_fn: Callable[[str], None] = print,
) -> List[dict]:
    """잡알리오 공식 필터(work_type=R1060, keyword, 서울·경기 + 전국 재택, pageSet=50)로 최근 N년치 1~12월 목록만 고속 스캔."""
    windows = _build_year_windows(years=years)
    today_year = date.today().year

    # 연도별 4개 공식 쿼리 (중복 idx는 자동 통합)
    query_specs = [
        # (라벨, search_type, keyword, location 코드 목록, from_metro_filter)
        ("서울·경기 제목[장애]", "title", "장애", ("R3010", "R3017"), True),
        ("서울·경기 응시자격[장애]", "elig", "장애", ("R3010", "R3017"), True),
        ("서울·경기 제목[사회형평]", "title", "사회형평", ("R3010", "R3017"), True),
        ("전국 [재택]", "", "재택", (), False),
    ]

    listed_candidates: List[dict] = []
    seen_ids: set[str] = set()

    log_fn(f"=== 잡알리오 최근 {years}년치(1~12월 전체) 수도권 청년체험형 인턴 후보 스캔 시작 ===")

    with make_http_client() as client:
        for w_idx, (yr, s_date, e_date) in enumerate(windows, 1):
            # 올해는 진행중(2) 먼저 스캔 후 마감(3) 스캔, 과거 연도는 마감(3)만 스캔
            ing_codes = ("2", "3") if yr == today_year else ("3",)
            yr_found = 0
            for q_label, stype, kw, loc_codes, is_metro_q in query_specs:
                for ing_code in ing_codes:
                    prev_page_sig: Tuple[str, ...] = ()
                    for page in range(1, max_pages_per_query + 1):
                        params: List[Tuple[str, str]] = [
                            ("s_date", s_date),
                            ("e_date", e_date),
                            ("work_type", "R1060"),  # 청년인턴(체험형)
                            ("search_type", stype),
                            ("keyword", kw),
                            ("ing", ing_code),
                            ("pageSet", "50"),
                            ("pageNo", str(page)),
                        ]
                        for lc in loc_codes:
                            params.append(("location", lc))

                        try:
                            resp = client.get(LIST_URL, params=params)
                            if resp.status_code != 200:
                                break
                        except Exception as e:
                            log_fn(f"  ⚠️ 목록 요청 실패 ({yr} {q_label} p.{page}): {e}")
                            break

                        soup = BeautifulSoup(resp.text, "lxml")
                        rows = soup.select("table tbody tr")
                        page_ids: List[str] = []

                        for tr in rows:
                            a = tr.find("a", href=re.compile(r"recruitview\.do"))
                            if not a:
                                continue
                            href = a["href"]
                            m = re.search(r"idx=(\d+)", href)
                            idx = m.group(1) if m else href
                            page_ids.append(idx)
                            if idx in seen_ids:
                                continue

                            tds = [clean_text(td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                            # [chk, 번호, 제목, 기관명, 근무지, 고용형태, 등록일, 마감일]
                            title = clean_text(a.get_text(" ", strip=True)) or (tds[2] if len(tds) > 2 else "")
                            company = tds[3] if len(tds) > 3 else ""
                            location_raw = tds[4] if len(tds) > 4 else ""
                            emp_raw = tds[5] if len(tds) > 5 else ""
                            posted_raw = tds[6] if len(tds) > 6 else ""
                            deadline_raw = tds[7] if len(tds) > 7 else ""

                            if not _is_list_intern_candidate(title, emp_raw, from_work_type_filter=True):
                                continue

                            seen_ids.add(idx)
                            listed_candidates.append(
                                {
                                    "idx": idx,
                                    "title": title,
                                    "company": company,
                                    "location_raw": location_raw,
                                    "emp_raw": emp_raw,
                                    "posted_raw": posted_raw,
                                    "deadline_raw": deadline_raw,
                                    "ing_code": ing_code,
                                    "from_metro_filter": is_metro_q,
                                    "url": urljoin("https://job.alio.go.kr/", href),
                                }
                            )
                            yr_found += 1

                        if not page_ids:
                            break
                        cur_sig = tuple(page_ids)
                        if cur_sig == prev_page_sig:
                            break
                        prev_page_sig = cur_sig
                        if len(page_ids) < 50:
                            break
                        polite_sleep(0.10)

            log_fn(f"  [{w_idx}/{len(windows)}] {yr}년 ({s_date}~{e_date}): 후보 {yr_found}건 확보 (누적 {len(listed_candidates)}건)")

    return listed_candidates


def _load_cleaneye_code_maps(client) -> Dict[str, Dict[str, str]]:
    """클린아이 잡플러스 공통코드 매핑 조회."""
    maps: Dict[str, Dict[str, str]] = {}
    for key, dtl in (
        ("entRecruit", "P000001"),
        ("specialItem", "P000002"),
        ("jobType", "P000003"),
        ("employGb", "P000004"),
        ("workPlace", "P000005"),
        ("officeHours", "P000006"),
        ("yearincome", "P000007"),
        ("sido", "T000008"),
    ):
        try:
            r = client.post(CLEANEYE_CODE_URL, data={"gubun": "2", "dtlCd": dtl}, timeout=10.0)
            if r.status_code == 200:
                rows = r.json().get("data", []) or []
                maps[key] = {str(x.get("code", "")): str(x.get("codenm", "")) for x in rows}
            else:
                maps[key] = {}
        except Exception:
            maps[key] = {}
    return maps


def collect_cleaneye_intern_list(
    years: int = 5,
    log_fn: Callable[[str], None] = print,
) -> List[dict]:
    """행정안전부 클린아이 잡플러스(지방공기업)에서 최근 N년치 서울·경기 인턴 공고 목록 수집."""
    windows = _build_year_windows(years=years)
    listed: List[dict] = []
    seen_ids: set[str] = set()
    today = date.today()

    log_fn(f"=== 클린아이 잡플러스(지방공기업) 최근 {years}년치 서울·경기 인턴 목록 스캔 시작 ===")

    with make_http_client() as client:
        code_maps = _load_cleaneye_code_maps(client)
        sido_map = code_maps.get("sido", {})

        for w_idx, (yr, s_date, e_date) in enumerate(windows, 1):
            pub_s = s_date.replace(".", "-")
            # 클린아이 pubEndDate는 접수마감일 상한이므로, 올해 공고는 마감일이 오늘 이후(연말·내년 초)인 진행중 공고까지 포함
            pub_e = f"{yr + 1}-03-31" if yr == today.year else e_date.replace(".", "-")
            yr_found = 0
            page = 1
            while page <= 50:
                try:
                    resp = client.post(
                        CLEANEYE_LIST_URL,
                        data={
                            "pubDate": pub_s,
                            "pubEndDate": pub_e,
                            "jobTypeList[]": ["702005"],  # 인턴
                            "workPlaceList[]": ["704001", "704009"],  # 서울특별시, 경기도
                            "pageIndex": str(page),
                        },
                        timeout=15.0,
                    )
                    if resp.status_code != 200:
                        break
                    payload = resp.json()
                except Exception as e:
                    log_fn(f"  ⚠️ 클린아이 목록 요청 실패 ({yr} p.{page}): {e}")
                    break

                rows = payload.get("list") or []
                if not rows:
                    break

                for row in rows:
                    empyear = str(row.get("empyear") or yr).strip()
                    yp_ent_id = str(row.get("ypEntId") or "").strip()
                    ent_seq = str(row.get("entSeq") or "").strip()
                    if not yp_ent_id or not ent_seq:
                        continue
                    idx = f"ce-{empyear}-{yp_ent_id}-{ent_seq}"
                    if idx in seen_ids:
                        continue

                    title = clean_text(str(row.get("entTitle") or ""))
                    company = clean_text(str(row.get("entName") or ""))
                    if not title:
                        continue

                    # 합격자 발표·면접 안내 등 단순 결과 공지 제외
                    if re.search(r"합격자\s*(?:발표|공고|안내)|면접\s*(?:전형|대상자)\s*안내|서류\s*전형\s*합격", title):
                        continue
                    # 순수 채용형 인턴 제외 (체험형 병기 시 통과)
                    if ("채용형" in title or "채용연계" in title) and "체험형" not in title:
                        continue

                    seen_ids.add(idx)
                    pub_date = str(row.get("pubDate") or "").strip()
                    pub_end = str(row.get("pubEndDate") or "").strip()
                    status_cd = str(row.get("status") or "").strip()
                    ing_code = "2" if status_cd in ("709001", "709002") else "3"
                    if re.match(r"^20\d{2}-\d{2}-\d{2}$", pub_end):
                        try:
                            y2, m2, d2 = map(int, pub_end.split("-"))
                            if date(y2, m2, d2) < today:
                                ing_code = "3"
                        except ValueError:
                            pass

                    sido_name = sido_map.get(str(row.get("sidoCd") or ""), "")
                    detail_url = (
                        f"{CLEANEYE_DETAIL_URL}?empyear={empyear}&ypEntId={yp_ent_id}&entSeq={ent_seq}"
                    )
                    listed.append(
                        {
                            "idx": idx,
                            "source_id": "cleaneye",
                            "source": "클린아이(지방공기업)",
                            "title": title,
                            "company": company,
                            "location_raw": sido_name or "수도권",
                            "emp_raw": "인턴",
                            "posted_raw": pub_date,
                            "deadline_raw": pub_end,
                            "ing_code": ing_code,
                            "from_metro_filter": True,
                            "url": detail_url,
                        }
                    )
                    yr_found += 1

                total_cnt = int(payload.get("cnt") or 0)
                if page * 10 >= total_cnt or len(rows) < 10:
                    break
                page += 1
                polite_sleep(0.08)

            log_fn(f"  [클린아이 {w_idx}/{len(windows)}] {yr}년: 후보 {yr_found}건 확보 (누적 {len(listed)}건)")

    return listed


def _fetch_cleaneye_detail_batch(
    cands: List[dict],
    log_fn: Callable[[str], None] = print,
    max_workers: int = 2,
) -> List[dict]:
    """클린아이 잡플러스 상세 페이지 + 첨부 공고문(PDF/HWP/HWPX) 수집."""
    if not cands:
        return []

    with make_http_client() as init_client:
        code_maps = _load_cleaneye_code_maps(init_client)

    tls = threading.local()
    created_clients: List = []
    clients_lock = threading.Lock()

    def _get_client():
        c = getattr(tls, "client", None)
        if c is None:
            c = make_http_client()
            tls.client = c
            with clients_lock:
                created_clients.append(c)
        return c

    def _decode_js_var(html: str, var_name: str, cmap: Dict[str, str]) -> str:
        m = re.search(rf"var\s+{re.escape(var_name)}\s*=\s*'([^']*)'", html)
        if not m:
            return ""
        raw_val = m.group(1).strip()
        if not raw_val:
            return ""
        parts = [cmap.get(code.strip(), code.strip()) for code in raw_val.split("|") if code.strip()]
        return ", ".join(p for p in parts if p)

    def _fetch_one(cand: dict) -> Optional[dict]:
        title = cand["title"]
        # 제목에 '일반전형'이 명시되어 있고 '장애'·'사회형평' 언급이 없으면 일반 전형으로 고속 제외
        if "일반전형" in title and not any(k in title for k in ("장애", "사회형평")):
            out = dict(cand)
            out["raw_text"] = f"[클린아이 지방공기업]\n기관명: {cand['company']}\n제목: {title}\n일반전형"
            out["attachments"] = []
            out["attachment_read"] = False
            out["has_restricted_signal"] = False
            return out

        detail_text = (
            f"[클린아이 잡플러스 지방공기업 공고]\n기관명: {cand['company']}\n제목: {title}\n"
            f"근무지: {cand['location_raw']}\n고용형태: 인턴\n"
            f"등록일: {cand['posted_raw']}\n마감일: {cand['deadline_raw']}"
        )
        attachments: List[dict] = []
        att_read = False

        try:
            client = _get_client()
            polite_sleep(0.15)
            dr = client.get(cand["url"], timeout=15.0)
            if dr.status_code == 200:
                html = dr.text
                ent_recruit = _decode_js_var(html, "entRecruit", code_maps.get("entRecruit", {}))
                employ_gb = _decode_js_var(html, "employGb", code_maps.get("employGb", {}))
                job_type = _decode_js_var(html, "jobType", code_maps.get("jobType", {}))
                yearincome = _decode_js_var(html, "yearincome", code_maps.get("yearincome", {}))
                office_hours = _decode_js_var(html, "officeHours", code_maps.get("officeHours", {}))
                work_place = _decode_js_var(html, "workPlace", code_maps.get("workPlace", {}))
                special_item = _decode_js_var(html, "specialItem", code_maps.get("specialItem", {}))

                meta_header = (
                    f"[클린아이 잡플러스 지방공기업 공고]\n"
                    f"기관명: {cand['company']}\n제목: {title}\n"
                    f"모집분야: {ent_recruit or '-'} / 채용구분: {employ_gb or '-'} / 고용형태: {job_type or '인턴'}\n"
                    f"근무지: {work_place or cand['location_raw']} / 근무시간: {office_hours or '-'} / 보수: {yearincome or '-'}\n"
                    f"우대사항: {special_item or '-'} / 접수기간: {cand['posted_raw']} ~ {cand['deadline_raw']}\n"
                )
                page_txt = extract_readable_text(html, max_chars=3600)
                detail_text = f"{meta_header}\n{page_txt}"

                # fn_FileDown('uploadFilename','originalFilename','filePath','pageName') 추출
                file_calls = re.findall(
                    r"fn_FileDown\(\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'",
                    html,
                )
                scored_files = []
                for up_fn, orig_fn, fpath in file_calls:
                    clean_fn = clean_text(orig_fn)
                    attachments.append({"name": clean_fn[:120], "url": cand["url"]})
                    scored_files.append((_score_attachment_for_reading(clean_fn), up_fn, clean_fn, fpath))

                # 공고문 우선순위 정렬 후 최대 1건 본문 텍스트 추출 (양식/서식 파일 제외)
                scored_files.sort(key=lambda x: x[0], reverse=True)
                for score, up_fn, orig_fn, fpath in scored_files[:2]:
                    if score <= -8 and "공고" not in orig_fn:
                        continue
                    try:
                        polite_sleep(0.20)
                        with client.stream(
                            "POST",
                            CLEANEYE_DOWNLOAD_URL,
                            data={
                                "UPLOAD_FILENAME": up_fn,
                                "ORIGINAL_FILENAME": orig_fn,
                                "FILE_PATH": fpath,
                            },
                            headers={"Referer": cand["url"]},
                            timeout=12.0,
                        ) as fresp:
                            if fresp.status_code != 200:
                                continue
                            ct = (fresp.headers.get("content-type") or "").lower()
                            if "text/html" in ct:
                                continue
                            buf = bytearray()
                            too_big = False
                            for ch in fresp.iter_bytes(65536):
                                buf.extend(ch)
                                if len(buf) > MAX_FILE_BYTES:
                                    too_big = True
                                    break
                            if too_big or not buf:
                                continue
                            att_txt = extract_text_from_bytes(
                                bytes(buf), filename=orig_fn, content_type=ct, max_chars=4200
                            )
                            if len(att_txt) >= 60:
                                detail_text = f"{detail_text[:3000]}\n\n[첨부 공고문: {orig_fn}]\n{att_txt}"
                                att_read = True
                                break
                    except Exception:
                        continue
        except Exception:
            pass

        att_names = " ".join(a.get("name", "") for a in attachments)
        # 클린아이의 '우대사항: 장애인' 라인은 일반 가점일 수 있으므로 제거 후 제한경쟁/장애 신호 확인
        check_body = re.sub(r"우대사항:[^\n]*", " ", detail_text)
        has_signal = _has_restricted_signal(title, check_body, att_names)

        out = dict(cand)
        out["raw_text"] = detail_text
        out["attachments"] = attachments[:4]
        out["attachment_read"] = att_read
        out["has_restricted_signal"] = has_signal
        return out

    fetched: List[dict] = []
    try:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            futs = [pool.submit(_fetch_one, c) for c in cands]
            for fut in as_completed(futs):
                try:
                    res = fut.result()
                    if res is not None:
                        fetched.append(res)
                except Exception:
                    pass
    finally:
        for c in created_clients:
            try:
                c.close()
            except Exception:
                pass
    return fetched


def collect_alio_intern_candidates(
    years: int = 5,
    max_pages_per_query: int = 25,
    log_fn: Callable[[str], None] = print,
) -> List[dict]:
    """목록 스캔 + 캐시 미적중 건 상세·첨부 일괄 수집 (호환용 래퍼)."""
    listed = collect_alio_intern_list(years=years, max_pages_per_query=max_pages_per_query, log_fn=log_fn)
    cache = _load_archive_cache()
    cached_by_idx = _index_cache_by_idx(cache)
    ready_from_cache: List[dict] = []
    need_fetch: List[dict] = []
    for cand in listed:
        if cand.get("ing_code") == "3" and cand["idx"] in cached_by_idx:
            c_copy = dict(cand)
            c_copy["from_cache_item"] = cached_by_idx[cand["idx"]]
            ready_from_cache.append(c_copy)
        else:
            need_fetch.append(cand)
    fetched = _fetch_detail_batch(need_fetch, log_fn=log_fn, max_workers=4)
    return ready_from_cache + fetched


def _rule_based_intern_item(cand: dict) -> dict:
    """DeepSeek 실패/미사용 시 안전 폴백."""
    title = cand["title"]
    company = cand["company"]
    text = cand.get("raw_text", "")
    emp_raw = cand.get("emp_raw", "")
    deadline = normalize_deadline(cand.get("deadline_raw", ""))
    posted = normalize_deadline(cand.get("posted_raw", "")) if cand.get("posted_raw") else ""
    if posted == "채용시까지":
        posted = cand.get("posted_raw", "")
    yr, mo = _parse_year_month(cand.get("posted_raw", ""), deadline)
    zone, rank, is_remote = classify_distance_zone(cand.get("location_raw", ""), f"{title} {text}")

    combined = f"{title} {emp_raw} {text[:2500]}"
    is_restricted = bool(
        re.search(
            r"제한\s*경쟁|장애인\s*(?:전용|전형|부문|분야|구분\s*모집|특별\s*채용|별도\s*전형|만\s*(?:채용|모집|지원))|[\(\[]\s*장애인\s*(?:전형|제한|부문|분야)?\s*[\)\]]",
            combined,
        )
    )
    is_exp = ("인턴" in f"{title} {emp_raw}") and not (
        ("채용형" in f"{title} {emp_raw}") and ("체험형" not in combined)
    )

    m_sal = re.search(r"(?:월급|월\s*보수|보수|급여)[^\n]{0,20}?([\d,]{3,8}\s*(?:만원|원))", text[:3500])
    salary_text = m_sal.group(0).strip() if m_sal else "공고문 참고"
    salary_monthly = parse_monthly_salary_krw(salary_text)
    m_per = re.search(r"(?:근무기간|계약기간|임용기간)[^\n]{0,25}?(\d{1,2}\s*개월)", text[:3500])
    work_period = m_per.group(1) if m_per else "상세 참고"
    has_written = bool(re.search(r"필기\s*(?:시험|전형)|NCS\s*(?:필기|직업기초)", text[:3000]))
    has_bonus = bool(re.search(r"정규직[^\n]{0,25}가점|서류\s*(?:전형\s*)?(?:면제|가점)", text[:3500]))

    status = "접수중"
    if cand.get("ing_code") == "3":
        status = "마감"
    elif re.match(r"^20\d{2}-\d{2}-\d{2}$", deadline):
        try:
            y2, m2, d2 = map(int, deadline.split("-"))
            if date(y2, m2, d2) < date.today():
                status = "마감"
        except ValueError:
            pass

    src_id = cand.get("source_id", "alio")
    item_id = f"cleaneye_intern_{cand['idx']}" if src_id == "cleaneye" else f"alio_intern_{cand['idx']}"
    return {
        "id": item_id,
        "source": cand.get("source", "잡알리오"),
        "year": yr,
        "month": mo,
        "company": company,
        "title": title,
        "url": cand["url"],
        "location": cand.get("location_raw") or "상세 참고",
        "distance_zone": zone,
        "distance_rank": rank,
        "is_remote": is_remote,
        "posted_date": posted,
        "application_start": "",
        "deadline": deadline,
        "status": status,
        "is_disabled_restricted": is_restricted,
        "is_experiential_intern": is_exp,
        "recruit_count": "공고문 참고",
        "competition_info": "미공개",
        "work_period": work_period,
        "salary_text": salary_text,
        "salary_monthly_krw": salary_monthly,
        "work_hours": "주 5일 전일제 (공고문 참고)",
        "selection_process": "서류 → 면접 (공고문 참고)",
        "has_written_test": has_written,
        "regular_bonus": "정규직 채용 시 가점 언급 (공고문 확인)" if has_bonus else "명시 없음",
        "has_regular_bonus": has_bonus,
        "disability_condition": "장애인 제한경쟁 (공고문 확인)" if is_restricted else "장애인 우대/일반",
        "disability_severity": "상세 확인",
        "age_limit": "청년 연령 기준 (공고문 참고)",
        "preferred_certs": "공고문 참고",
        "duties": clean_text(text[:220]),
        "tips": [
            f"{company}의 {yr}년 {mo}월 공고입니다.",
            f"근무기간 {work_period} / 급여 {salary_text}",
        ],
        "attachments": cand.get("attachments", []),
        "attachment_read": bool(cand.get("attachment_read", False)),
        "ai_processed": False,
    }


def _call_deepseek_intern_batch(batch: List[dict]) -> Optional[List[dict]]:
    opencode_bin = _find_opencode_bin()
    if not opencode_bin:
        return None

    payload = []
    for idx, c in enumerate(batch):
        payload.append(
            {
                "idx": idx,
                "company_hint": c["company"],
                "title_hint": c["title"],
                "location_hint": c.get("location_raw", ""),
                "emp_hint": c.get("emp_raw", ""),
                "posted_hint": c.get("posted_raw", ""),
                "deadline_hint": c.get("deadline_raw", ""),
                "text": (c.get("raw_text") or "")[: (6200 if c.get("attachment_read") else 5200)],
            }
        )

    instructions = (
        "너는 한국 공공기관(중앙 공공기관 및 지방공기업) 장애인 채용 및 청년체험형 인턴 전문 분석가다. "
        "아래 잡알리오/클린아이 공고 원문(첨부 공고문 포함)을 정밀하게 읽고, 각 항목을 아래 스키마의 순수 JSON 배열(Array)로만 출력하라. "
        "설명 문장이나 마크다운 코드블록 없이 JSON 배열만 출력할 것.\n\n"
        "핵심 판정 기준:\n"
        "1) is_disabled_restricted (boolean): 공고에 '장애인 제한경쟁', '장애인 별도전형/구분모집/특별채용', '장애인 부문(분야) 별도 선발', '장애인 전용'이 명시된 경우에만 true. "
        "일반 전형에서 단순히 '장애인 우대/가점 부여'만 있는 공고는 반드시 false!\n"
        "2) is_experiential_intern (boolean): '청년인턴(체험형)', '체험형 청년인턴', '체험형 인턴'이면 true. "
        "순수 '채용형 인턴'(정규직 전환 전제)이나 일반 계약직/정규직이면 false!\n\n"
        "각 원소 필드:\n"
        "- idx: 정수 (입력 idx 그대로)\n"
        "- is_disabled_restricted: boolean\n"
        "- is_experiential_intern: boolean\n"
        "- company: 문자열 (정확한 공공기관명)\n"
        "- title: 문자열 (깔끔하게 정리한 공고 제목)\n"
        "- location: 문자열 (구체적 근무지 예: '서울 영등포구', '경기도 고양시 일산동구', '수도권(서울·경기)')\n"
        "- is_remote: boolean (재택근무 가능 여부)\n"
        "- recruit_count: 문자열 (장애인 제한경쟁 모집 인원 중심 예: '장애인 제한경쟁 5명 (전체 30명 중)', '장애인 2명')\n"
        "- competition_info: 문자열 (본문 하단 전형단계별 선발인원·응시인원 표에 실제 숫자가 있으면 예: '1차 18명 응시 / 최종 3명 선발 (6:1)', 모두 '-'이거나 없으면 '미공개')\n"
        "- work_period: 문자열 (예: '6개월 (2025.07~2025.12)', '5개월', '3개월')\n"
        "- salary_text: 문자열 (예: '월 약 215만원 (식대 포함)', '월 209만원', '공고문 참고')\n"
        "- salary_monthly_krw: 정수 또는 null (월급 만원 단위 정수 예: 215, 모르면 null)\n"
        "- work_hours: 문자열 (예: '주 5일, 09:00~18:00 (전일제)', '주 5일 일 6시간')\n"
        "- selection_process: 문자열 (전형 절차와 배수 요약 예: '서류(3배수) → AI역량검사 → 면접')\n"
        "- has_written_test: boolean (NCS/전공 등 필기시험이 있으면 true, 서류+면접 또는 AI역량검사만이면 false)\n"
        "- regular_bonus: 문자열 (인턴 수료·우수인턴 시 정규직 공채 가점/서류면제 등 혜택 요약, 없으면 '명시 없음')\n"
        "- has_regular_bonus: boolean (정규직 공채 가점·우대 혜택이 명시되어 있으면 true)\n"
        "- disability_condition: 문자열 (예: '장애인 제한경쟁 · 등록장애인(중증/경증 무관)', '중증장애인 한정')\n"
        "- disability_severity: 다음 중 하나 ['중증·경증 무관', '중증만 가능', '경증만 가능', '중증 우대', '상세 확인']\n"
        "- age_limit: 문자열 (예: '만 19세~34세 청년', '만 15~34세', '연령 제한 없음')\n"
        "- preferred_certs: 문자열 (우대 자격증·어학·우대사항 요약 예: '컴활 1·2급, 한국사 1~2급, 토익 700+', 없으면 '명시 없음')\n"
        "- duties: 문자열 (담당 직무 1~2문장 요약)\n"
        "- application_start: 문자열 (YYYY-MM-DD, 없으면 '')\n"
        "- deadline: 문자열 (YYYY-MM-DD 또는 '채용시까지')\n"
        "- tips: 문자열 배열 2~3개 (구직자가 다음 연도 지원 준비할 때 도움 되는 핵심 포인트 2~3줄)\n\n"
        "=== 입력 공고 JSON ===\n"
        + json.dumps(payload, ensure_ascii=False)
    )

    try:
        cmd = [
            opencode_bin,
            "run",
            "-m",
            config.OPENCODE_MODEL,
            "--pure",
            "위 지시사항과 입력 공고 JSON을 분석해서 순수 JSON 배열만 출력하라.",
        ]
        env = os.environ.copy()
        env["NO_COLOR"] = "1"
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.run(
            cmd,
            input=instructions,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=150,
            env=env,
            cwd=str(config.ROOT_DIR),
            creationflags=creation_flags,
        )
        if proc.returncode != 0:
            return None
        parsed = _extract_json_array(proc.stdout)
        return parsed if isinstance(parsed, list) else None
    except Exception:
        return None


def analyze_intern_candidates_with_deepseek(
    candidates: List[dict],
    use_ai: bool = True,
    batch_size: int = 5,
    log_fn: Callable[[str], None] = print,
    cache: Optional[Dict[str, dict]] = None,
    quiet: bool = False,
) -> Tuple[List[dict], dict]:
    """후보 공고들을 DeepSeek 4.1로 심층 분석하고 캐시에 저장."""
    if cache is None:
        cache = _load_archive_cache()
    results_map: Dict[str, dict] = {}
    to_process: List[Tuple[str, dict]] = []
    cached_hits = 0
    fast_skipped = 0

    for cand in candidates:
        cached_item = cand.get("from_cache_item")
        key = f"v1_{cand['idx']}_{stable_hash((cand.get('raw_text') or '')[:400])}"
        if cached_item is None and key in cache:
            cached_item = cache[key]

        if isinstance(cached_item, dict):
            item = dict(cached_item)
            item.setdefault("source", cand.get("source", "잡알리오"))
            # 최신 지역 분류 규칙 재적용 (광주광역시 오탐 등 자동 보정)
            zone, rank, is_rem = classify_distance_zone(
                item.get("location", ""), f"{item.get('title', '')} {item.get('duties', '')}"
            )
            item["distance_zone"] = zone
            item["distance_rank"] = rank
            item["is_remote"] = bool(item.get("is_remote") or is_rem)

            # 상태(접수중/마감)만 최신 기준으로 갱신
            dl = item.get("deadline", "")
            if cand.get("ing_code") == "3":
                item["status"] = "마감"
            elif re.match(r"^20\d{2}-\d{2}-\d{2}$", dl):
                try:
                    y2, m2, d2 = map(int, dl.split("-"))
                    item["status"] = "마감" if date(y2, m2, d2) < date.today() else "접수중"
                except ValueError:
                    pass
            results_map[cand["idx"]] = item
            cached_hits += 1
        elif not cand.get("has_restricted_signal", _has_restricted_signal(cand.get("title", ""), cand.get("raw_text", ""))):
            # 제한경쟁/별도전형 신호가 전혀 없는 일반 공고는 AI 호출 없이 빠르게 캐시 처리
            base_item = _rule_based_intern_item(cand)
            base_item["is_disabled_restricted"] = False
            base_item["fast_filtered"] = True
            results_map[cand["idx"]] = base_item
            cache[key] = base_item
            fast_skipped += 1
        else:
            to_process.append((key, cand))

    if fast_skipped:
        _save_archive_cache(cache)

    if not quiet:
        log_fn(
            f"DeepSeek 4.1 심층 분석 대상: 신규 {len(to_process)}건 "
            f"(캐시 재사용 {cached_hits}건 / 일반공고 고속제외 {fast_skipped}건)"
        )

    ai_ok = 0
    fallback_cnt = 0

    if use_ai and to_process:
        batches = [to_process[i : i + batch_size] for i in range(0, len(to_process), batch_size)]

        def _run_batch(b_idx: int, chunk: List[Tuple[str, dict]]):
            raw_list = [c for _, c in chunk]
            parsed = _call_deepseek_intern_batch(raw_list)
            return b_idx, chunk, parsed

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(_run_batch, i + 1, b) for i, b in enumerate(batches)]
            done_batches = 0
            for fut in as_completed(futs):
                b_idx, chunk, parsed = fut.result()
                done_batches += 1
                by_idx = {}
                if parsed:
                    for obj in parsed:
                        if isinstance(obj, dict) and isinstance(obj.get("idx"), int):
                            by_idx[obj["idx"]] = obj

                for local_i, (ckey, cand) in enumerate(chunk):
                    ai_obj = by_idx.get(local_i)
                    base_item = _rule_based_intern_item(cand)
                    if ai_obj:
                        merged = dict(base_item)
                        for field in (
                            "company",
                            "title",
                            "location",
                            "recruit_count",
                            "competition_info",
                            "work_period",
                            "salary_text",
                            "work_hours",
                            "selection_process",
                            "regular_bonus",
                            "disability_condition",
                            "disability_severity",
                            "age_limit",
                            "preferred_certs",
                            "duties",
                            "application_start",
                        ):
                            val = ai_obj.get(field)
                            if isinstance(val, str) and val.strip():
                                merged[field] = val.strip()

                        for bfield in (
                            "is_disabled_restricted",
                            "is_experiential_intern",
                            "is_remote",
                            "has_written_test",
                            "has_regular_bonus",
                        ):
                            if isinstance(ai_obj.get(bfield), bool):
                                merged[bfield] = ai_obj[bfield]

                        if isinstance(ai_obj.get("salary_monthly_krw"), (int, float)):
                            merged["salary_monthly_krw"] = int(round(ai_obj["salary_monthly_krw"]))
                        elif not merged.get("salary_monthly_krw"):
                            merged["salary_monthly_krw"] = parse_monthly_salary_krw(merged.get("salary_text", ""))

                        dl_ai = ai_obj.get("deadline")
                        if isinstance(dl_ai, str) and dl_ai.strip():
                            merged["deadline"] = normalize_deadline(dl_ai)
                        if isinstance(ai_obj.get("tips"), list) and ai_obj["tips"]:
                            merged["tips"] = [str(x).strip() for x in ai_obj["tips"][:3] if str(x).strip()]

                        # 생활권 재계산
                        zone, rank, is_rem = classify_distance_zone(
                            merged["location"], f"{merged['title']} {cand.get('raw_text', '')[:600]}"
                        )
                        merged["distance_zone"] = zone
                        merged["distance_rank"] = rank
                        merged["is_remote"] = bool(merged["is_remote"] or is_rem)
                        merged["ai_processed"] = True

                        results_map[cand["idx"]] = merged
                        cache[ckey] = merged
                        ai_ok += 1
                    else:
                        results_map[cand["idx"]] = base_item
                        fallback_cnt += 1

                _save_archive_cache(cache)
                if not quiet:
                    log_fn(f"  🤖 DeepSeek 배치 {done_batches}/{len(batches)} 완료 (AI성공 {ai_ok} / 폴백 {fallback_cnt})")
    else:
        for ckey, cand in to_process:
            item = _rule_based_intern_item(cand)
            results_map[cand["idx"]] = item
            fallback_cnt += 1

    # 최종 필터: 장애인 제한경쟁/전용 + 체험형 청년인턴 + 수도권/재택만 엄선
    all_analyzed = list(results_map.values())
    matched = [
        item
        for item in all_analyzed
        if item.get("is_disabled_restricted")
        and item.get("is_experiential_intern")
        and (item.get("distance_rank", 9) <= 5 or item.get("is_remote") or "전국" in item.get("location", "") or "수도권" in item.get("location", ""))
    ]

    # 최신순 정렬 (접수중 최상단 → 연도/월 최신순 → 거리순)
    matched.sort(
        key=lambda x: (
            0 if x.get("status") == "접수중" else 1,
            -(x.get("year") or 0),
            -(x.get("month") or 0),
            -(1 if x.get("posted_date") else 0),
            x.get("distance_rank", 9),
        )
    )

    stats = {
        "total_candidates": len(candidates),
        "cached_hits": cached_hits,
        "fast_skipped": fast_skipped,
        "ai_ok": ai_ok,
        "fallback": fallback_cnt,
        "matched_count": len(matched),
    }
    return matched, stats


def run_intern_archive_collection(
    years: int = 5,
    use_ai: Optional[bool] = None,
    log_fn: Callable[[str], None] = print,
) -> dict:
    t0 = time.time()
    ai_enabled = config.ENABLE_AI if use_ai is None else use_ai

    listed_alio = collect_alio_intern_list(years=years, log_fn=log_fn)
    listed_cleaneye = collect_cleaneye_intern_list(years=years, log_fn=log_fn)
    listed = listed_alio + listed_cleaneye
    cache = _load_archive_cache()
    cached_by_idx = _index_cache_by_idx(cache)

    ready_from_cache: List[dict] = []
    need_fetch_alio: List[dict] = []
    need_fetch_cleaneye: List[dict] = []
    for cand in listed:
        if cand.get("ing_code") == "3" and cand["idx"] in cached_by_idx:
            c_copy = dict(cand)
            c_copy["from_cache_item"] = cached_by_idx[cand["idx"]]
            ready_from_cache.append(c_copy)
        elif cand.get("source_id") == "cleaneye":
            need_fetch_cleaneye.append(cand)
        else:
            need_fetch_alio.append(cand)

    log_fn(
        f"상세·첨부 + DeepSeek 청크 처리 대상: 잡알리오 {len(need_fetch_alio)}건 + 클린아이 {len(need_fetch_cleaneye)}건 "
        f"(기존 마감 캐시 재사용 {len(ready_from_cache)}건 즉시 통과)"
    )

    all_matched_by_id: Dict[str, dict] = {}
    total_ai_ok = 0
    total_fallback = 0
    total_fast_skipped = 0
    total_cached = 0
    total_valid_scanned = len(ready_from_cache)

    # 1) 기존 캐시 항목 먼저 반영
    if ready_from_cache:
        m_cached, st_cached = analyze_intern_candidates_with_deepseek(
            ready_from_cache, use_ai=ai_enabled, batch_size=5, log_fn=log_fn, cache=cache, quiet=True
        )
        total_cached += st_cached["cached_hits"]
        for it in m_cached:
            all_matched_by_id[it["id"]] = it

    # 2) 미캐시 항목을 출처별 60건 청크 단위로 [상세·첨부 수집 → AI 분석 → 즉시 캐시 저장]
    chunk_size = 60
    for src_label, src_list, fetch_fn in (
        ("잡알리오", need_fetch_alio, _fetch_detail_batch),
        ("클린아이", need_fetch_cleaneye, _fetch_cleaneye_detail_batch),
    ):
        total_chunks = (len(src_list) + chunk_size - 1) // chunk_size
        for c_idx in range(total_chunks):
            chunk = src_list[c_idx * chunk_size : (c_idx + 1) * chunk_size]
            fetched_chunk = fetch_fn(chunk, log_fn=log_fn, max_workers=2)
            total_valid_scanned += len(fetched_chunk)
            m_chunk, st_chunk = analyze_intern_candidates_with_deepseek(
                fetched_chunk, use_ai=ai_enabled, batch_size=5, log_fn=log_fn, cache=cache, quiet=True
            )
            total_ai_ok += st_chunk["ai_ok"]
            total_fallback += st_chunk["fallback"]
            total_fast_skipped += st_chunk["fast_skipped"]
            total_cached += st_chunk["cached_hits"]
            for it in m_chunk:
                all_matched_by_id[it["id"]] = it

            done_cnt = min((c_idx + 1) * chunk_size, len(src_list))
            log_fn(
                f"  ✅ [{src_label}] 청크 {c_idx + 1}/{total_chunks} 완료 ({done_cnt}/{len(src_list)}건 처리 | "
                f"AI분석 {total_ai_ok} · 고속제외 {total_fast_skipped} · 폴백 {total_fallback} | "
                f"누적 엄선 {len(all_matched_by_id)}건)"
            )

    items = list(all_matched_by_id.values())
    items.sort(
        key=lambda x: (
            0 if x.get("status") == "접수중" else 1,
            -(x.get("year") or 0),
            -(x.get("month") or 0),
            -(1 if x.get("posted_date") else 0),
            x.get("distance_rank", 9),
        )
    )

    alio_matched = sum(1 for x in items if (x.get("source") or "잡알리오") == "잡알리오")
    cleaneye_matched = len(items) - alio_matched

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "model": config.OPENCODE_MODEL if ai_enabled else "rule-based",
        "years": years,
        "area_scope": "수도권(고양·서울·경기·재택) · 잡알리오+클린아이(지방공기업)",
        "sources": {"잡알리오": alio_matched, "클린아이(지방공기업)": cleaneye_matched},
        "total_scanned": total_valid_scanned,
        "total_matched": len(items),
        "elapsed_sec": round(time.time() - t0, 1),
        "items": items,
    }

    config.INTERN_ARCHIVE_JSON_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    bundle_js = (
        "// Auto-generated by intern_archive.py for offline file:// viewing\n"
        f"window.__INTERN_ARCHIVE__ = {json.dumps(payload, ensure_ascii=False)};\n"
    )
    config.INTERN_ARCHIVE_BUNDLE_PATH.write_text(bundle_js, encoding="utf-8")

    log_fn(
        f"✅ {years}년치 장애인제한경쟁 청년체험형 인턴 아카이브 저장 완료: "
        f"{len(items)}건 (잡알리오 {alio_matched}건 + 클린아이 지방공기업 {cleaneye_matched}건 | "
        f"AI {total_ai_ok}건 / 고속제외 {total_fast_skipped}건 / 캐시 {total_cached}건, {payload['elapsed_sec']}초)"
    )
    return payload
