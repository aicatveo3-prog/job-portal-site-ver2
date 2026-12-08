from __future__ import annotations

from datetime import date, timedelta
import re
from typing import Dict, List, Tuple

from collector.attachments import (
    MAX_FILE_BYTES,
    _score_attachment_for_reading,
    extract_text_from_bytes,
)
from collector.base import (
    RawJob,
    clean_text,
    extract_readable_text,
    is_excluded_role,
    is_in_target_area,
    is_likely_non_disabled_staff_job,
    make_http_client,
    polite_sleep,
)

LIST_URL = "https://job.cleaneye.go.kr/user/selectYpRecruitment.do"
DETAIL_URL = "https://job.cleaneye.go.kr/user/ypCareersData.do"
CODE_URL = "https://job.cleaneye.go.kr/common/selectAdminCode.do"
DOWNLOAD_URL = "https://job.cleaneye.go.kr/file/FileDownload.do"

# 고양시 주요 지방공기업·출자출연기관 (우대사항 미체크 공고까지 확실히 포착)
GOYANG_LOCAL_AGENCIES = (
    "킨텍스",
    "고양도시관리공사",
    "고양문화재단",
    "고양산업진흥원",
    "고양시정연구원",
)


def _load_code_maps(client) -> Dict[str, Dict[str, str]]:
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
            r = client.post(CODE_URL, data={"gubun": "2", "dtlCd": dtl}, timeout=10.0)
            if r.status_code == 200:
                rows = r.json().get("data", []) or []
                maps[key] = {str(x.get("code", "")): str(x.get("codenm", "")) for x in rows}
            else:
                maps[key] = {}
        except Exception:
            maps[key] = {}
    return maps


def _decode_js_var(html: str, var_name: str, cmap: Dict[str, str]) -> str:
    m = re.search(rf"var\s+{re.escape(var_name)}\s*=\s*'([^']*)'", html)
    if not m:
        return ""
    raw_val = m.group(1).strip()
    if not raw_val:
        return ""
    parts = [cmap.get(code.strip(), code.strip()) for code in raw_val.split("|") if code.strip()]
    return ", ".join(p for p in parts if p)


def _is_non_posting_notice(title: str) -> bool:
    return bool(
        re.search(
            r"합격자\s*(?:발표|공고|안내)|면접\s*(?:전형|대상자)\s*안내|서류\s*전형\s*합격|임용\s*후보자\s*등록|노동이사\s*후보",
            title or "",
        )
    )


def _priority_key(row: dict) -> Tuple[int, int, int, str]:
    """수집 한도(limit) 내에서 접수중·장애인전형·고양/인접 공고를 최우선으로 정렬."""
    status = str(row.get("status") or "")
    is_active = 0 if status in ("709001", "709002") else 1
    title = row.get("title", "")
    company = row.get("company", "")
    explicit_disabled = 0 if any(k in title for k in ("장애", "사회형평", "제한경쟁")) else 1
    is_goyang_or_intern = 0 if (
        any(k in f"{company} {title}" for k in ("고양", "킨텍스", "일산", "파주", "김포", "인턴", "체험형"))
    ) else 1
    pub_date = row.get("posted_raw") or ""
    # 최신 등록일 우선 (내림차순 효과를 위해 문자열 보수 대신 역정렬 키는 별도 처리)
    return (is_active, explicit_disabled, is_goyang_or_intern, pub_date)


