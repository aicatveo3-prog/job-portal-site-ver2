from __future__ import annotations

from datetime import date, timedelta
import re
from typing import Dict, List, Tuple
from bs4 import BeautifulSoup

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

LIST_URL = "https://www.gojobs.go.kr/apmList.do"
INIT_URL = "https://www.gojobs.go.kr/apmList.do?menuNo=401&mngr=N"
DETAIL_URL = "https://www.gojobs.go.kr/apmView.do"
DOWNLOAD_URL = "https://www.gojobs.go.kr/downFile.do"

# 목록 단계에서 명백한 비수도권 지방기관을 빠르게 걸러내기 위한 힌트 (서울·경기·고양·수도권·전국 언급 시 통과)
NON_METRO_LIST_HINTS = (
    "부산", "대구", "광주광역시", "광주지방", "대전", "울산", "세종",
    "강원", "충북", "충청북", "충남", "충청남", "전북", "전라북", "전남", "전라남",
    "경북", "경상북", "경남", "경상남", "제주",
    "창원", "진주", "여수", "목포", "순천", "포항", "구미", "안동", "경주",
    "청주", "충주", "천안", "아산", "전주", "익산", "군산", "춘천", "원주", "강릉", "속초",
)
METRO_LIST_HINTS = (
    "서울", "경기", "고양", "일산", "파주", "김포", "양주", "의정부", "수원", "성남",
    "용인", "부천", "안산", "안양", "남양주", "화성", "평택", "시흥", "광명", "구리",
    "하남", "과천", "수도권", "전국", "재택",
)


def _is_non_posting_notice(title: str) -> bool:
    return bool(
        re.search(
            r"합격자\s*(?:발표|공고|안내)|최종\s*합격|서류\s*(?:전형\s*)?합격|면접\s*(?:시험|전형|대상자)\s*(?:안내|공고|일정)|"
            r"임용\s*후보자\s*등록|채용\s*취소|공고\s*취소",
            title or "",
        )
    )


def _is_obviously_non_metro_list(company: str, title: str) -> bool:
    hay = f"{company} {title}"
    if any(k in hay for k in METRO_LIST_HINTS):
        return False
    return any(k in hay for k in NON_METRO_LIST_HINTS)


def _extract_detail_fields(soup: BeautifulSoup) -> Dict[str, str]:
    """나라일터 상세 테이블에서 th/td 매핑 추출."""
    fields: Dict[str, str] = {}
    for tr in soup.select("table tr"):
        ths = tr.find_all("th")
        tds = tr.find_all("td")
        for th, td in zip(ths, tds):
            k = clean_text(th.get_text(" ", strip=True))
            v = clean_text(td.get_text(" ", strip=True))
            if k and v and k not in fields:
                fields[k] = v
    return fields


