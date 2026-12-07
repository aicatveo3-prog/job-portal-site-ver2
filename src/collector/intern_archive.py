from __future__ import annotations

import json
import os
import re
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional, Tuple
from urllib.parse import urljoin

from bs4 import BeautifulSoup

import config
from collector.ai_enricher import _extract_json_array, _find_opencode_bin
from collector.attachments import collect_and_read_attachments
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


def _build_half_year_windows(years: int = 3) -> List[Tuple[str, str]]:
    """최근 N년을 6개월 단위(최신순)로 분할한 (s_date, e_date) 목록 반환."""
    today = date.today()
    start_year = today.year - max(1, years) + 1
    windows: List[Tuple[str, str]] = []
    for yr in range(today.year, start_year - 1, -1):
        # 하반기 (7/1 ~ 12/31 또는 오늘)
        h2_start = date(yr, 7, 1)
        h2_end = min(date(yr, 12, 31), today)
        if h2_start <= today:
            windows.append((h2_start.strftime("%Y.%m.%d"), h2_end.strftime("%Y.%m.%d")))
        # 상반기 (1/1 ~ 6/30 또는 오늘)
        h1_start = date(yr, 1, 1)
        h1_end = min(date(yr, 6, 30), today)
        if h1_start <= today:
            windows.append((h1_start.strftime("%Y.%m.%d"), h1_end.strftime("%Y.%m.%d")))
    return windows


def _is_list_intern_candidate(title: str, emp_raw: str) -> bool:
    """목록 단계에서 청년/체험형 인턴 후보만 빠르게 선별 (상세 페이지 요청 95% 절감)."""
    t = title or ""
    e = emp_raw or ""
    combined = f"{t} {e}"
    if "인턴" not in combined and "체험형" not in combined:
        return False
    # 순수 채용형/채용연계형 인턴은 목록 단계에서 제외 (체험형과 병기된 공고는 통과)
    if ("채용형" in e or "채용형 인턴" in t or "채용연계" in t) and "체험형" not in combined:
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