def collect(limit: int = 50) -> List[RawJob]:
    """행정안전부 클린아이 잡플러스(지방공기업·출자출연기관) 서울·경기 장애인/인턴 채용공고 일일 수집."""
    results: List[RawJob] = []
    seen_ids: set[str] = set()
    candidates: List[dict] = []

    today = date.today()
    pub_start = (today - timedelta(days=92)).strftime("%Y-%m-%d")
    pub_end = (today + timedelta(days=120)).strftime("%Y-%m-%d")

    with make_http_client() as client:
        code_maps = _load_code_maps(client)
        sido_map = code_maps.get("sido", {})
        job_type_map = code_maps.get("jobType", {})

        def _query_pages(base_data: dict, max_pages: int = 6, tag: str = "") -> None:
            for page in range(1, max_pages + 1):
                try:
                    resp = client.post(
                        LIST_URL,
                        data={**base_data, "pageIndex": str(page)},
                        timeout=15.0,
                    )
                    if resp.status_code != 200:
                        break
                    payload = resp.json()
                except Exception:
                    break

                rows = payload.get("list") or []
                if not rows:
                    break

                for row in rows:
                    empyear = str(row.get("empyear") or today.year).strip()
                    yp_ent_id = str(row.get("ypEntId") or "").strip()
                    ent_seq = str(row.get("entSeq") or "").strip()
                    if not yp_ent_id or not ent_seq:
                        continue
                    ext_id = f"{empyear}_{yp_ent_id}_{ent_seq}"
                    if ext_id in seen_ids:
                        continue

                    title = clean_text(str(row.get("entTitle") or ""))
                    company = clean_text(str(row.get("entName") or ""))
                    if not title or _is_non_posting_notice(title):
                        continue
                    if is_excluded_role(title) or is_likely_non_disabled_staff_job(title):
                        continue

                    # 일반전형·보훈제한경쟁만 명시된 공고는 장애인 키워드가 없으면 제외
                    if any(k in title for k in ("일반전형", "보훈제한경쟁", "보훈 제한경쟁", "국가유공자 제한")) and not any(
                        k in title for k in ("장애", "사회형평")
                    ):
                        continue

                    # 우대사항(701006) 전체 스캔에서는 제목/기관 신호가 약한 일반 공고 폭증 방지
                    if tag == "closed_special" and not any(
                        k in f"{title} {company}"
                        for k in ("장애", "사회형평", "제한경쟁", "인턴", "체험형", "고양", "킨텍스")
                    ):
                        continue

                    seen_ids.add(ext_id)
                    pub_date = str(row.get("pubDate") or "").strip()
                    pub_end_d = str(row.get("pubEndDate") or "").strip()
                    status_cd = str(row.get("status") or "").strip()
                    if re.match(r"^20\d{2}-\d{2}-\d{2}$", pub_end_d):
                        try:
                            y2, m2, d2 = map(int, pub_end_d.split("-"))
                            if date(y2, m2, d2) < today:
                                status_cd = "709003"
                        except ValueError:
                            pass

                    sido_name = sido_map.get(str(row.get("sidoCd") or ""), "")
                    emp_name = job_type_map.get(str(row.get("jobType") or ""), "")
                    candidates.append(
                        {
                            "ext_id": ext_id,
                            "title": title,
                            "company": company,
                            "location_raw": sido_name or "수도권",
                            "emp_raw": emp_name,
                            "posted_raw": pub_date,
                            "deadline_raw": pub_end_d,
                            "status": status_cd,
                            "url": f"{DETAIL_URL}?empyear={empyear}&ypEntId={yp_ent_id}&entSeq={ent_seq}",
                            "from_special_filter": tag in ("active_special", "closed_special"),
                        }
                    )

                total_cnt = int(payload.get("cnt") or 0)
                if page * 10 >= total_cnt or len(rows) < 10:
                    break
                polite_sleep(0.10)

        # 1) 서울·경기 지방공기업 인턴(702005) 최근 3개월 + 진행중 전체 (우대사항 미체크 장애인인턴까지 포착)
        _query_pages(
            {
                "pubDate": pub_start,
                "pubEndDate": pub_end,
                "jobTypeList[]": ["702005"],
                "workPlaceList[]": ["704001", "704009"],
            },
            max_pages=5,
            tag="intern",
        )

        # 2) 고양시 주요 출자·출연기관 (킨텍스·고양도시관리공사 등) 진행중·최근 공고 보장
        for agency in GOYANG_LOCAL_AGENCIES:
            _query_pages(
                {
                    "entName": agency,
                    "pubDate": pub_start,
                    "pubEndDate": pub_end,
                },
                max_pages=2,
                tag="goyang_agency",
            )

        # 3) 서울·경기 장애인 우대/전형(701006) 모집중(709001) + 모집예정(709002)
        for st_code in ("709001", "709002"):
            _query_pages(
                {
                    "pubDate": pub_start,
                    "pubEndDate": pub_end,
                    "specialItemList[]": ["701006"],
                    "workPlaceList[]": ["704001", "704009"],
                    "status": st_code,
                },
                max_pages=5,
                tag="active_special",
            )

        # 4) 서울·경기 장애인 우대/전형(701006) 최근 마감(709003) 중 핵심 공고
        _query_pages(
            {
                "pubDate": pub_start,
                "pubEndDate": pub_end,
                "specialItemList[]": ["701006"],
                "workPlaceList[]": ["704001", "704009"],
                "status": "709003",
            },
            max_pages=5,
            tag="closed_special",
        )

        # 우선순위 정렬: 접수중 → 제목에 장애인/제한경쟁/사회형평 → 고양/인턴 → 최신순
        candidates.sort(
            key=lambda r: (
                _priority_key(r)[0],
                _priority_key(r)[1],
                _priority_key(r)[2],
            )
        )

        for cand in candidates:
            if len(results) >= limit:
                break

            detail_url = cand["url"]
            title = cand["title"]
            company = cand["company"]
            status_tag = "진행중" if cand["status"] in ("709001", "709002") else "마감공고"
            location_raw = cand["location_raw"]
            emp_raw = cand["emp_raw"]
            salary_raw = ""
            raw_text = (
                f"[클린아이 잡플러스 지방공기업 공고 ({status_tag})]\n"
                f"기관명: {company}\n제목: {title}\n근무지: {location_raw}\n"
                f"고용형태: {emp_raw}\n마감일: {cand['deadline_raw']}"
            )
            attachments: List[dict] = []
            att_read = False

            try:
                polite_sleep(0.18)
                dr = client.get(detail_url, timeout=15.0)
                if dr.status_code == 200:
                    html = dr.text
                    ent_recruit = _decode_js_var(html, "entRecruit", code_maps.get("entRecruit", {}))
                    employ_gb = _decode_js_var(html, "employGb", code_maps.get("employGb", {}))
                    job_type = _decode_js_var(html, "jobType", code_maps.get("jobType", {}))
                    yearincome = _decode_js_var(html, "yearincome", code_maps.get("yearincome", {}))
                    office_hours = _decode_js_var(html, "officeHours", code_maps.get("officeHours", {}))
                    work_place = _decode_js_var(html, "workPlace", code_maps.get("workPlace", {}))
                    special_item = _decode_js_var(html, "specialItem", code_maps.get("specialItem", {}))

                    if work_place:
                        location_raw = work_place
                    if job_type:
                        emp_raw = job_type
                    if yearincome:
                        salary_raw = yearincome

                    meta_header = (
                        f"[클린아이 잡플러스 지방공기업 공고 ({status_tag})]\n"
                        f"기관명: {company}\n제목: {title}\n"
                        f"모집분야: {ent_recruit or '-'} / 채용구분: {employ_gb or '-'} / 고용형태: {emp_raw or '-'}\n"
                        f"근무지: {location_raw} / 근무시간: {office_hours or '-'} / 보수: {yearincome or '-'}\n"
                        f"우대사항: {special_item or '-'} / 접수기간: {cand['posted_raw']} ~ {cand['deadline_raw']}\n"
                    )
                    page_txt = extract_readable_text(html, max_chars=2600)
                    raw_text = f"{meta_header}\n{page_txt}"

                    # fn_FileDown 첨부 공고문(PDF/HWP/HWPX) 최대 1건 본문 추출
                    file_calls = re.findall(
                        r"fn_FileDown\(\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']+)'",
                        html,
                    )
                    scored_files = []
                    for up_fn, orig_fn, fpath in file_calls:
                        clean_fn = clean_text(orig_fn)
                        attachments.append({"name": clean_fn[:120], "url": detail_url})
                        scored_files.append((_score_attachment_for_reading(clean_fn), up_fn, clean_fn, fpath))

                    scored_files.sort(key=lambda x: x[0], reverse=True)
                    for score, up_fn, orig_fn, fpath in scored_files[:2]:
                        if score <= -8 and "공고" not in orig_fn:
                            continue
                        try:
                            polite_sleep(0.18)
                            with client.stream(
                                "POST",
                                DOWNLOAD_URL,
                                data={
                                    "UPLOAD_FILENAME": up_fn,
                                    "ORIGINAL_FILENAME": orig_fn,
                                    "FILE_PATH": fpath,
                                },
                                headers={"Referer": detail_url},
                                timeout=10.0,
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
                                    bytes(buf), filename=orig_fn, content_type=ct, max_chars=3000
                                )
                                if len(att_txt) >= 60:
                                    raw_text = f"{raw_text}\n\n[첨부 공고문: {orig_fn}]\n{att_txt}"
                                    att_read = True
                                    break
                        except Exception:
                            continue
            except Exception:
                pass

            # 상세 본문 기준 장애인 채용/우대/제한경쟁 관련성 확인 (일반 무관 공고 제외)
            if not any(k in f"{title} {raw_text}" for k in ("장애", "사회형평")):
                continue
            if not is_in_target_area(location_raw, title, raw_text):
                continue
            if is_likely_non_disabled_staff_job(title, raw_text):
                continue

            results.append(
                RawJob(
                    source_id="cleaneye",
                    source_name="클린아이(지방공기업)",
                    external_id=cand["ext_id"],
                    title=title,
                    company=company,
                    location_raw=location_raw,
                    salary_raw=salary_raw,
                    employment_raw=emp_raw,
                    deadline_raw=cand["deadline_raw"],
                    posted_raw=cand["posted_raw"],
                    url=detail_url,
                    raw_text=raw_text,
                    attachments=attachments[:4],
                    attachment_read=att_read,
                )
            )

    return results
