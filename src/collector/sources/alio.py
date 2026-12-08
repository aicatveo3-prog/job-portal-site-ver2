from __future__ import annotations

from datetime import date, timedelta
import re
from typing import List, Tuple
from urllib.parse import urljoin
from bs4 import BeautifulSoup

from collector.attachments import collect_and_read_attachments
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

LIST_URL = "https://job.alio.go.kr/recruit.do"


def collect(limit: int = 50) -> List[RawJob]:
    """잡알리오 공식 검색 파라미터(keyword, search_type, location, pageSet=50)로 수도권·재택 장애인 공고 수집."""
    results: List[RawJob] = []
    seen_ids: set[str] = set()
    today = date.today()
    s_date = (today - timedelta(days=92)).strftime("%Y.%m.%d")
    e_date = today.strftime("%Y.%m.%d")

    # 고순도 우선 쿼리 순서: 제목[장애] → 제목[사회형평] → 응시자격[장애] → 전국[재택]
    query_specs = [
        ("title", "장애", ("R3010", "R3017"), True),
        ("title", "사회형평", ("R3010", "R3017"), True),
        ("elig", "장애", ("R3010", "R3017"), True),
        ("", "재택", (), False),
    ]

    with make_http_client() as client:
        # ing=2(진행중) 전체를 먼저 수집하고, 여유 한도 내에서 ing=3(지난 3개월 마감) 수집
        for ing_code in ("2", "3"):
            if len(results) >= limit:
                break
            for stype, kw, loc_codes, is_metro_q in query_specs:
                if len(results) >= limit:
                    break
                prev_sig: Tuple[str, ...] = ()
                max_pages = 3 if ing_code == "2" else 2
                for page in range(1, max_pages + 1):
                    if len(results) >= limit:
                        break
                    params: List[Tuple[str, str]] = [
                        ("search_type", stype),
                        ("keyword", kw),
                        ("s_date", s_date),
                        ("e_date", e_date),
                        ("ing", ing_code),
                        ("pageSet", "50"),
                        ("pageNo", str(page)),
                    ]
                    for lc in loc_codes:
                        params.append(("location", lc))

                    resp = client.get(LIST_URL, params=params)
                    resp.raise_for_status()
                    soup = BeautifulSoup(resp.text, "lxml")

                    page_ids: List[str] = []
                    for tr in soup.select("table tbody tr"):
                        if len(results) >= limit:
                            break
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

                        if is_excluded_role(title) or is_likely_non_disabled_staff_job(title):
                            continue
                        if any(k in title for k in ("전공의", "수련의", "레지던트", "치과의사", "한의사")) and "장애" not in title:
                            continue
                        if not is_metro_q and not is_in_target_area(location_raw, title):
                            continue

                        seen_ids.add(idx)
                        detail_url = urljoin("https://job.alio.go.kr/", href)
                        raw_text = (
                            f"기관명: {company}\n제목: {title}\n근무지: {location_raw}\n"
                            f"고용형태: {emp_raw}\n마감: {deadline_raw}"
                        )
                        attachments: List[dict] = []
                        att_read = False
                        try:
                            polite_sleep(0.20)
                            dr = client.get(detail_url)
                            if dr.status_code == 200:
                                raw_text = extract_readable_text(dr.text, max_chars=3000)
                                attachments, att_txt = collect_and_read_attachments(
                                    client, dr.text, detail_url, max_read=2, max_total_chars=3200
                                )
                                if att_txt:
                                    raw_text = f"{raw_text}\n\n{att_txt}"
                                    att_read = True
                        except Exception:
                            pass

                        # 전국 재택 검색 유입 건은 실제로 장애인·사회형평 언급이 있는 공고만 채택
                        if not is_metro_q and not any(k in f"{title} {raw_text}" for k in ("장애", "사회형평")):
                            continue
                        if not is_metro_q and not is_in_target_area(location_raw, title, raw_text):
                            continue
                        if is_likely_non_disabled_staff_job(title, raw_text):
                            continue

                        status_tag = "진행중" if ing_code == "2" else "마감공고"
                        raw_text = f"[잡알리오 공공기관 공고 ({status_tag})]\n{raw_text}"
                        results.append(
                            RawJob(
                                source_id="alio",
                                source_name="잡알리오",
                                external_id=idx,
                                title=title,
                                company=company,
                                location_raw=location_raw,
                                employment_raw=emp_raw,
                                deadline_raw=deadline_raw,
                                posted_raw=posted_raw,
                                url=detail_url,
                                raw_text=raw_text,
                                attachments=attachments,
                                attachment_read=att_read,
                            )
                        )

                    if not page_ids:
                        break
                    cur_sig = tuple(page_ids)
                    if cur_sig == prev_sig or len(page_ids) < 50:
                        break
                    prev_sig = cur_sig

    return results