def collect(limit: int = 50) -> List[RawJob]:
    """인사혁신처 나라일터(중앙부처·국립기관·교육청·지자체) 수도권·재택 장애인 채용공고 일일 수집."""
    results: List[RawJob] = []
    seen_ids: set[str] = set()
    candidates: List[dict] = []

    today = date.today()
    s_date = (today - timedelta(days=92)).strftime("%Y-%m-%d")
    e_date = today.strftime("%Y-%m-%d")

    base_form = {
        "menuNo": "401",
        "searchJobsecode": "020",
        "prgl": "apmList",
        "empmnsn": "0",
        "listViewYn": "Y",
        "searchDetail": "",
        "searchEmpmnsecode": "",
        "searchInsttsecode": "",
        "searchSelectninsttnm": "",
        "searchKeyword": "",
        "detailKeyword": "",
        "searchType": "",
        "serachAreaClassCd": "00000",
        "searchWorkareacode": "",
        "areanm": "전국",
        "searchWorkareaname": "전체",
        "searchOrdr": "",
        "searchSdate": s_date,
        "searchEdate": e_date,
    }

    # 1) 공식 '장애인 채용(구분모집)' 체크박스 최우선, 2) 키워드 '장애인' 보완
    query_specs = [
        ("dspsn_emp", {"dspsnEmpYn": "Y"}, 8),
        ("kw_disabled", {"searchKeyword": "장애인"}, 6),
    ]

    with make_http_client() as client:
        # 세션 쿠키 확보
        try:
            client.get(INIT_URL, timeout=15.0)
        except Exception:
            pass

        for tag, extra, max_pages in query_specs:
            prev_sig: Tuple[str, ...] = ()
            for page in range(1, max_pages + 1):
                try:
                    resp = client.post(
                        LIST_URL,
                        data={**base_form, **extra, "pageIndex": str(page)},
                        timeout=15.0,
                    )
                    if resp.status_code != 200:
                        break
                except Exception:
                    break

                soup = BeautifulSoup(resp.text, "lxml")
                page_ids: List[str] = []

                for tr in soup.select("table tbody tr"):
                    a = tr.find("a", href=re.compile(r"fn_apmView"))
                    if not a:
                        continue
                    m = re.search(r"fn_apmView\(\s*'([^']+)'\s*,\s*'([^']+)'\s*\)", a["href"])
                    if not m:
                        continue
                    jobsecode, empmnsn = m.group(1), m.group(2)
                    page_ids.append(empmnsn)
                    if empmnsn in seen_ids:
                        continue

                    tds = [clean_text(td.get_text(" ", strip=True)) for td in tr.find_all("td")]
                    # [번호, 공고명, 기관명, 등록일, 마감일, 조회수]
                    title = clean_text(a.get_text(" ", strip=True)) or (tds[1] if len(tds) > 1 else "")
                    company = tds[2] if len(tds) > 2 else ""
                    posted_raw = tds[3] if len(tds) > 3 else ""
                    deadline_raw = tds[4] if len(tds) > 4 else ""

                    if not title or _is_non_posting_notice(title):
                        continue
                    if is_excluded_role(title) or is_likely_non_disabled_staff_job(title):
                        continue
                    if any(k in title for k in ("전공의", "수련의", "레지던트", "치과의사", "한의사", "예진의사")) and "장애" not in title:
                        continue
                    if _is_obviously_non_metro_list(company, title):
                        continue

                    seen_ids.add(empmnsn)
                    is_closed = False
                    if re.match(r"^20\d{2}-\d{2}-\d{2}$", deadline_raw):
                        try:
                            y2, m2, d2 = map(int, deadline_raw.split("-"))
                            if date(y2, m2, d2) < today:
                                is_closed = True
                        except ValueError:
                            pass

                    candidates.append(
                        {
                            "empmnsn": empmnsn,
                            "jobsecode": jobsecode,
                            "title": title,
                            "company": company,
                            "posted_raw": posted_raw,
                            "deadline_raw": deadline_raw,
                            "is_closed": is_closed,
                            "is_dspsn_emp": tag == "dspsn_emp",
                            "url": f"{DETAIL_URL}?empmnsn={empmnsn}&searchJobsecode={jobsecode}&menuNo=401",
                        }
                    )

                if not page_ids:
                    break
                cur_sig = tuple(page_ids)
                if cur_sig == prev_sig or len(page_ids) < 10:
                    break
                prev_sig = cur_sig
                polite_sleep(0.12)

        # 우선순위 정렬: 접수중 우선 → 장애인구분모집 체크 우선 → 제목에 장애인/인턴 명시 우선
        candidates.sort(
            key=lambda c: (
                1 if c["is_closed"] else 0,
                0 if c["is_dspsn_emp"] else 1,
                0 if any(k in c["title"] for k in ("장애", "인턴", "체험형")) else 1,
            )
        )

        for cand in candidates:
            if len(results) >= limit:
                break

            detail_url = cand["url"]
            title = cand["title"]
            company = cand["company"]
            location_raw = ""
            emp_raw = ""
            posted_raw = cand["posted_raw"]
            deadline_raw = cand["deadline_raw"]
            status_tag = "마감공고" if cand["is_closed"] else "진행중"
            raw_text = (
                f"[나라일터 정부·공공 채용공고 ({status_tag})]\n"
                f"기관명: {company}\n제목: {title}\n등록일: {posted_raw}\n마감일: {deadline_raw}"
            )
            attachments: List[dict] = []
            att_read = False

            try:
                polite_sleep(0.18)
                dr = client.get(detail_url, timeout=15.0)
                if dr.status_code != 200:
                    continue
                html = dr.text
                dsoup = BeautifulSoup(html, "lxml")
                fields = _extract_detail_fields(dsoup)

                if fields.get("공고명"):
                    title = fields["공고명"]
                if fields.get("기관명"):
                    company = fields["기관명"]
                location_raw = fields.get("근무지역", "")
                emp_raw = fields.get("채용직급", "")
                if fields.get("접수마감일"):
                    deadline_raw = fields["접수마감일"]
                dspsn_field = fields.get("장애인 채용 / 우대", "")

                # 상세 페이지의 정확한 근무지역 기준 수도권·재택 필터링 (비수도권 제거)
                if not is_in_target_area(location_raw, f"{company} {title}"):
                    continue

                page_txt = extract_readable_text(html, max_chars=2800)
                meta_header = (
                    f"[나라일터 정부·지자체 채용공고 ({status_tag})]\n"
                    f"기관명: {company}\n공고명: {title}\n"
                    f"근무지역: {location_raw or '상세 참고'} / 채용직급: {emp_raw or '-'}\n"
                    f"장애인 채용/우대: {dspsn_field or ('장애인 채용' if cand['is_dspsn_emp'] else '상세 확인')}\n"
                    f"접수기간: {fields.get('접수시작일', posted_raw)} ~ {deadline_raw}\n"
                )
                raw_text = f"{meta_header}\n{page_txt}"

                # gfn_fileDown('filenm','uuid','saveGbn') 첨부 공고문(PDF/HWP/HWPX) 최대 1건 추출
                file_calls = re.findall(
                    r"gfn_fileDown\(\s*'([^']+)'\s*,\s*'([^']+)'\s*,\s*'([^']*)'\s*\)",
                    html,
                )
                scored_files = []
                for filenm, uuid_val, save_gbn in file_calls:
                    clean_fn = clean_text(filenm)
                    attachments.append({"name": clean_fn[:120], "url": detail_url})
                    scored_files.append((_score_attachment_for_reading(clean_fn), filenm, uuid_val, save_gbn))

                scored_files.sort(key=lambda x: x[0], reverse=True)
                for score, filenm, uuid_val, save_gbn in scored_files[:2]:
                    if score <= -8 and "공고" not in filenm:
                        continue
                    try:
                        polite_sleep(0.18)
                        with client.stream(
                            "POST",
                            DOWNLOAD_URL,
                            data={"filenm": filenm, "uuid": uuid_val, "saveGbn": save_gbn},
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
                                bytes(buf), filename=filenm, content_type=ct, max_chars=3000
                            )
                            if len(att_txt) >= 60:
                                raw_text = f"{raw_text}\n\n[첨부 공고문: {filenm}]\n{att_txt}"
                                att_read = True
                                break
                    except Exception:
                        continue
            except Exception:
                continue

            if not any(k in f"{title} {raw_text}" for k in ("장애", "사회형평")):
                continue
            if not is_in_target_area(location_raw, f"{company} {title}", raw_text):
                continue
            if is_likely_non_disabled_staff_job(title, raw_text):
                continue

            results.append(
                RawJob(
                    source_id="gojobs",
                    source_name="나라일터",
                    external_id=cand["empmnsn"],
                    title=title,
                    company=company,
                    location_raw=location_raw or "수도권",
                    employment_raw=emp_raw,
                    deadline_raw=deadline_raw,
                    posted_raw=posted_raw,
                    url=detail_url,
                    raw_text=raw_text,
                    attachments=attachments[:4],
                    attachment_read=att_read,
                )
            )

    return results
