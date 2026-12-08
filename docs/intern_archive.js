(() => {
  "use strict";

  // 공통 스마트 검색 유틸 (메인 목록 + 5년 아카이브 공용)
  // - 쉼표(,) 또는 | 구분: OR 검색 (예: "서울시설공단, 킨텍스")
  // - 띄어쓰기 구분: AND 검색 (예: "고양 사무보조")
  // - 공백/괄호/(주) 무시 + 자주 쓰는 기관 약칭 자동 확장
  const SEARCH_ALIASES = {
    "한전": ["한국전력공사", "한국전력"],
    "코레일": ["한국철도공사", "코레일"],
    "킨텍스": ["킨텍스", "kintex"],
    "kintex": ["킨텍스", "kintex"],
    "코트라": ["대한무역투자진흥공사", "kotra"],
    "kotra": ["대한무역투자진흥공사", "kotra"],
    "산은": ["한국산업은행", "산업은행"],
    "건보": ["국민건강보험공단", "건강보험공단"],
    "근복": ["근로복지공단"],
    "심평원": ["건강보험심사평가원"],
    "서교공": ["서울교통공사"],
    "서시공": ["서울시설공단"],
    "gh": ["경기주택도시공사", "gh"],
    "sh": ["서울주택도시공사", "sh공사"],
    "lh": ["한국토지주택공사", "lh"],
    "폴리텍": ["학교법인한국폴리텍", "폴리텍"],
    "보훈공단": ["한국보훈복지의료공단", "보훈병원"],
    "교통안전공단": ["한국교통안전공단"],
    "장고공": ["한국장애인고용공단"],
    "컴활": ["컴퓨터활용능력", "컴활"],
    "한능검": ["한국사능력검정", "한국사"],
    "nipa": ["정보통신산업진흥원", "nipa"],
  };

  function normSearchText(str) {
    return String(str || "")
      .toLowerCase()
      .replace(/\(주\)|주식회사|\(재\)|재단법인|\(사\)|사단법인/g, " ")
      .replace(/[·•ㆍ\-_/()\[\]{}.,:;'"`~!?]/g, " ")
      .replace(/\s+/g, " ")
      .trim();
  }

  function compactText(str) {
    return normSearchText(str).replace(/\s+/g, "");
  }

  function matchesToken(hayNorm, hayCompact, rawToken) {
    const tNorm = normSearchText(rawToken);
    if (!tNorm) return true;
    const tComp = tNorm.replace(/\s+/g, "");
    const variants = SEARCH_ALIASES[tComp] || SEARCH_ALIASES[tNorm] || [tNorm];
    return variants.some((v) => {
      const vn = normSearchText(v);
      const vc = vn.replace(/\s+/g, "");
      return hayNorm.includes(vn) || (vc.length >= 2 && hayCompact.includes(vc));
    });
  }

  function matchesQuery(haystackRaw, queryRaw) {
    const q = String(queryRaw || "").trim();
    if (!q) return true;
    const hayNorm = normSearchText(haystackRaw);
    const hayCompact = hayNorm.replace(/\s+/g, "");

    // 쉼표(,) 또는 | 로 나눈 그룹 중 하나라도 만족하면 OK (OR)
    const orGroups = q
      .split(/[,|]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!orGroups.length) return true;

    return orGroups.some((group) => {
      // 한 그룹 내 띄어쓰기 단어는 모두 포함되어야 함 (AND)
      const andTokens = group.split(/\s+/).filter(Boolean);
      return andTokens.every((tok) => matchesToken(hayNorm, hayCompact, tok));
    });
  }

  window.SmartJobSearch = {
    matchesQuery,
    normSearchText,
  };

  let archiveData = null;
  let archiveItems = [];
  let loaded = false;

  const aState = {
    year: "all",       // all | "2026" | "2025" | ...
    month: "all",      // all | 1..12
    zone: "all",       // all | goyang_nearby | seoul | gyeonggi | remote
    source: "all",     // all | alio | cleaneye
    noWritten: false,
    hasBonus: false,
    onlyOpen: false,
    query: "",
    sort: "latest",    // latest | salary_desc | company_asc
    chartMode: "line", // line | bar | heatmap
    visibleLimit: 40,  // 카드 초기 렌더링 개수 (1,000건 이상에서도 즉각 반응)
  };

  // 연도별 구분 색상 (최신 연도일수록 선명한 포인트 컬러, 색약 친화 팔레트)
  const YEAR_PALETTE = [
    "#0f4c81", // 최신 연도 (딥 네이비)
    "#0d9488", // -1년 (에메랄드 틸)
    "#d97706", // -2년 (앰버 오렌지)
    "#7c3aed", // -3년 (바이올렛)
    "#64748b", // -4년 (슬레이트)
    "#db2777", // 예비
  ];

  const YEAR_PALETTE_HC = [
    "#ffea00",
    "#4ade80",
    "#38bdf8",
    "#f472b6",
    "#e5e7eb",
    "#fb923c",
  ];

  const ZONE_LABELS = {
    all: "전체 수도권",
    goyang_nearby: "고양·인접",
    seoul: "서울",
    gyeonggi: "경기",
    remote: "재택·전국",
  };

  function isHighContrast() {
    return document.documentElement.getAttribute("data-contrast") === "high";
  }

  function getYearColor(yearStr, yearsDesc) {
    const idx = Math.max(0, yearsDesc.indexOf(String(yearStr)));
    const pal = isHighContrast() ? YEAR_PALETTE_HC : YEAR_PALETTE;
    return pal[idx % pal.length];
  }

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

  function getItemSourceKey(item) {
    const src = item.source || "";
    if (src.includes("클린아이") || String(item.id || "").startsWith("cleaneye_")) return "cleaneye";
    return "alio";
  }

  function buildArchiveHaystack(item) {
    return [
      item.company,
      item.title,
      item.location,
      item.distance_zone,
      item.source,
      item.duties,
      item.selection_process,
      item.regular_bonus,
      item.preferred_certs,
      item.disability_condition,
      item.work_period,
      item.salary_text,
      item.recruit_count,
      ...(item.tips || []),
    ].join(" ");
  }

  function matchesCommonFilters(item) {
    if (aState.source !== "all" && getItemSourceKey(item) !== aState.source) return false;
    if (!matchesZone(item, aState.zone)) return false;
    if (aState.noWritten && item.has_written_test) return false;
    if (aState.hasBonus && !item.has_regular_bonus) return false;
    if (aState.onlyOpen && item.status !== "접수중") return false;
    const q = aState.query.trim();
    if (q) {
      if (!matchesQuery(buildArchiveHaystack(item), q)) return false;
    }
    return true;
  }

  function getFilteredArchive() {
    let list = archiveItems.filter((item) => {
      if (!matchesCommonFilters(item)) return false;
      if (aState.year !== "all" && String(item.year) !== String(aState.year)) return false;
      if (aState.month !== "all" && Number(item.month) !== Number(aState.month)) return false;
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
      "연도", "월", "기관구분", "상태", "기관명", "공고명", "근무지", "생활권",
      "모집인원", "응시·경쟁률", "근무기간", "월 보수", "근무시간",
      "전형절차", "필기시험", "정규직 가점", "장애조건", "연령제한",
      "우대자격증", "담당직무", "마감일", "원문URL"
    ];
    const escapeCsv = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
    const rows = [headers.map(escapeCsv).join(",")];
    list.forEach((it) => {
      const srcLabel = getItemSourceKey(it) === "cleaneye" ? "지방공기업(클린아이)" : "중앙공공기관(잡알리오)";
      rows.push(
        [
          it.year, it.month, srcLabel, it.status, it.company, it.title, it.location, it.distance_zone,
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

  // 정수 눈금 간격 계산 (모든 눈금선이 정확한 정수 값에 일치하도록)
  function niceScale(rawMax) {
    const m = Math.max(1, Number(rawMax) || 1);
    const steps = [1, 2, 5, 10, 20, 25, 50, 100, 200, 500];
    for (const step of steps) {
      const ticks = Math.ceil(m / step);
      if (ticks >= 3 && ticks <= 5) {
        return { maxY: ticks * step, step, ticks };
      }
    }
    const step = Math.ceil(m / 4);
    return { maxY: step * 4, step, ticks: 4 };
  }

  // 좌측: 연도별 총 공고수 막대 그래프 (SVG)
  function buildYearlyBarSvg(yearsAsc, yearsDesc, yearTotals) {
    const W = 360;
    const H = 228;
    const padL = 34;
    const padR = 14;
    const padT = 26;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;
    const rawMax = Math.max(1, ...yearsAsc.map((y) => yearTotals[y] || 0));
    const { maxY, step, ticks } = niceScale(rawMax);

    const gridLines = [];
    for (let i = 0; i <= ticks; i++) {
      const v = i * step;
      const yPos = padT + plotH - (plotH * i) / ticks;
      gridLines.push(`
        <line x1="${padL}" y1="${yPos.toFixed(1)}" x2="${W - padR}" y2="${yPos.toFixed(1)}" class="chart-grid-line" />
        <text x="${padL - 7}" y="${(yPos + 4).toFixed(1)}" text-anchor="end" class="chart-axis-text">${v}</text>
      `);
    }

    const slotW = plotW / Math.max(1, yearsAsc.length);
    const barW = Math.min(38, slotW * 0.56);

    const bars = yearsAsc
      .map((yr, i) => {
        const cnt = yearTotals[yr] || 0;
        const barH = Math.max(cnt > 0 ? 4 : 0, (cnt / maxY) * plotH);
        const cx = padL + slotW * i + slotW / 2;
        const bx = cx - barW / 2;
        const by = padT + plotH - barH;
        const color = getYearColor(yr, yearsDesc);
        const isSel = aState.year === yr;
        const isDim = aState.year !== "all" && !isSel;
        return `
          <g class="chart-year-bar ${isSel ? "is-selected" : ""} ${isDim ? "is-dimmed" : ""}" data-chart-year="${esc(yr)}" tabindex="0" role="button" aria-label="${esc(yr)}년 ${cnt}건 필터">
            <rect x="${(cx - slotW / 2 + 2).toFixed(1)}" y="${padT - 8}" width="${(slotW - 4).toFixed(1)}" height="${plotH + 36}" rx="8" class="chart-hit-area" />
            <rect x="${bx.toFixed(1)}" y="${by.toFixed(1)}" width="${barW.toFixed(1)}" height="${barH.toFixed(1)}" rx="6" fill="${color}" class="chart-bar-rect" />
            <text x="${cx.toFixed(1)}" y="${(by - 7).toFixed(1)}" text-anchor="middle" class="chart-val-text" fill="${isSel ? color : ""}">${cnt}</text>
            <text x="${cx.toFixed(1)}" y="${H - 12}" text-anchor="middle" class="chart-x-text ${isSel ? "is-selected" : ""}">${esc(yr)}년</text>
          </g>
        `;
      })
      .join("");

    return `
      <svg viewBox="0 0 ${W} ${H}" class="archive-svg yearly-svg" role="img" aria-label="연도별 장애인제한경쟁 청년체험형 인턴 공고 수 막대 그래프">
        ${gridLines.join("")}
        ${bars}
      </svg>
    `;
  }

  // 우측 모드 1: 연도별 월별 추이 꺾은선 비교 그래프 (SVG)
  function buildMonthlyLineSvg(yearsDesc, matrix) {
    const W = 720;
    const H = 236;
    const padL = 36;
    const padR = 16;
    const padT = 22;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    let rawMax = 1;
    yearsDesc.forEach((yr) => {
      for (let m = 1; m <= 12; m++) {
        const v = matrix[yr]?.[m] || 0;
        if (v > rawMax) rawMax = v;
      }
    });
    const { maxY, step, ticks } = niceScale(rawMax);

    const gridLines = [];
    for (let i = 0; i <= ticks; i++) {
      const v = i * step;
      const yPos = padT + plotH - (plotH * i) / ticks;
      gridLines.push(`
        <line x1="${padL}" y1="${yPos.toFixed(1)}" x2="${W - padR}" y2="${yPos.toFixed(1)}" class="chart-grid-line" />
        <text x="${padL - 8}" y="${(yPos + 4).toFixed(1)}" text-anchor="end" class="chart-axis-text">${v}</text>
      `);
    }

    const colW = plotW / 12;
    const xAt = (m) => padL + (m - 0.5) * colW;
    const yAt = (v) => padT + plotH - (v / maxY) * plotH;

    // 월별 클릭/호버 컬럼 배경
    const monthCols = Array.from({ length: 12 }, (_, idx) => {
      const m = idx + 1;
      const cx = xAt(m);
      const isSel = String(aState.month) === String(m);
      return `
        <g class="chart-month-col ${isSel ? "is-selected" : ""}" data-chart-month="${m}" tabindex="0" role="button" aria-label="${m}월 공고 필터">
          <rect x="${(padL + idx * colW + 2).toFixed(1)}" y="${padT - 4}" width="${(colW - 4).toFixed(1)}" height="${plotH + 8}" rx="6" class="chart-month-band" />
          <text x="${cx.toFixed(1)}" y="${H - 12}" text-anchor="middle" class="chart-x-text ${isSel ? "is-selected" : ""}">${m}월</text>
        </g>
      `;
    }).join("");

    // 오래된 연도부터 먼저 그려서 최신 연도(또는 선택된 연도)가 맨 위에 오도록 정렬
    const drawOrder = [...yearsDesc].reverse();
    if (aState.year !== "all" && drawOrder.includes(aState.year)) {
      drawOrder.splice(drawOrder.indexOf(aState.year), 1);
      drawOrder.push(aState.year);
    }

    const seriesMarkup = drawOrder
      .map((yr) => {
        const color = getYearColor(yr, yearsDesc);
        const isFocus = aState.year === yr || (aState.year === "all" && yr === yearsDesc[0]);
        const isDim = aState.year !== "all" && aState.year !== yr;
        const pts = [];
        for (let m = 1; m <= 12; m++) {
          pts.push({ m, v: matrix[yr]?.[m] || 0, x: xAt(m), y: yAt(matrix[yr]?.[m] || 0) });
        }
        const pathD = pts.map((p, idx) => `${idx === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
        const areaD = `${pathD} L${pts[11].x.toFixed(1)},${(padT + plotH).toFixed(1)} L${pts[0].x.toFixed(1)},${(padT + plotH).toFixed(1)} Z`;

        const dots = pts
          .map((p) => {
            const showLabel = aState.year === yr && p.v > 0;
            return `
              <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${isFocus ? 4.2 : 3.1}" fill="${color}" class="chart-dot" />
              ${showLabel ? `<text x="${p.x.toFixed(1)}" y="${(p.y - 8).toFixed(1)}" text-anchor="middle" class="chart-val-text" fill="${color}">${p.v}</text>` : ""}
            `;
          })
          .join("");

        return `
          <g class="chart-line-series ${isDim ? "is-dimmed" : ""} ${isFocus ? "is-focus" : ""}">
            ${aState.year === yr ? `<path d="${areaD}" fill="${color}" class="chart-area-fill" />` : ""}
            <path d="${pathD}" fill="none" stroke="${color}" stroke-width="${isFocus ? 2.8 : 2}" stroke-linejoin="round" stroke-linecap="round" />
            ${dots}
          </g>
        `;
      })
      .join("");

    // 최상단 인터랙션 오버레이 (호버 툴팁 & 클릭)
    const hitCols = Array.from({ length: 12 }, (_, idx) => {
      const m = idx + 1;
      return `<rect x="${(padL + idx * colW).toFixed(1)}" y="${padT - 6}" width="${colW.toFixed(1)}" height="${plotH + 34}" fill="transparent" class="chart-hover-col" data-hover-month="${m}" data-chart-month="${m}" />`;
    }).join("");

    return `
      <div class="chart-svg-wrap" id="monthly-chart-wrap">
        <svg viewBox="0 0 ${W} ${H}" class="archive-svg monthly-svg" role="img" aria-label="연도별 월별 공고 추이 꺾은선 그래프">
          ${gridLines.join("")}
          ${monthCols}
          ${seriesMarkup}
          ${hitCols}
        </svg>
        <div class="chart-tooltip" id="archive-chart-tooltip" hidden></div>
      </div>
    `;
  }

  // 우측 모드 2: 연도별 누적 막대 그래프 (1~12월, 연도별 색상 구분)
  function buildMonthlyStackedBarSvg(yearsDesc, matrix) {
    const W = 720;
    const H = 236;
    const padL = 36;
    const padR = 16;
    const padT = 24;
    const padB = 34;
    const plotW = W - padL - padR;
    const plotH = H - padT - padB;

    const activeYears = aState.year === "all" ? [...yearsDesc].reverse() : [aState.year];
    const monthTotals = Array.from({ length: 12 }, (_, idx) => {
      const m = idx + 1;
      return activeYears.reduce((sum, yr) => sum + (matrix[yr]?.[m] || 0), 0);
    });
    const { maxY, step, ticks } = niceScale(Math.max(1, ...monthTotals));

    const gridLines = [];
    for (let i = 0; i <= ticks; i++) {
      const v = i * step;
      const yPos = padT + plotH - (plotH * i) / ticks;
      gridLines.push(`
        <line x1="${padL}" y1="${yPos.toFixed(1)}" x2="${W - padR}" y2="${yPos.toFixed(1)}" class="chart-grid-line" />
        <text x="${padL - 8}" y="${(yPos + 4).toFixed(1)}" text-anchor="end" class="chart-axis-text">${v}</text>
      `);
    }

    const colW = plotW / 12;
    const barW = Math.min(30, colW * 0.58);

    const bars = Array.from({ length: 12 }, (_, idx) => {
      const m = idx + 1;
      const cx = padL + (idx + 0.5) * colW;
      const bx = cx - barW / 2;
      const total = monthTotals[idx];
      const isSel = String(aState.month) === String(m);
      const isDim = aState.month !== "all" && !isSel;

      let acc = 0;
      const segs = activeYears
        .map((yr) => {
          const v = matrix[yr]?.[m] || 0;
          if (!v) return "";
          const yBottom = padT + plotH - (acc / maxY) * plotH;
          acc += v;
          const yTop = padT + plotH - (acc / maxY) * plotH;
          const segH = Math.max(1.5, yBottom - yTop);
          const color = getYearColor(yr, yearsDesc);
          return `<rect x="${bx.toFixed(1)}" y="${yTop.toFixed(1)}" width="${barW.toFixed(1)}" height="${segH.toFixed(1)}" fill="${color}" class="chart-stack-seg" />`;
        })
        .join("");

      const topY = padT + plotH - (total / maxY) * plotH;
      return `
        <g class="chart-month-col ${isSel ? "is-selected" : ""} ${isDim ? "is-dimmed" : ""}" data-chart-month="${m}" data-hover-month="${m}" tabindex="0" role="button" aria-label="${m}월 총 ${total}건 필터">
          <rect x="${(padL + idx * colW + 2).toFixed(1)}" y="${padT - 6}" width="${(colW - 4).toFixed(1)}" height="${plotH + 34}" rx="6" class="chart-month-band" />
          ${segs}
          ${total > 0 ? `<text x="${cx.toFixed(1)}" y="${(topY - 6).toFixed(1)}" text-anchor="middle" class="chart-val-text">${total}</text>` : ""}
          <text x="${cx.toFixed(1)}" y="${H - 12}" text-anchor="middle" class="chart-x-text ${isSel ? "is-selected" : ""}">${m}월</text>
        </g>
      `;
    }).join("");

    return `
      <div class="chart-svg-wrap" id="monthly-chart-wrap">
        <svg viewBox="0 0 ${W} ${H}" class="archive-svg monthly-svg" role="img" aria-label="연도별 월별 공고 누적 막대 그래프">
          ${gridLines.join("")}
          ${bars}
        </svg>
        <div class="chart-tooltip" id="archive-chart-tooltip" hidden></div>
      </div>
    `;
  }

  // 우측 모드 3: 연도 × 월 히트맵 매트릭스 (클릭 시 해당 연·월 즉시 필터)
  function buildYearMonthHeatmap(yearsDesc, matrix, yearTotals) {
    let maxCell = 1;
    yearsDesc.forEach((yr) => {
      for (let m = 1; m <= 12; m++) {
        const v = matrix[yr]?.[m] || 0;
        if (v > maxCell) maxCell = v;
      }
    });

    const headCols = Array.from({ length: 12 }, (_, i) => {
      const m = i + 1;
      const active = String(aState.month) === String(m);
      return `<button type="button" class="hm-head-btn ${active ? "active" : ""}" data-chart-month="${m}">${m}월</button>`;
    }).join("");

    const rowsHtml = yearsDesc
      .map((yr) => {
        const yrActive = aState.year === yr;
        const cells = Array.from({ length: 12 }, (_, i) => {
          const m = i + 1;
          const cnt = matrix[yr]?.[m] || 0;
          const ratio = cnt / maxCell;
          const lvl = cnt === 0 ? 0 : ratio < 0.25 ? 1 : ratio < 0.5 ? 2 : ratio < 0.78 ? 3 : 4;
          const isExact = aState.year === yr && String(aState.month) === String(m);
          return `
            <button
              type="button"
              class="hm-cell hm-lvl-${lvl} ${isExact ? "is-exact" : ""}"
              data-hm-year="${esc(yr)}"
              data-hm-month="${m}"
              title="${esc(yr)}년 ${m}월: ${cnt}건 (클릭하여 보기)"
              aria-label="${esc(yr)}년 ${m}월 ${cnt}건"
            >${cnt > 0 ? cnt : "·"}</button>
          `;
        }).join("");

        return `
          <div class="hm-row ${yrActive ? "is-year-active" : ""}">
            <button type="button" class="hm-year-btn ${yrActive ? "active" : ""}" data-chart-year="${esc(yr)}">
              <span class="legend-dot-sm" style="background:${getYearColor(yr, yearsDesc)}"></span>
              ${esc(yr)}년
            </button>
            ${cells}
            <span class="hm-row-sum">${yearTotals[yr] || 0}건</span>
          </div>
        `;
      })
      .join("");

    return `
      <div class="archive-heatmap">
        <div class="hm-head-row">
          <span class="hm-corner">연도 \\ 월</span>
          ${headCols}
          <span class="hm-sum-head">합계</span>
        </div>
        ${rowsHtml}
        <p class="hm-hint">셀을 클릭하면 해당 연·월 공고만 바로 필터링됩니다. (진할수록 모집 집중 시기)</p>
      </div>
    `;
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
            <li>📅 기관별 매년 몇 월에 모집하는지 연도별·월별 그래프로 자동 정리</li>
            <li>✍️ 필기(NCS) 없는 공고만 골라보기 · ⭐ 정규직 전환/공채 가점 비교</li>
            <li>📊 잡알리오 선발·응시인원(경쟁률) · 📥 엑셀(CSV) 다운로드 지원</li>
          </ul>
        </div>
      `;
      return;
    }

    const yearsDesc = [...new Set(archiveItems.map((i) => String(i.year)).filter(Boolean))].sort((a, b) => Number(b) - Number(a));
    const yearsAsc = [...yearsDesc].reverse();

    // 그래프 기준 데이터: 권역/핵심조건/검색어를 반영 (연도·월 선택은 그래프 하이라이트로 표현)
    const baseForStats = archiveItems.filter(matchesCommonFilters);
    const filtered = getFilteredArchive();

    // 연도별 합계 & 연도×월 매트릭스 계산
    const yearTotals = {};
    const matrix = {};
    yearsDesc.forEach((yr) => {
      yearTotals[yr] = 0;
      matrix[yr] = {};
      for (let m = 1; m <= 12; m++) matrix[yr][m] = 0;
    });
    baseForStats.forEach((it) => {
      const yr = String(it.year || "");
      const m = Number(it.month || 0);
      if (matrix[yr] && m >= 1 && m <= 12) {
        yearTotals[yr] += 1;
        matrix[yr][m] += 1;
      }
    });

    // KPI 계산 (현재 선택한 필터 조건 기준!)
    const kpiBase = filtered;
    const noWrittenCnt = kpiBase.filter((i) => !i.has_written_test).length;
    const bonusCnt = kpiBase.filter((i) => i.has_regular_bonus).length;
    const monthTotalsForPeak = Array.from({ length: 12 }, (_, idx) => {
      const m = idx + 1;
      const cnt = baseForStats.filter(
        (i) => Number(i.month) === m && (aState.year === "all" || String(i.year) === aState.year)
      ).length;
      return { m, cnt };
    });
    const peakMonth = [...monthTotalsForPeak].sort((a, b) => b.cnt - a.cnt)[0];
    const avgPerYear = yearsDesc.length ? (baseForStats.length / yearsDesc.length).toFixed(1) : "0";

    const alioTotal = archiveItems.filter((i) => getItemSourceKey(i) === "alio").length;
    const cleaneyeTotal = archiveItems.length - alioTotal;

    // 현재 적용된 통계 범위 라벨
    const scopeParts = [];
    if (aState.source === "alio") scopeParts.push("중앙공공기관");
    if (aState.source === "cleaneye") scopeParts.push("지방공기업");
    if (aState.zone !== "all") scopeParts.push(ZONE_LABELS[aState.zone] || aState.zone);
    if (aState.year !== "all") scopeParts.push(`${aState.year}년`);
    if (aState.month !== "all") scopeParts.push(`${aState.month}월`);
    if (aState.noWritten) scopeParts.push("필기없음");
    if (aState.hasBonus) scopeParts.push("정규직가점");
    if (aState.onlyOpen) scopeParts.push("접수중");
    if (aState.query.trim()) scopeParts.push(`"${aState.query.trim()}"`);
    const scopeSummary = scopeParts.length ? scopeParts.join(" · ") : `전체 ${archiveYears}년`;

    const hasTimeFilter = aState.year !== "all" || aState.month !== "all";
    const rightChartHtml =
      aState.chartMode === "bar"
        ? buildMonthlyStackedBarSvg(yearsDesc, matrix)
        : aState.chartMode === "heatmap"
        ? buildYearMonthHeatmap(yearsDesc, matrix, yearTotals)
        : buildMonthlyLineSvg(yearsDesc, matrix);

    const legendHtml = yearsDesc
      .map((yr) => {
        const isSel = aState.year === yr;
        const isDim = aState.year !== "all" && !isSel;
        return `
          <button type="button" class="chart-legend-btn ${isSel ? "active" : ""} ${isDim ? "is-dimmed" : ""}" data-chart-year="${esc(yr)}">
            <span class="legend-dot-sm" style="background:${getYearColor(yr, yearsDesc)}"></span>
            <span>${esc(yr)}년 <strong>${yearTotals[yr] || 0}</strong></span>
          </button>
        `;
      })
      .join("");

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
          <span class="archive-kpi-label">현재 조건 공고 (${esc(scopeSummary)})</span>
          <strong class="archive-kpi-val">${kpiBase.length}건</strong>
        </div>
        <div class="archive-kpi">
          <span class="archive-kpi-label">✍️ 필기(NCS) 없음</span>
          <strong class="archive-kpi-val">${noWrittenCnt}건 <small class="kpi-pct">${kpiBase.length ? Math.round((noWrittenCnt / kpiBase.length) * 100) : 0}%</small></strong>
        </div>
        <div class="archive-kpi">
          <span class="archive-kpi-label">⭐ 정규직 가점 명시</span>
          <strong class="archive-kpi-val">${bonusCnt}건</strong>
        </div>
        <div class="archive-kpi">
          <span class="archive-kpi-label">📅 최다 모집 시기 ${aState.year !== "all" ? `(${esc(aState.year)}년)` : `(${archiveYears}년 합산)`}</span>
          <strong class="archive-kpi-val">${peakMonth && peakMonth.cnt > 0 ? `${peakMonth.m}월 (${peakMonth.cnt}건)` : "-"}</strong>
        </div>
      </div>

      <section class="archive-charts-grid" aria-label="연도별 및 월별 통계 그래프">
        <article class="chart-card chart-card-yearly">
          <div class="chart-card-head">
            <div>
              <h3 class="chart-card-title">📊 연도별 공고 추이</h3>
              <p class="chart-card-sub">연평균 <strong>${avgPerYear}건</strong> · 막대 클릭으로 연도 필터</p>
            </div>
            ${aState.year !== "all" ? '<button type="button" class="archive-clear-month" id="archive-clear-year">전체 연도</button>' : ""}
          </div>
          ${buildYearlyBarSvg(yearsAsc, yearsDesc, yearTotals)}
        </article>

        <article class="chart-card chart-card-monthly">
          <div class="chart-card-head">
            <div>
              <h3 class="chart-card-title">📈 연도별 · 월별 모집 패턴</h3>
              <p class="chart-card-sub">
                ${aState.zone !== "all" ? `<strong>${esc(ZONE_LABELS[aState.zone])}</strong> 기준 · ` : ""}월 클릭 시 해당 월 공고 필터
                ${hasTimeFilter ? `· <strong class="chart-active-tag">${aState.year !== "all" ? `${esc(aState.year)}년 ` : ""}${aState.month !== "all" ? `${aState.month}월 ` : ""}선택됨</strong>` : ""}
              </p>
            </div>
            <div class="chart-head-actions">
              ${hasTimeFilter ? '<button type="button" class="archive-clear-month" id="archive-clear-time">선택 해제</button>' : ""}
              <div class="chart-mode-tabs" role="group" aria-label="그래프 보기 방식">
                <button type="button" class="chart-mode-btn ${aState.chartMode === "line" ? "active" : ""}" data-chart-mode="line">꺾은선</button>
                <button type="button" class="chart-mode-btn ${aState.chartMode === "bar" ? "active" : ""}" data-chart-mode="bar">누적막대</button>
                <button type="button" class="chart-mode-btn ${aState.chartMode === "heatmap" ? "active" : ""}" data-chart-mode="heatmap">연도×월 표</button>
              </div>
            </div>
          </div>

          ${aState.chartMode !== "heatmap" ? `<div class="chart-legend" role="group" aria-label="연도별 범례">${legendHtml}</div>` : ""}
          ${rightChartHtml}
        </article>
      </section>

      <section class="archive-filters" aria-label="아카이브 필터">
        <div class="archive-search-row">
          <input type="search" id="archive-search" list="job-search-suggestions" value="${esc(aState.query)}" placeholder="기관명·직무·자격증 검색 (쉼표로 여러 개: 서울시설공단, 킨텍스 / 띄어쓰기: 서울 컴활)" autocomplete="off" />
          <select id="archive-sort" aria-label="아카이브 정렬">
            <option value="latest" ${aState.sort === "latest" ? "selected" : ""}>최신 연·월순</option>
            <option value="salary_desc" ${aState.sort === "salary_desc" ? "selected" : ""}>월 보수 높은순</option>
            <option value="company_asc" ${aState.sort === "company_asc" ? "selected" : ""}>기관명 가나다순</option>
          </select>
        </div>
        ${(() => {
          const qTrim = aState.query.trim();
          if (!qTrim) return "";
          const totalInArchiveNoFilter = archiveItems.filter((it) => matchesQuery(buildArchiveHaystack(it), qTrim)).length;
          const mainMatches = window.MainJobView ? window.MainJobView.countMatches(qTrim) : 0;
          const parts = [];
          if (totalInArchiveNoFilter > filtered.length) {
            parts.push(
              `<span class="ssb-item">💡 아카이브 필터를 해제하면 총 <strong>${totalInArchiveNoFilter}건</strong>이 검색됩니다. <button type="button" class="ssb-btn" id="archive-clear-all-filters">필터 풀고 ${totalInArchiveNoFilter}건 보기</button></span>`
            );
          }
          if (mainMatches > 0) {
            parts.push(
              `<span class="ssb-item">📋 최근 3개월 전체 채용공고(정규직·계약직 포함)에서도 <strong>${mainMatches}건</strong> 발견! <button type="button" class="ssb-btn ssb-btn-accent" id="archive-jump-main">메인 목록에서 ${mainMatches}건 보기 →</button></span>`
            );
          }
          return parts.length ? `<div class="smart-search-banner">${parts.join("")}</div>` : "";
        })()}

        <div class="filter-row">
          <span class="filter-label">모집 연도</span>
          <div class="chip-group" id="archive-year-chips">
            <button type="button" class="chip ${aState.year === "all" ? "active" : ""}" data-ayear="all">전체 (${archiveYears}년)</button>
            ${yearsDesc.map((y) => `<button type="button" class="chip ${aState.year === y ? "active" : ""}" data-ayear="${esc(y)}">${esc(y)}년 (${yearTotals[y] || 0})</button>`).join("")}
          </div>
        </div>

        <div class="filter-row">
          <span class="filter-label">기관 구분</span>
          <div class="chip-group" id="archive-source-chips">
            <button type="button" class="chip ${aState.source === "all" ? "active" : ""}" data-asource="all">전체 (${archiveItems.length})</button>
            <button type="button" class="chip ${aState.source === "alio" ? "active" : ""}" data-asource="alio">🏢 중앙공공기관 · 잡알리오 (${alioTotal})</button>
            <button type="button" class="chip ${aState.source === "cleaneye" ? "active" : ""}" data-asource="cleaneye">🏛️ 지방공기업 · 클린아이 (${cleaneyeTotal})</button>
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

      <p class="archive-count-line">검색 결과 <strong>${filtered.length}건</strong> (전체 ${archiveItems.length}건${filtered.length > aState.visibleLimit ? ` · 현재 ${Math.min(aState.visibleLimit, filtered.length)}건 표시` : ""})</p>

      <div class="archive-grid" id="archive-card-grid">
        ${
          filtered.length === 0
            ? `<div class="archive-no-match">선택한 조건에 맞는 청년체험형 인턴 공고가 없습니다.</div>`
            : filtered
                .slice(0, aState.visibleLimit)
                .map((it) => {
                  const isOpen = it.status === "접수중";
                  const isCleaneye = getItemSourceKey(it) === "cleaneye";
                  const atts = Array.isArray(it.attachments) ? it.attachments : [];
                  return `
                    <article class="archive-card ${isOpen ? "" : "is-closed-item"}">
                      <div class="card-badges">
                        <span class="badge badge-intern">📅 ${esc(it.year)}년 ${esc(it.month)}월</span>
                        <span class="badge ${isCleaneye ? "badge-src-local" : "badge-src-central"}">${isCleaneye ? "🏛️ 지방공기업" : "🏢 중앙공공기관"}</span>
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
                        <a href="${esc(it.url)}" target="_blank" rel="noopener noreferrer" class="origin-link">${isCleaneye ? "클린아이 원문 ↗" : "잡알리오 원문 ↗"}</a>
                      </div>
                    </article>
                  `;
                })
                .join("")
        }
      </div>

      ${
        filtered.length > aState.visibleLimit
          ? `
            <div class="archive-more-wrap">
              <button type="button" class="archive-more-btn" id="archive-load-more">
                더 보기 (${Math.min(aState.visibleLimit, filtered.length)} / ${filtered.length}건)
              </button>
              <button type="button" class="archive-more-all-btn" id="archive-load-all">
                전체 ${filtered.length}건 모두 펼치기
              </button>
            </div>
          `
          : ""
      }
    `;

    // 이벤트 바인딩
    const csvBtn = document.getElementById("archive-csv-btn");
    if (csvBtn) csvBtn.addEventListener("click", () => exportCsv(filtered));

    const loadMoreBtn = document.getElementById("archive-load-more");
    if (loadMoreBtn) {
      loadMoreBtn.addEventListener("click", () => {
        aState.visibleLimit += 60;
        render();
      });
    }
    const loadAllBtn = document.getElementById("archive-load-all");
    if (loadAllBtn) {
      loadAllBtn.addEventListener("click", () => {
        aState.visibleLimit = filtered.length;
        render();
      });
    }

    const clearYear = document.getElementById("archive-clear-year");
    if (clearYear) {
      clearYear.addEventListener("click", () => {
        aState.year = "all";
        aState.visibleLimit = 40;
        render();
      });
    }

    const clearTime = document.getElementById("archive-clear-time");
    if (clearTime) {
      clearTime.addEventListener("click", () => {
        aState.year = "all";
        aState.month = "all";
        aState.visibleLimit = 40;
        render();
      });
    }

    // 그래프 모드 전환 (꺾은선 / 누적막대 / 연도×월 표)
    root.querySelectorAll(".chart-mode-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        aState.chartMode = btn.dataset.chartMode;
        render();
      });
    });

    // 연도 클릭 (막대 / 범례 / 히트맵 행 라벨)
    const toggleYear = (yr) => {
      aState.year = aState.year === yr ? "all" : yr;
      aState.visibleLimit = 40;
      render();
    };
    root.querySelectorAll("[data-chart-year]").forEach((el) => {
      el.addEventListener("click", () => toggleYear(el.dataset.chartYear));
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggleYear(el.dataset.chartYear);
        }
      });
    });

    // 월 클릭 (꺾은선/누적막대/히트맵 열 헤더)
    const toggleMonth = (m) => {
      aState.month = String(aState.month) === String(m) ? "all" : Number(m);
      aState.visibleLimit = 40;
      render();
    };
    root.querySelectorAll("[data-chart-month]").forEach((el) => {
      el.addEventListener("click", () => toggleMonth(el.dataset.chartMonth));
      el.addEventListener("keydown", (e) => {
        if (e.key === "Enter" || e.key === " ") {
          e.preventDefault();
          toggleMonth(el.dataset.chartMonth);
        }
      });
    });

    // 히트맵 (연도 × 월) 단일 셀 클릭
    root.querySelectorAll("[data-hm-year][data-hm-month]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const y = btn.dataset.hmYear;
        const m = Number(btn.dataset.hmMonth);
        if (aState.year === y && Number(aState.month) === m) {
          aState.year = "all";
          aState.month = "all";
        } else {
          aState.year = y;
          aState.month = m;
        }
        render();
      });
    });

    // 꺾은선/누적막대 월별 호버 툴팁
    const chartWrap = document.getElementById("monthly-chart-wrap");
    const tooltip = document.getElementById("archive-chart-tooltip");
    if (chartWrap && tooltip) {
      chartWrap.querySelectorAll("[data-hover-month]").forEach((el) => {
        el.addEventListener("mousemove", (e) => {
          const m = Number(el.dataset.hoverMonth);
          const totalM = yearsDesc.reduce((sum, yr) => sum + (matrix[yr]?.[m] || 0), 0);
          const lines = yearsDesc
            .map((yr) => {
              const cnt = matrix[yr]?.[m] || 0;
              const isSel = aState.year === yr;
              return `
                <div class="tt-row ${isSel ? "is-bold" : ""}">
                  <span class="tt-k"><i class="legend-dot-sm" style="background:${getYearColor(yr, yearsDesc)}"></i>${esc(yr)}년</span>
                  <strong class="tt-v">${cnt}건</strong>
                </div>
              `;
            })
            .join("");
          tooltip.innerHTML = `<div class="tt-head">${m}월 모집 현황 <span>(총 ${totalM}건)</span></div>${lines}`;
          tooltip.hidden = false;

          const rect = chartWrap.getBoundingClientRect();
          const relX = e.clientX - rect.left;
          const relY = e.clientY - rect.top;
          const ttW = tooltip.offsetWidth || 165;
          const left = relX + 14 + ttW > rect.width ? Math.max(8, relX - ttW - 14) : relX + 14;
          const top = Math.max(6, Math.min(rect.height - (tooltip.offsetHeight || 120) - 6, relY - 24));
          tooltip.style.left = `${left}px`;
          tooltip.style.top = `${top}px`;
        });
        el.addEventListener("mouseleave", () => {
          tooltip.hidden = true;
        });
      });
      chartWrap.addEventListener("mouseleave", () => {
        tooltip.hidden = true;
      });
    }

    root.querySelectorAll("#archive-year-chips .chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        aState.year = btn.dataset.ayear;
        aState.visibleLimit = 40;
        render();
      });
    });

    root.querySelectorAll("#archive-source-chips .chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        aState.source = btn.dataset.asource;
        aState.visibleLimit = 40;
        render();
      });
    });

    root.querySelectorAll("#archive-zone-chips .chip").forEach((btn) => {
      btn.addEventListener("click", () => {
        aState.zone = btn.dataset.azone;
        aState.visibleLimit = 40;
        render();
      });
    });

    const togNoW = document.getElementById("archive-tog-nowritten");
    if (togNoW) togNoW.addEventListener("click", () => { aState.noWritten = !aState.noWritten; aState.visibleLimit = 40; render(); });
    const togBonus = document.getElementById("archive-tog-bonus");
    if (togBonus) togBonus.addEventListener("click", () => { aState.hasBonus = !aState.hasBonus; aState.visibleLimit = 40; render(); });
    const togOpen = document.getElementById("archive-tog-open");
    if (togOpen) togOpen.addEventListener("click", () => { aState.onlyOpen = !aState.onlyOpen; aState.visibleLimit = 40; render(); });

    const sortEl = document.getElementById("archive-sort");
    if (sortEl) sortEl.addEventListener("change", (e) => { aState.sort = e.target.value; render(); });

    const clearArchiveFiltersBtn = document.getElementById("archive-clear-all-filters");
    if (clearArchiveFiltersBtn) {
      clearArchiveFiltersBtn.addEventListener("click", () => {
        aState.year = "all";
        aState.month = "all";
        aState.zone = "all";
        aState.source = "all";
        aState.noWritten = false;
        aState.hasBonus = false;
        aState.onlyOpen = false;
        aState.visibleLimit = 40;
        render();
      });
    }

    const jumpMainBtn = document.getElementById("archive-jump-main");
    if (jumpMainBtn && window.MainJobView) {
      jumpMainBtn.addEventListener("click", () => {
        window.MainJobView.searchAll(aState.query);
      });
    }

    const searchEl = document.getElementById("archive-search");
    if (searchEl) {
      searchEl.addEventListener("input", (e) => {
        const pos = e.target.selectionStart;
        aState.query = e.target.value;
        aState.visibleLimit = 40;
        render();
        const nextInput = document.getElementById("archive-search");
        if (nextInput) {
          nextInput.focus();
          if (typeof pos === "number") nextInput.setSelectionRange(pos, pos);
        }
      });
    }
  }

  // 고대비 모드 전환 시 그래프 색상 즉시 재렌더
  const contrastObserver = new MutationObserver(() => {
    const sec = document.getElementById("archive-view-section");
    if (sec && !sec.hidden && loaded) render();
  });
  contrastObserver.observe(document.documentElement, { attributes: true, attributeFilter: ["data-contrast"] });

  window.InternArchiveView = {
    init: loadArchiveData,
    show: async () => {
      await loadArchiveData();
      render();
    },
    countMatches: (query) => {
      const q = String(query || "").trim();
      if (!q || !archiveItems.length) return 0;
      return archiveItems.filter((it) => matchesQuery(buildArchiveHaystack(it), q)).length;
    },
    getCompanies: () => {
      return [...new Set(archiveItems.map((i) => i.company).filter(Boolean))];
    },
    openWithQuery: async (query) => {
      await loadArchiveData();
      aState.query = String(query || "");
      aState.year = "all";
      aState.month = "all";
      aState.zone = "all";
      aState.source = "all";
      aState.noWritten = false;
      aState.hasBonus = false;
      aState.onlyOpen = false;
      aState.visibleLimit = 40;
      render();
    },
  };
})();
