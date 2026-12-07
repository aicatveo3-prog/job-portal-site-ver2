(() => {
  "use strict";

  let archiveData = null;
  let archiveItems = [];
  let loaded = false;

  const aState = {
    year: "all",       // all | "2026" | "2025" | "2024"
    month: "all",      // all | 1..12
    zone: "all",       // all | goyang_nearby | seoul | gyeonggi | remote
    noWritten: false,
    hasBonus: false,
    onlyOpen: false,
    query: "",
    sort: "latest",    // latest | salary_desc | company_asc
  };

  function esc(str) {
    return String(str || "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function updateTabBadge() {
    const el = document.getElementById("archive-tab-count");
    if (el) el.textContent = String(archiveItems.length);
  }

  async function loadArchiveData() {
    if (loaded) return;
    loaded = true;

    const cacheBust = `?v=${Date.now()}`;
    if (location.protocol !== "file:") {
      try {
        const res = await fetch(`./data/intern_archive.json${cacheBust}`);
        if (res.ok) {
          archiveData = await res.json();
          archiveItems = Array.isArray(archiveData.items) ? archiveData.items : [];
          updateTabBadge();
          return;
        }
      } catch (e) {
        console.warn("intern_archive.json fetch 실패, bundle 폴백:", e);
      }
    }

    if (window.__INTERN_ARCHIVE__ && Array.isArray(window.__INTERN_ARCHIVE__.items)) {
      archiveData = window.__INTERN_ARCHIVE__;
      archiveItems = archiveData.items;
    } else {
      archiveData = { updated_at: "", model: "", years: 5, area_scope: "수도권(고양·서울·경기·재택)", items: [] };
      archiveItems = [];
    }
    updateTabBadge();
  }

  function matchesZone(item, zoneKey) {
    if (zoneKey === "all") return true;
    const dz = item.distance_zone || "";
    if (zoneKey === "goyang_nearby") return dz === "고양시 관내" || dz === "인접 출퇴근";
    if (zoneKey === "seoul") return dz === "서울 기타" || (item.location || "").includes("서울");
    if (zoneKey === "gyeonggi") return dz === "경기 기타" || dz === "고양시 관내" || (item.location || "").includes("경기");
    if (zoneKey === "remote") return Boolean(item.is_remote) || dz === "재택근무" || dz === "전국/기타";
    return true;
  }

  function getFilteredArchive() {
    const q = aState.query.trim().toLowerCase();
    let list = archiveItems.filter((item) => {
      if (aState.year !== "all" && String(item.year) !== String(aState.year)) return false;
      if (aState.month !== "all" && Number(item.month) !== Number(aState.month)) return false;
      if (!matchesZone(item, aState.zone)) return false;
      if (aState.noWritten && item.has_written_test) return false;
      if (aState.hasBonus && !item.has_regular_bonus) return false;
      if (aState.onlyOpen && item.status !== "접수중") return false;
      if (q) {
        const hay = [
          item.company,
          item.title,
          item.location,
          item.duties,
          item.selection_process,
          item.regular_bonus,
          item.preferred_certs,
          item.disability_condition,
          item.work_period,
          ...(item.tips || []),
        ]
          .join(" ")
          .toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    list = [...list];
    if (aState.sort === "salary_desc") {
      list.sort((a, b) => (b.salary_monthly_krw || 0) - (a.salary_monthly_krw || 0));
    } else if (aState.sort === "company_asc") {
      list.sort((a, b) => String(a.company || "").localeCompare(String(b.company || ""), "ko"));
    } else {
      list.sort(
        (a, b) =>
          (a.status === "접수중" ? 0 : 1) - (b.status === "접수중" ? 0 : 1) ||
          (b.year || 0) - (a.year || 0) ||
          (b.month || 0) - (a.month || 0) ||
          (a.distance_rank || 9) - (b.distance_rank || 9)
      );
    }
    return list;
  }

  function exportCsv(list) {
    const headers = [
      "연도", "월", "상태", "기관명", "공고명", "근무지", "생활권",
      "모집인원", "응시·경쟁률", "근무기간", "월 보수", "근무시간",
      "전형절차", "필기시험", "정규직 가점", "장애조건", "연령제한",
      "우대자격증", "담당직무", "마감일", "원문URL"
    ];
    const escapeCsv = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
    const rows = [headers.map(escapeCsv).join(",")];
    list.forEach((it) => {
      rows.push(
        [
          it.year, it.month, it.status, it.company, it.title, it.location, it.distance_zone,
          it.recruit_count, it.competition_info, it.work_period, it.salary_text, it.work_hours,
          it.selection_process, it.has_written_test ? "있음" : "없음", it.regular_bonus,
          it.disability_condition, it.age_limit, it.preferred_certs, it.duties,
          it.deadline, it.url
        ]
          .map(escapeCsv)
          .join(",")
      );
    });
    const blob = new Blob(["\uFEFF" + rows.join("\r\n")], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    const yearsLabel = Number(archiveData?.years) || 5;
    a.download = `장애인제한경쟁_청년체험형인턴_${yearsLabel}년아카이브.csv`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(url);
  }

  function render() {
    const root = document.getElementById("archive-view-section");
    if (!root) return;

    const archiveYears = Number(archiveData?.years) || 5;
    if (!archiveItems.length) {
      root.innerHTML = `
        <div class="archive-empty">
          <div class="archive-empty-icon">🎓</div>
          <h2>아직 ${archiveYears}년치 청년체험형 인턴 아카이브가 수집되지 않았습니다</h2>
          <p>
            프로젝트 폴더 안의 <strong><code>관리도구 &gt; 청년인턴_5년수집.bat</code></strong>을 한 번 더블클릭하시면<br />
            잡알리오 최근 ${archiveYears}년 수도권(고양·서울·경기·재택) 장애인 제한경쟁 청년체험형 인턴 공고와 첨부 공고문을<br />
            <strong>OpenCode DeepSeek 4.1</strong>이 정밀 분석해 이곳에 자동으로 채워줍니다.
          </p>
          <ul class="archive-empty-features">
            <li>📅 기관별 매년 몇 월에 모집하는지 1~12월 채용 캘린더 자동 정리</li>
            <li>✍️ 필기(NCS) 없는 공고만 골라보기 · ⭐ 정규직 전환/공채 가점 비교</li>
            <li>📊 잡알리오 선발·응시인원(경쟁률) · 📥 엑셀(CSV) 다운로드 지원</li>
          </ul>
        </div>
      `;
      return;
    }

    const years = [...new Set(archiveItems.map((i) => String(i.year)).filter(Boolean))].sort((a, b) => Number(b) - Number(a));
    const filtered = getFilteredArchive();

    // KPI 계산
    const noWrittenCnt = archiveItems.filter((i) => !i.has_written_test).length;
    const bonusCnt = archiveItems.filter((i) => i.has_regular_bonus).length;
    const monthCounts = Array.from({ length: 12 }, (_, idx) => {
      const m = idx + 1;
      const cnt = archiveItems.filter((i) => Number(i.month) === m && (aState.year === "all" || String(i.year) === aState.year)).length;
      return { m, cnt };
    });
    const maxMonthCnt = Math.max(1, ...monthCounts.map((x) => x.cnt));
    const peakMonth = [...monthCounts].sort((a, b) => b.cnt - a.cnt)[0];

    root.innerHTML = `
      <div class="archive-header">
        <div>
          <h2 class="archive-title">🎓 장애인제한경쟁 청년체험형 인턴 · ${archiveYears}년 심층 아카이브</h2>
          <p class="archive-sub">
            범위: ${esc(archiveData?.area_scope || "수도권(고양·서울·경기·재택)")} ·
            최근 수집: ${esc(archiveData?.updated_at || "-")} ·
            분석 엔진: ${esc(archiveData?.model || "DeepSeek 4.1")}
          </p>
        </div>
        <button type="button" class="archive-csv-btn" id="archive-csv-btn">📥 현재 목록 엑셀(CSV) 저장 (${filtered.length}건)</button>
      </div>

      <div class="archive-kpi-grid">
        <div class="archive-kpi">
          <span class="archive-kpi-label">총 ${archiveYears}년치 엄선 공고</span>
          <strong class="archive-kpi-val">${archiveItems.length}건</strong>
        </div>
        <div class="archive-kpi">
          <span class="archive-kpi-label">✍️ 필기(NCS) 없음</span>
          <strong class="archive-kpi-val">${noWrittenCnt}건</strong>
        </div>
        <div class="archive-kpi">
          <span class="archive-kpi-label">⭐ 정규직 가점 명시</span>
          <strong class="archive-kpi-val">${bonusCnt}건</strong>
        </div>
        <div class="archive-kpi">
          <span class="archive-kpi-label">📅 최다 모집 시기</span>
          <strong class="archive-kpi-val">${peakMonth && peakMonth.cnt > 0 ? `${peakMonth.m}월 (${peakMonth.cnt}건)` : "-"}</strong>
        </div>
      </div>

      <section class="archive-calendar" aria-label="월별 모집 분포">
        <div class="archive-cal-head">
          <span>📅 월별 채용 캘린더 (클릭하여 해당 월만 보기)</span>
          ${aState.month !== "all" ? '<button type="button" class="archive-clear-month" id="archive-clear-month">전체 월 보기</button>' : ""}
        </div>
        <div class="archive-month-grid">
          ${monthCounts
            .map(({ m, cnt }) => {
              const pct = Math.round((cnt / maxMonthCnt) * 100);
              const active = String(aState.month) === String(m);
              return `
                <button type="button" class="month-pill ${active ? "active" : ""} ${cnt === 0 ? "is-zero" : ""}" data-month="${m}">
                  <span class="month-name">${m}월</span>
                  <span class="month-bar-wrap"><span class="month-bar" style="height:${cnt > 0 ? Math.max(14, pct) : 4}%"></span></span>
                  <strong class="month-cnt">${cnt}</strong>
                </button>
              `;
            })
            .join("")}
        </div>
      </section>

      <section class="archive-filters" aria-label="아카이브 필터">
        <div class="archive-search-row">
          <input type="search" id="archive-search" value="${esc(aState.query)}" placeholder="기관명, 직무, 우대 자격증(컴활·한국사), 전형절차 검색..." autocomplete="off" />
          <select id="archive-sort" aria-label="아카이브 정렬">
            <option value="latest" ${aState.sort === "latest" ? "selected" : ""}>최신 연·월순</option>
            <option value="salary_desc" ${aState.sort === "salary_desc" ? "selected" : ""}>월 보수 높은순</option>
            <option value="company_asc" ${aState.sort === "company_asc" ? "selected" : ""}>기관명 가나다순</option>
          </select>
        </div>

        <div class="filter-row">
          <span class="filter-label">모집 연도</span>
          <div class="chip-group" id="archive-year-chips">
            <button type="button" class="chip ${aState.year === "all" ? "active" : ""}" data-ayear="all">전체 (${archiveYears}년)</button>
            ${years.map((y) => `<button type="button" class="chip ${aState.year === y ? "active" : ""}" data-ayear="${esc(y)}">${esc(y)}년</button>`).join("")}
          </div>
        </div>

        <div class="filter-row">
          <span class="filter-label">수도권 권역</span>
          <div class="chip-group" id="archive-zone-chips">
            <button type="button" class="chip ${aState.zone === "all" ? "active" : ""}" data-azone="all">전체</button>
            <button type="button" class="chip ${aState.zone === "goyang_nearby" ? "active" : ""}" data-azone="goyang_nearby">🟢 고양·인접</button>
            <button type="button" class="chip ${aState.zone === "seoul" ? "active" : ""}" data-azone="seoul">서울</button>
            <button type="button" class="chip ${aState.zone === "gyeonggi" ? "active" : ""}" data-azone="gyeonggi">경기</button>
            <button type="button" class="chip ${aState.zone === "remote" ? "active" : ""}" data-azone="remote">🟣 재택·전국</button>
          </div>
        </div>

        <div class="filter-row">
          <span class="filter-label">핵심 조건</span>
          <div class="chip-group">
            <button type="button" class="chip toggle-chip" id="archive-tog-nowritten" aria-pressed="${aState.noWritten}">✍️ 필기(NCS) 없음만</button>
            <button type="button" class="chip toggle-chip" id="archive-tog-bonus" aria-pressed="${aState.hasBonus}">⭐ 정규직 가점 있음만</button>
            <button type="button" class="chip toggle-chip" id="archive-tog-open" aria-pressed="${aState.onlyOpen}">🟢 현재 접수중만</button>
          </div>
        </div>
      </section>

      <p class="archive-count-line">검색 결과 <strong>${filtered.length}건</strong> (전체 ${archiveItems.length}건)</p>

      <div class="archive-grid" id="archive-card-grid">
        ${
          filtered.length === 0
            ? `<div class="archive-no-match">선택한 조건에 맞는 청년체험형 인턴 공고가 없습니다.</div>`
            : filtered
                .map((it) => {
                  const isOpen = it.status === "접수중";
                  const atts = Array.isArray(it.attachments) ? it.attachments : [];
                  return `
                    <article class="archive-card ${isOpen ? "" : "is-closed-item"}">
                      <div class="card-badges">
                        <span class="badge badge-intern">📅 ${esc(it.year)}년 ${esc(it.month)}월</span>
                        <span class="badge ${isOpen ? "badge-status-open" : "badge-status-closed"}">${isOpen ? "🟢 접수중" : "⛔ 마감"}</span>
                        <span class="badge ${it.has_written_test ? "badge-status-soon" : "badge-sev-any"}">${it.has_written_test ? "📝 필기 있음" : "✍️ 필기 없음"}</span>
                        ${it.has_regular_bonus ? '<span class="badge badge-disabled">⭐ 정규직 가점</span>' : ""}
                        ${it.attachment_read ? '<span class="badge badge-att">📎 공고문 분석</span>' : ""}
                      </div>

                      <div class="archive-card-head">
                        <p class="card-company">${esc(it.company)}</p>
                        <h3 class="archive-card-title">${esc(it.title)}</h3>
                      </div>

                      <div class="archive-specs">
                        <div class="spec-row"><span class="spec-k">👥 모집인원</span><span class="spec-v">${esc(it.recruit_count)}</span></div>
                        <div class="spec-row"><span class="spec-k">📊 응시·경쟁률</span><span class="spec-v">${esc(it.competition_info)}</span></div>
                        <div class="spec-row"><span class="spec-k">🗓️ 근무기간</span><span class="spec-v">${esc(it.work_period)}</span></div>
                        <div class="spec-row"><span class="spec-k">💰 월 보수</span><span class="spec-v">${esc(it.salary_text)}</span></div>
                        <div class="spec-row spec-full"><span class="spec-k">📋 전형절차</span><span class="spec-v">${esc(it.selection_process)}</span></div>
                        <div class="spec-row spec-full"><span class="spec-k">⭐ 정규직 가점</span><span class="spec-v">${esc(it.regular_bonus)}</span></div>
                        <div class="spec-row"><span class="spec-k">♿ 장애조건</span><span class="spec-v">${esc(it.disability_condition)}</span></div>
                        <div class="spec-row"><span class="spec-k">🎂 연령제한</span><span class="spec-v">${esc(it.age_limit)}</span></div>
                        <div class="spec-row spec-full"><span class="spec-k">📜 우대자격증</span><span class="spec-v">${esc(it.preferred_certs)}</span></div>
                        <div class="spec-row spec-full"><span class="spec-k">📍 근무지</span><span class="spec-v">${esc(it.location)} · 마감 ${esc(it.deadline)}</span></div>
                      </div>

                      ${
                        Array.isArray(it.tips) && it.tips.length
                          ? `<ul class="archive-tips">${it.tips.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>`
                          : ""
                      }

                      <div class="archive-card-foot">
                        <div class="archive-atts">
                          ${atts
                            .slice(0, 3)
                            .map(
                              (a) =>
                                `<a href="${esc(a.url)}" target="_blank" rel="noopener noreferrer" class="archive-att-link">📎 ${esc((a.name || "첨부").slice(0, 22))}</a>`
                            )
                            .join("")}
                        </div>
                        <a href="${esc(it.url)}" target="_blank" rel="noopener noreferrer" class="origin-link">잡알리오 원문 ↗</a>
                      </div>
                    </article>
                  `;
                })
                .join("")
        }
      </div>
    `;

    // 이벤트 바인딩
    const csvBtn = document.getElementById("archive-csv-btn");
    if (csvBtn) csvBtn.addEventListener("click", () => exportCsv(filtered));

    const clearMonth = document.getElementById("archive-clear-month");
    if (clearMonth) {
      clearMonth.addEventListener("click", () => {
        aState.month = "all";
        render();
      });
    }

    root.querySelectorAll(".month-pill").forEach((btn) => {
      btn.addEventListener("click", () => {
        const m = btn.dataset.month;
        aState.month = String(aState.month) === String(m) ? "all" : Number(m);
        render();
      });
    });

    root.querySelectorAll("#archive-year-chips .chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        aState.year = btn.dataset.ayear;
        render();
      });
    });

    root.querySelectorAll("#archive-zone-chips .chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        aState.zone = btn.dataset.azone;
        render();
      });
    });

    const togNoW = document.getElementById("archive-tog-nowritten");
    if (togNoW) togNoW.addEventListener("click", () => { aState.noWritten = !aState.noWritten; render(); });
    const togBonus = document.getElementById("archive-tog-bonus");
    if (togBonus) togBonus.addEventListener("click", () => { aState.hasBonus = !aState.hasBonus; render(); });
    const togOpen = document.getElementById("archive-tog-open");
    if (togOpen) togOpen.addEventListener("click", () => { aState.onlyOpen = !aState.onlyOpen; render(); });

    const sortEl = document.getElementById("archive-sort");
    if (sortEl) sortEl.addEventListener("change", (e) => { aState.sort = e.target.value; render(); });

    const searchEl = document.getElementById("archive-search");
    if (searchEl) {
      searchEl.addEventListener("input", (e) => {
        const pos = e.target.selectionStart;
        aState.query = e.target.value;
        render();
        const nextInput = document.getElementById("archive-search");
        if (nextInput) {
          nextInput.focus();
          if (typeof pos === "number") nextInput.setSelectionRange(pos, pos);
        }
      });
    }
  }

  window.InternArchiveView = {
    init: loadArchiveData,
    show: async () => {
      await loadArchiveData();
      render();
    },
  };
})();