def collect_alio_intern_candidates(
    years: int = 3,
    max_pages_per_window: int = 45,
    log_fn: Callable[[str], None] = print,
) -> List[dict]:
    """잡알리오에서 최근 N년치 수도권(고양·서울·경기·재택/전국) 청년체험형 인턴 후보 + 첨부 공고문 수집."""
    windows = _build_half_year_windows(years=years)
    candidates: List[dict] = []
    seen_ids: set[str] = set()

    log_fn(f"=== 잡알리오 최근 {years}년치 수도권 청년체험형 인턴 후보 스캔 시작 ({len(windows)}개 구간) ===")

    with make_http_client() as client:
        for w_idx, (s_date, e_date) in enumerate(windows, 1):
            # 최신 구간은 진행중(2)+마감(3) 모두, 과거 구간은 마감(3)만 스캔
            ing_codes = ("2", "3") if w_idx <= 2 else ("3",)
            w_found = 0
            for ing_code in ing_codes:
                prev_page_sig: Tuple[str, ...] = ()
                for page in range(1, max_pages_per_window + 1):
                    try:
                        resp = client.get(
                            LIST_URL,
                            params={
                                "s_type": "all",
                                "search_word": "장애인",
                                "s_date": s_date,
                                "e_date": e_date,
                                "ing": ing_code,
                                "pageNo": str(page),
                            },
                        )
                        if resp.status_code != 200:
                            break
                    except Exception as e:
                        log_fn(f"  ⚠️ 목록 요청 실패 ({s_date}~{e_date} p.{page}): {e}")
                        break

                    soup = BeautifulSoup(resp.text, "lxml")
                    rows = soup.select("table tbody tr")
                    page_ids: List[str] = []
                    page_candidates: List[dict] = []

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

                        if not _is_list_intern_candidate(title, emp_raw):
                            continue
                        if not is_in_target_area(location_raw, title):
                            continue

                        seen_ids.add(idx)
                        page_candidates.append(
                            {
                                "idx": idx,
                                "title": title,
                                "company": company,
                                "location_raw": location_raw,
                                "emp_raw": emp_raw,
                                "posted_raw": posted_raw,
                                "deadline_raw": deadline_raw,
                                "ing_code": ing_code,
                                "url": urljoin("https://job.alio.go.kr/", href),
                            }
                        )

                    if not page_ids:
                        break
                    cur_sig = tuple(page_ids)
                    if cur_sig == prev_page_sig:
                        break
                    prev_page_sig = cur_sig

                    # 선별된 인턴 후보에 대해서만 상세 페이지 + 첨부 공고문(PDF/HWP/HWPX) 수집
                    for cand in page_candidates:
                        detail_text = (
                            f"기관명: {cand['company']}\n제목: {cand['title']}\n"
                            f"근무지: {cand['location_raw']}\n고용형태: {cand['emp_raw']}\n"
                            f"등록일: {cand['posted_raw']}\n마감일: {cand['deadline_raw']}"
                        )
                        attachments: List[dict] = []
                        att_read = False
                        try:
                            polite_sleep(0.22)
                            dr = client.get(cand["url"])
                            if dr.status_code == 200:
                                detail_text = extract_readable_text(dr.text, max_chars=3600)
                                attachments, att_txt = collect_and_read_attachments(
                                    client, dr.text, cand["url"], max_read=2, max_total_chars=4200
                                )
                                if att_txt:
                                    detail_text = f"{detail_text}\n\n{att_txt}"
                                    att_read = True
                        except Exception:
                            pass

                        # 상세 본문 기준 수도권(고양·서울·경기·재택/전국) 재확인
                        if not is_in_target_area(cand["location_raw"], cand["title"], detail_text):
                            continue

                        cand["raw_text"] = detail_text
                        cand["attachments"] = attachments
                        cand["attachment_read"] = att_read
                        candidates.append(cand)
                        w_found += 1

                    polite_sleep(0.15)

            log_fn(f"  [{w_idx}/{len(windows)}] {s_date} ~ {e_date}: 수도권 인턴 후보 {w_found}건 확보 (누적 {len(candidates)}건)")

    return candidates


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

    return {
        "id": f"alio_intern_{cand['idx']}",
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
                "text": (c.get("raw_text") or "")[: (6200 if c.get("attachment_read") else 3400)],
            }
        )

    instructions = (
        "너는 한국 공공기관 장애인 채용 및 청년체험형 인턴 전문 분석가다. "
        "아래 잡알리오 공고 원문(첨부 공고문 포함)을 정밀하게 읽고, 각 항목을 아래 스키마의 순수 JSON 배열(Array)로만 출력하라. "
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
    batch_size: int = 4,
    log_fn: Callable[[str], None] = print,
) -> Tuple[List[dict], dict]:
    """후보 공고들을 DeepSeek 4.1로 심층 분석하고 캐시에 저장."""
    cache = _load_archive_cache()
    results_map: Dict[str, dict] = {}
    to_process: List[Tuple[str, dict]] = []
    cached_hits = 0

    for cand in candidates:
        key = f"v1_{cand['idx']}_{stable_hash((cand.get('raw_text') or '')[:400])}"
        if key in cache:
            item = dict(cache[key])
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
        else:
            to_process.append((key, cand))

    log_fn(f"DeepSeek 4.1 심층 분석 대상: 신규 {len(to_process)}건 (캐시 재사용 {cached_hits}건)")

    ai_ok = 0
    fallback_cnt = 0

    if use_ai and to_process:
        batches = [to_process[i : i + batch_size] for i in range(0, len(to_process), batch_size)]

        def _run_batch(b_idx: int, chunk: List[Tuple[str, dict]]):
            raw_list = [c for _, c in chunk]
            parsed = _call_deepseek_intern_batch(raw_list)
            return b_idx, chunk, parsed

        with ThreadPoolExecutor(max_workers=3) as pool:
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
        "ai_ok": ai_ok,
        "fallback": fallback_cnt,
        "matched_count": len(matched),
    }
    return matched, stats


def run_intern_archive_collection(
    years: int = 3,
    use_ai: Optional[bool] = None,
    log_fn: Callable[[str], None] = print,
) -> dict:
    t0 = time.time()
    ai_enabled = config.ENABLE_AI if use_ai is None else use_ai
    candidates = collect_alio_intern_candidates(years=years, log_fn=log_fn)
    items, stats = analyze_intern_candidates_with_deepseek(
        candidates, use_ai=ai_enabled, batch_size=4, log_fn=log_fn
    )

    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "model": config.OPENCODE_MODEL if ai_enabled else "rule-based",
        "years": years,
        "area_scope": "수도권(고양·서울·경기·재택)",
        "total_scanned": stats["total_candidates"],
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
        f"✅ 3년치 장애인제한경쟁 청년체험형 인턴 아카이브 저장 완료: "
        f"{len(items)}건 (전체 후보 {stats['total_candidates']}건 중 엄선, {payload['elapsed_sec']}초)"
    )
    return payload
